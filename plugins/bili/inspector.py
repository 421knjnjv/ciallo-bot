import asyncio
import hashlib
import json
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

from core.media import segments
from .credentials import cookies as credential_cookies, private_http


API = "https://api.bilibili.com"
SPI = API + "/x/frontend/finger/spi"
BUVID = re.compile(r"[A-Za-z0-9_+/=-]{20,80}")
REFERER = "https://www.bilibili.com/"
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": REFERER,
}
VIDEO_HOSTS = {"www.bilibili.com", "m.bilibili.com"}
BV = r"BV[0-9A-Za-z]{10}"
AV = r"av[1-9][0-9]{0,18}"
VIDEO_ID = re.compile(rf"(?:{BV}|{AV})")
MIXIN = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

LIMIT_CODES = {-412, -352, -799, -509}


class BiliError(Exception):
    pass


class Paused(BiliError):
    pass


class AuthError(BiliError):
    pass


def checked_url(url, hosts):
    if (
        not isinstance(url, str)
        or len(url) > 4096
        or "\\" in url
        or any(ord(c) <= 32 or ord(c) == 127 for c in url)
    ):
        raise BiliError("URL 不合法")

    try:
        u = urlsplit(url)
        if (
            u.scheme != "https"
            or u.hostname not in hosts
            or u.netloc.lower() not in (u.hostname, f"{u.hostname}:443")
            or u.port not in (None, 443)
            or u.username is not None
            or u.password is not None
        ):
            raise BiliError("不允许的 URL")
    except ValueError:
        raise BiliError("URL 解析失败") from None
    return u


def cdn_url(url, hosts):
    if isinstance(url, str) and url.startswith("//"):
        url = "https:" + url
    checked_url(url, hosts)
    return url


def page_number(query):
    try:
        values = parse_qs(
            query, keep_blank_values=True, max_num_fields=64
        ).get("p", ["1"])
    except ValueError:
        raise BiliError("查询参数过多") from None
    if len(values) != 1 or not re.fullmatch(r"[1-9]\d{0,5}", values[0]):
        raise BiliError("分 P 参数错误")
    return int(values[0])


def sign_query(params, key):
    if {"wts", "w_rid"} & params.keys():
        raise ValueError("签名参数不得重复传入")
    values = dict(params, wts=int(time.time()))
    cleaned = [
        (k, re.sub(r"[!'()*]", "", str(v)))
        for k, v in sorted(values.items())
        if v is not None
    ]
    query = urlencode(cleaned)
    digest = hashlib.md5((query + key).encode("utf-8")).hexdigest()
    return query + "&w_rid=" + digest


def retry_seconds(value):
    if not value:
        return 0
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, dt.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        return 0


def sample_subtitles(body, budget=8000):
    rows = []
    for item in body:
        if not isinstance(item, dict):
            continue
        text = item.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        start = item.get("from")
        stamp = (
            f"[{int(start)}s] "
            if isinstance(start, (int, float)) and 0 <= start < 1e8
            else ""
        )
        rows.append(stamp + text.strip())

    full = "\n".join(rows)
    if len(full) <= budget:
        return full, False

    count = min(len(rows), 40)
    each = max(1, budget // count - 1)
    selected = [
        rows[i * (len(rows) - 1) // max(1, count - 1)][:each]
        for i in range(count)
    ]
    return "\n".join(selected), True


class BiliInspector:
    def __init__(self, cookies=None, transport=None, proxy=None):
        self.cookies = credential_cookies(cookies or {})
        self.subtitle_hosts = {"aisubtitle.hdslb.com", "i0.hdslb.com"}
        self.gap = 1.5
        self.lock = asyncio.Lock()
        self.jobs = asyncio.Lock()
        self.last = float("-inf")
        self.until = 0.0
        self.streak = 0
        self.cache = OrderedDict()
        self.auth_blocked = False
        self.buvid = {}
        self.buvid_until = 0
        self.spi_failures = 0
        self._proxy = (proxy.strip() or None) if isinstance(proxy, str) else None
        try:
            with private_http():
                self.client = httpx.AsyncClient(
                    transport=transport,
                    proxy=self._proxy,
                    timeout=httpx.Timeout(12, connect=5),
                    follow_redirects=False,
                    trust_env=False,
                    headers={"User-Agent": "BiliSummaryBot/1.0"},
                )
        except Exception:
            raise BiliError("请求客户端初始化失败") from None

    async def close(self):
        with private_http():
            await self.client.aclose()

    def cached(self, key):
        entry = self.cache.get(key)
        if entry and entry[0] > time.monotonic():
            self.cache.move_to_end(key)
            return entry[1]
        self.cache.pop(key, None)
        return None

    def save(self, key, value, ttl):
        self.cache[key] = (time.monotonic() + ttl, value)
        self.cache.move_to_end(key)
        while len(self.cache) > 256:
            self.cache.popitem(last=False)
        return value

    def trip(self, retry_after=None):
        self.streak = min(self.streak + 1, 4)
        delay = min(1800, 300 * 2 ** (self.streak - 1))
        self.until = max(
            self.until,
            time.monotonic() + max(delay, retry_seconds(retry_after))
        )

    async def request(self, url, kind="api", limit=2_000_000):
        async with self.lock:
            if time.monotonic() < self.until:
                raise Paused("请求处于冷却期")
            if kind == "api" and self.auth_blocked:
                raise AuthError("账号状态待检查")

            if kind in ("api", "public"):
                checked_url(url, {"api.bilibili.com"})
                headers = BROWSER_HEADERS.copy()
                cookies = await self.device_cookies()
                if kind == "api":
                    cookies.update(credential_cookies(self.cookies))
                if cookies:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
            elif kind == "short":
                checked_url(url, {"b23.tv"})
                headers = {}
            elif kind == "subtitle":
                checked_url(url, self.subtitle_hosts)
                headers = {"Referer": REFERER}
            else:
                raise ValueError("未知请求类型")

            return await self._send(url, kind, headers, limit)

    async def device_cookies(self):
        explicit = {k: self.cookies[k] for k in ("buvid3", "buvid4") if k in self.cookies}
        if len(explicit) == 2:
            return explicit
        if time.monotonic() >= self.buvid_until:
            self.buvid.clear()
            if self.spi_failures < 2:
                try:
                    data = await self._send(SPI, "spi", BROWSER_HEADERS, 16384)
                except BiliError:
                    self.spi_failures += 1
                    self.buvid_until = time.monotonic() + 300
                else:
                    self.buvid = data
                    self.buvid_until = time.monotonic() + 12 * 3600
        return {**self.buvid, **explicit}

    async def _send(self, url, kind, headers, limit):
        wait = self.gap - (time.monotonic() - self.last)
        if wait > 0:
            await asyncio.sleep(wait)

        # 客户端可能自动保存响应 Cookie，禁止跨请求隐式复用。
        self.client.cookies.clear()
        try:
            with private_http():
                return await self.fetch(url, kind, headers, limit)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError):
            raise BiliError("请求或响应解析失败") from None
        finally:
            self.last = time.monotonic()
            self.client.cookies.clear()

    async def fetch(self, url, kind, headers, limit):
        async with self.client.stream(
            "GET", url, headers=headers
        ) as resp:
            status = resp.status_code
            # SPI 仅用于匿名引导，失败不改变主接口的熔断及登录状态。
            if kind == "spi" and status != 200:
                raise BiliError("设备标识不可用")
            if status in (412, 429):
                self.trip(resp.headers.get("Retry-After"))
                raise Paused(f"HTTP {status}")

            if kind == "short":
                if status not in (301, 302, 303, 307, 308):
                    raise BiliError("短链没有有效重定向")
                location = resp.headers.get("location")
                if not location or any(ord(c) <= 32 for c in location):
                    raise BiliError("短链缺少目标地址")
                return urljoin(url, location)

            if status == 401 and kind in ("api", "public"):
                self.auth_blocked = True
                raise AuthError("接口认证失败")
            if status == 403:
                raise BiliError("资源拒绝访问")
            if not 200 <= status < 300:
                raise BiliError(f"HTTP {status}")

            mime = resp.headers.get("content-type", "").lower()
            if mime.startswith(("video/", "audio/", "image/")):
                raise BiliError("非文本响应")
            content = bytearray()
            async for chunk in resp.aiter_bytes(16384):
                content.extend(chunk)
                if len(content) > limit:
                    raise BiliError("资源超出大小限制")

        obj = json.loads(content)
        if not isinstance(obj, dict):
            raise BiliError("响应结构异常")
        if kind == "subtitle":
            return obj

        code = obj.get("code")
        if type(code) is not int:
            raise BiliError("缺少有效业务码")
        if kind == "spi":
            data = obj.get("data")
            if code != 0 or not isinstance(data, dict) or not all(
                isinstance(data.get(k), str) and BUVID.fullmatch(data[k]) for k in ("b_3", "b_4")
            ):
                raise BiliError("设备标识不可用")
            return {"buvid3": data["b_3"], "buvid4": data["b_4"]}
        if code in LIMIT_CODES or code == 12015:
            self.trip(resp.headers.get("Retry-After"))
            raise Paused(f"接口暂停，业务码 {code}")
        if (code == -101 and url.endswith("/nav") and not self.cookies
                and isinstance(obj.get("data"), dict) and obj["data"].get("wbi_img")):
            return obj["data"]
        if code in (-101, 401):
            self.auth_blocked = True
            raise AuthError(f"认证状态异常，业务码 {code}")
        if code == -10403:
            raise BiliError("当前资源权限受限")
        if code != 0:
            raise BiliError(f"接口业务码 {code}")

        data = obj.get("data")
        if not isinstance(data, dict):
            raise BiliError("接口 data 结构异常")
        return data

    async def resolve(self, value):
        if VIDEO_ID.fullmatch(value):
            return value, 1
        url = target(value)
        seen = set()
        while url.startswith("https://b23.tv/"):
            if len(seen) >= 3 or url in seen:
                raise BiliError("短链跳转次数过多")
            seen.add(url)
            key = ("short", url)
            dest = self.cached(key)
            if dest is None:
                location = await self.request(url, "short")
                checked_url(location, VIDEO_HOSTS | {"b23.tv"})
                dest = self.save(key, target(location), 3600)
            url = dest
        if VIDEO_ID.fullmatch(url):
            return url, 1
        u = urlsplit(url)
        return u.path.split("/")[-1], page_number(u.query)

    async def mixin_key(self):
        key = self.cached(("wbi",))
        if key:
            return key

        data = await self.request(API + "/x/web-interface/nav")
        if self.cookies and data.get("isLogin") is False:
            self.auth_blocked = True
            raise AuthError()
        images = data.get("wbi_img")
        if not isinstance(images, dict):
            raise BiliError("缺少 WBI 密钥信息")

        parts = []
        for name in ("img_url", "sub_url"):
            value = images.get(name)
            if not isinstance(value, str):
                raise BiliError("WBI 密钥 URL 异常")
            stem = urlsplit(value).path.rsplit("/", 1)[-1].split(".")[0]
            if not re.fullmatch(r"[0-9a-fA-F]{32}", stem):
                raise BiliError("WBI 密钥格式发生变化")
            parts.append(stem)

        raw = "".join(parts)
        key = "".join(raw[i] for i in MIXIN[:32])
        return self.save(("wbi",), key, 900)

    async def signed_api(self, path, params):
        query = sign_query(params, await self.mixin_key())
        return await self.request(API + path + "?" + query)

    async def subtitles(self, aid, cid):
        key = ("subtitle", aid, cid)
        cached = self.cached(key)
        if cached is not None:
            return cached

        data = await self.signed_api(
            "/x/player/wbi/v2", {"aid": aid, "cid": cid}
        )
        info = data.get("subtitle") or {}
        tracks = info.get("subtitles") if isinstance(info, dict) else None
        if not isinstance(tracks, list) or not tracks:
            return self.save(key, ("", False, ""), 600)

        tracks = [
            t for t in tracks
            if isinstance(t, dict) and t.get("subtitle_url")
        ]
        if not tracks:
            return self.save(key, ("", False, ""), 600)

        def rank(track):
            lan = str(track.get("lan", "")).lower()
            return ("zh" not in lan, lan.startswith("ai-"))

        track = min(tracks, key=rank)
        url = cdn_url(track["subtitle_url"], self.subtitle_hosts)
        doc = await self.request(url, "subtitle")
        body = doc.get("body")
        if not isinstance(body, list):
            raise BiliError("字幕正文结构异常")
        text, sampled = sample_subtitles(body)
        result = (text, sampled, str(track.get("lan", ""))[:40])
        return self.save(key, result, 21600 if text else 600)

    async def comments(self, aid):
        key = ("comments", aid)
        cached = self.cached(key)
        if cached is not None:
            return cached
        data = await self.signed_api(
            "/x/v2/reply/wbi/main",
            {"type": 1, "oid": aid, "mode": 3, "next": 0},
        )
        replies = data.get("replies") or []
        if not isinstance(replies, list):
            raise BiliError("评论结构异常")

        result = []
        for row in replies[:10]:
            if not isinstance(row, dict):
                continue
            content = row.get("content")
            if isinstance(content, dict):
                msg = content.get("message")
                if isinstance(msg, str) and msg.strip():
                    result.append(msg.strip()[:300])
        return self.save(key, result, 900)

    async def inspect(self, value, include_comments=False):
        async with self.jobs:
            vid, p = await self.resolve(value)
            view = self.cached(("view", vid))
            if view is None:
                params = {"bvid": vid} if vid.startswith("BV") else {"aid": vid[2:]}
                # 即使登录也只允许匿名可见的普通视频。
                data = await self.request(API + "/x/web-interface/view?" + urlencode(params), "public")
                aid, bv = data.get("aid"), data.get("bvid")
                rights = data.get("rights") or {}
                if (type(aid) is not int or aid <= 0 or not isinstance(bv, str)
                        or not re.fullmatch(BV, bv) or vid not in (bv, f"av{aid}")
                        or not isinstance(data.get("pages"), list)
                        or data.get("state", 0) != 0 or data.get("is_upower_exclusive")
                        or not isinstance(rights, dict)
                        or any(rights.get(k) for k in ("pay", "ugcpay", "is_upower_exclusive",
                                                      "is_stein_gate", "only_vip", "arc_pay"))):
                    raise BiliError()
                view = {k: data.get(k) for k in ("aid", "bvid", "title", "owner", "desc", "pages")}
                self.save(("view", bv), view, 21600)
                self.save(("view", f"av{aid}"), view, 21600)
            page = next((row for row in view["pages"] if isinstance(row, dict)
                         and type(row.get("page")) is int and row["page"] == p), None)
            if not page or type(page.get("cid")) is not int or page["cid"] <= 0:
                raise BiliError("指定分 P 不存在")
            aid, cid = view["aid"], page["cid"]
            owner = view["owner"]
            result = dict(bvid=view["bvid"], aid=aid, cid=cid, page=p,
                          title=plain(view["title"], 300), part=plain(page.get("part"), 200),
                          owner=plain(owner.get("name"), 100) if isinstance(owner, dict) else "",
                          desc=plain(view["desc"], 2000), subtitles="", sampled=False, comments=[],
                          url=f"{REFERER}video/{view['bvid']}/?p={p}")
            try:
                text, sampled, _ = await self.subtitles(aid, cid)
                result.update(subtitles=text, sampled=sampled)
                if include_comments and text:
                    result["comments"] = await self.comments(aid)
            except (BiliError, ValueError):
                pass
            else:
                if time.monotonic() >= self.until:
                    self.streak = 0
            # 即使上游把请求头内容反射到文本字段，也不要把凭据传给模型和群。
            for key in ("title", "part", "owner", "desc", "subtitles"):
                result[key] = self.redact(result[key])
            result["comments"] = [self.redact(msg) for msg in result["comments"]]
            return result

    def redact(self, text):
        for secret in (self._proxy, *self.cookies.values(), *self.buvid.values()):
            if isinstance(secret, str) and secret:
                text = text.replace(secret, "[已隐藏]")
        return text


def plain(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def target(value):
    """本地归一化，去除跟踪参数。短链保持原路径，只将合法分 P 带入请求。"""
    if re.fullmatch(BV, value):
        return value
    u = checked_url(value, VIDEO_HOSTS | {"b23.tv"})
    p = page_number(u.query)
    suffix = f"?p={p}" if p != 1 else ""
    if u.hostname == "b23.tv" and re.fullmatch(r"/[A-Za-z0-9_-]{1,128}/?", u.path):
        return "https://b23.tv" + u.path + suffix
    match = re.fullmatch(rf"/video/({BV}|{AV})/?", u.path)
    if u.hostname not in VIDEO_HOSTS or not match:
        raise BiliError()
    vid = match[1]
    return vid if p == 1 else f"{REFERER}video/{vid}?p={p}"


# 整个 URL 一次匹配，防止非法主机的路径或查询参数降格为裸 BV。
TOKEN = re.compile(rf"""(?i:[a-z][a-z0-9+.\-]{{0,20}}://)[^\s<>"'，。！？、；【】（）]+|(?<![a-zA-Z0-9_./=?&#%@-]){BV}(?![a-zA-Z0-9_/])""")
CARD_KEYS = {"url", "jumpurl", "jump_url", "shareurl", "share_url", "qqdocurl",
             "contentjumpurl", "targeturl", "link", "bvid"}


def json_fields(obj, depth=0):
    if depth > 12:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, str):
                yield key, value
            else:
                yield from json_fields(value, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            yield from json_fields(item, depth + 1)


def xml_fields(raw):
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", raw, re.I):
        return
    for node in ET.fromstring(raw).iter():
        yield from node.attrib.items()
        if node.text:
            yield node.tag, node.text


def card(kind, raw):
    try:
        if isinstance(raw, dict) and kind == "json":
            raw = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        if not isinstance(raw, str) or len(raw) > 32768 or len(raw.encode()) > 32768 or "\x00" in raw:
            return
        fields = json_fields(json.loads(raw)) if kind == "json" else xml_fields(raw)
        for key, value in fields:
            key, value = key.lower(), value.strip()
            if key not in CARD_KEYS or (key == "bvid") != bool(re.fullmatch(BV, value)):
                continue
            try:
                return target(value)
            except BiliError:
                continue
    except (ET.ParseError, ValueError, TypeError, RecursionError):
        return


def extract(payload):
    raw = payload.get("raw")
    message = raw.get("message") if isinstance(raw, dict) else None
    for seg in segments(message if message is not None else payload.get("text")):
        kind, data = seg.get("type"), seg["data"]
        if kind in ("json", "xml"):
            found = card(kind, data.get("data"))
            if found:
                return found
        elif kind == "text" and isinstance(data.get("text"), str):
            for match in TOKEN.finditer(data["text"][:32768]):
                try:
                    return target(match[0].rstrip(".,!;)]}"))
                except BiliError:
                    continue
