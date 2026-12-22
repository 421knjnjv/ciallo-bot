# -*- coding: utf-8 -*-
"""表情库：目录 + 索引双标签，按上下文挑图，/表情 系列命令。

索引沿用兼容格式（同一张图可以挂多个标签）：

    {"file": "./data/memes/可爱/x.jpg", "tags": ["可爱","摸鱼"], "ts": 1792981361}

目录名是主标签，索引里可以再加临时标签；两者合并成一张「标签 → 文件」表。
"""
import base64
import hashlib
import json
import mimetypes
import os
import random
import re
import threading
import tempfile
import time

from core.plugin import Plugin
from core.policy import (is_consumed, is_blocked, mark_handled, outbound_check,
                         group_mode_allows)
from core.tasks import TaskBusy
from core import delivery
from core import net

IMAGE_EXT = ('.jpg', '.jpeg', '.png', '.gif', '.webp')
MAX_PIXELS = net.MAX_PIXELS


def safe_tag(tag):
    return re.sub(r'[^0-9A-Za-z_\u4e00-\u9fff-]', '', str(tag or '默认'))[:20] or '默认'


def image_ext(data):
    _mime, ext = net.sniff_image(data)
    return ext or ''


class MemePlugin(Plugin):
    name = 'meme'
    description = '表情库'
    version = '0.3'
    needs = ('onebot',)

    def setup(self):
        conf = self.cfg('meme', {}) or {}
        self.root = conf.get('dir') or './data/memes'
        self.index = conf.get('index') or os.path.join(self.root, 'index.jsonl')
        self.tags = {}
        self.files = set()
        self.window = int(conf.get('window') or 60)   # 60 秒内最多 3 张
        self.max = int(conf.get('max') or 3)
        self.group_sticker_chance = float(conf.get('group_sticker_chance', 0.8))
        self.group_after_chance = float(conf.get('group_after_reply_chance', 0.25))
        self.group_emotion_chance = float(conf.get('group_emotion_chance', 0.4))
        self.group_cooldown = float(conf.get('group_cooldown', 120))
        self.after_cooldown = float(conf.get('group_after_reply_cooldown', 180))
        # 下载安全：与 vision/webread 共享 core.net 策略，受信例外按插件单独配置。
        self.allow_hosts = [str(h or '').strip().lower() for h in (conf.get('allow_hosts') or []) if str(h or '').strip()]
        if conf.get('allow_private'):
            self.logger.warning('已停用通用私网放行，请按用途配置精确受信来源')
        self.max_download = min(net.MAX_IMAGE_BYTES, max(1, int(conf.get('max_download_mb') or 8)) * 1024 * 1024)
        self.download_timeout = max(1, min(60, float(conf.get('download_timeout') or 15)))
        # 自动收藏默认关闭：由部署方显式开启，避免未确认的私聊图片自动入库。
        self.auto_save_private = conf.get('auto_save_private') is True
        self.auto_save_tag = safe_tag(conf.get('auto_save_tag') or '默认')
        self.rate = {}
        self.last_sticker = {}
        self.last_after = {}
        self._lock = threading.RLock()
        self._closed = False
        self.scan()
        self.provide('meme', self)
        self.command(['/表情'], self.cmd_meme, scope='private')
        self.on('message', self.on_message, priority=70)

    def teardown(self):
        with self._lock:
            self._closed = True
        super().teardown()

    # ---------- 扫 ----------
    def scan(self):
        if getattr(self, '_closed', False):
            return self.tags
        tags, files = {}, set()
        try:
            for name in sorted(os.listdir(self.root)):
                folder = os.path.join(self.root, name)
                if not os.path.isdir(folder):
                    continue
                for fname in sorted(os.listdir(folder)):
                    if not fname.lower().endswith(IMAGE_EXT):
                        continue
                    path = os.path.join(folder, fname)
                    files.add(path)
                    tags.setdefault(safe_tag(name), []).append(path)
        except OSError:
            pass
        # 索引里的多标签：只认磁盘上真的存在的文件
        try:
            with open(self.index, encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    path = item.get('file') or ''
                    if not path or not os.path.exists(path):
                        continue
                    for tag in item.get('tags') or []:
                        bucket = tags.setdefault(safe_tag(tag), [])
                        if path not in bucket:
                            bucket.append(path)
        except OSError:
            pass
        with self._lock:
            if self._closed:
                return self.tags
            self.tags = {k: v for k, v in tags.items() if v}
            self.files = files
        self.logger.info('表情库：%d 个标签，%d 张图（索引 %s）',
                         len(self.tags), sum(len(v) for v in self.tags.values()),
                         '有' if os.path.exists(self.index) else '无')
        return self.tags

    def stats(self):
        return {tag: len(paths) for tag, paths in self.tags.items()}, \
               sum(len(v) for v in self.tags.values())

    # ---------- 控制台管理 ----------
    def _path_tags(self):
        out = {}
        for tag, paths in self.tags.items():
            for path in paths:
                out.setdefault(path, set()).add(tag)
        return out

    def list_all(self):
        tags = self._path_tags()
        items = []
        for path in sorted(self.files):
            try:
                stat = os.stat(path)
            except OSError:
                continue
            rel = os.path.relpath(path, self.root).replace(os.sep, '/')
            items.append({
                'id': rel,
                'name': os.path.basename(path),
                'tags': sorted(tags.get(path) or []),
                'size': stat.st_size,
                'mtime': int(stat.st_mtime),
            })
        return items

    def resolve(self, rel):
        root = os.path.realpath(self.root)
        path = os.path.realpath(os.path.join(root, str(rel or '')))
        if not path.startswith(root + os.sep):
            return ''
        if not path.lower().endswith(IMAGE_EXT) or not os.path.isfile(path):
            return ''
        return path

    def asset(self, rel):
        path = self.resolve(rel)
        if not path:
            return None
        try:
            with open(path, 'rb') as handle:
                data = handle.read()
        except OSError:
            return None
        return data, mimetypes.guess_type(path)[0] or 'application/octet-stream'

    def _write_index(self, rows):
        with self._lock:
            os.makedirs(os.path.dirname(self.index) or '.', exist_ok=True)
            tmp = self.index + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as handle:
                for row in rows:
                    handle.write(json.dumps(row, ensure_ascii=False) + chr(10))
            os.replace(tmp, self.index)

    def delete_id(self, rel):
        path = self.resolve(rel)
        if not path:
            return False
        try:
            os.remove(path)
        except OSError:
            return False
        rows = []
        try:
            with open(self.index, encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get('file') != path:
                        rows.append(item)
            self._write_index(rows)
        except OSError:
            pass
        self.scan()
        return True

    def set_tags(self, rel, tags):
        path = self.resolve(rel)
        if not path:
            return None
        clean = []
        for tag in tags or []:
            tag = safe_tag(tag)
            if tag and tag not in clean:
                clean.append(tag)
        if not clean:
            clean = [safe_tag(os.path.basename(os.path.dirname(path)))]
        rows = []
        try:
            with open(self.index, encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if item.get('file') != path:
                        rows.append(item)
        except OSError:
            pass
        rows.append({'file': path, 'tags': clean, 'ts': int(time.time())})
        self._write_index(rows)
        self.scan()
        return clean

    def add_image(self, data, tag, tags=None):
        path = self.save(data, tag, tags)
        if path:
            self.scan()
        return path

    # ---------- 挑 / 发 ----------
    # ---------- 限流 ----------
    def allowed(self, key):
        with self._lock:
            now = time.time()
            stamps = [t for t in (self.rate.get(str(key)) or []) if now - t < self.window]
            self.rate[str(key)] = stamps
            if len(self.rate) > 512:
                for old in [k for k, v in self.rate.items() if not v][:256]:
                    self.rate.pop(old, None)
            return len(stamps) < self.max

    def note(self, key):
        with self._lock:
            self.rate.setdefault(str(key), []).append(time.time())

    # ---------- 群聊设置闸门 ----------
    def group_open(self, payload, mention=False):
        """群聊设置没放行的群一张都不发。

        两道闸：persona 的群聊开关（active_groups）和 groupctl 的群模式
        （off / mention）。mention 模式只有被点名（mention=True）才发；私聊不受影响。
        """
        if payload.get('kind') != 'group':
            return True
        try:
            gid = int(payload.get('group_id') or 0)
        except (TypeError, ValueError):
            return False
        persona = self.ctx.get('persona')
        if persona is not None:
            try:
                groups = persona.active_groups()
            except Exception:
                groups = None
            if groups is not None and gid not in groups:
                self.logger.debug('表情：群 %s 不在群聊开关里，不发', gid)
                return False
        ctl = self.ctx.get('groupctl')
        if ctl is None:
            return True
        allowed, mode = group_mode_allows(ctl, gid, mention=mention)
        if not allowed:
            if mode == 'mention':
                self.logger.debug('表情：群 %s 只回点名，没点我不发', gid)
            else:
                self.logger.debug('表情：群 %s 观察模式，不发', gid)
            return False
        return True

    # ---------- 按语境挑（模型选标签，至少命中 2 个才发） ----------
    def pick_by_tags(self, context, need=2):
        """从候选里让模型挑一张：给 30 张的标签清单，只让它报编号。

        以前是让它报标签、再去找同时命中 2 个标签的图——标签是全局词表，
        模型常报出「存在但没和别的标签同时出现」的组合，结果一张都发不出去。
        """
        if not self.tags:
            return None
        raw = self.ctx.get('llm:raw')
        pool = []
        for tag, paths in self.tags.items():
            for path in paths:
                pool.append((path, tag))
        by_path = {}
        for path, tag in pool:
            by_path.setdefault(path, set()).add(tag)
        items = list(by_path.items())
        if not items:
            return None
        if raw is None:
            return self.pick(context)
        sample = random.sample(items, min(30, len(items)))
        lines = ['%d. %s' % (i + 1, ' / '.join(sorted(tags))) for i, (_, tags) in enumerate(sample)]
        payload = {
            'model': self.cfg('llm.model') or 'deepseek-chat',
            'messages': [
                {'role': 'system',
                 'content': '你是表情包选择器。从候选里挑一张最贴合对话的；没有合适的就输出 NONE。'
                            '只输出编号或 NONE，不要解释。'},
                {'role': 'user',
                 'content': '候选：\n%s\n\n对话：%s\n\n最合适的编号：'
                            % (chr(10).join(lines), (context or '')[-300:])}],
            'temperature': 0.3, 'max_tokens': 8}
        try:
            data = self.model_request(raw, payload, kind='meme-pick', timeout=15)
            out = (data['choices'][0]['message']['content'] or '').strip()
        except TaskBusy as error:
            self.logger.info('表情选择模型繁忙，跳过（%s）', error.reason)
            return None
        except Exception as error:
            self.logger.warning('表情选择失败: %s', error)
            return None
        self.logger.info('[表情] 模型选择：%s', out[:20])
        digits = ''.join(ch for ch in out if ch.isdigit())
        if not digits:
            return None
        idx = int(digits)
        if 1 <= idx <= len(sample):
            return sample[idx - 1][0]
        return None

    def maybe_send(self, payload, user_text='', reply_text=''):
        """回完话顺手发一张表情：限流 + 语境匹配，不贴就不发。"""
        key = payload.get('group_id') if payload.get('kind') == 'group' else payload.get('user_id')
        if not self.group_open(payload, mention=True):
            return False
        if not self.tags or not self.allowed(key):
            return False
        path = self.pick_by_tags('%s -> %s' % (user_text or '', reply_text or ''), 2)
        if not path:
            return False
        if self.send(payload, path=path):
            self.note(key)
            self.logger.info('表情：%s', os.path.basename(path))
            return True
        return False

    def pick(self, context='', avoid=None):
        if not self.tags:
            return None
        text = str(context or '').lower()
        scored = []
        for tag, paths in self.tags.items():
            if tag and tag.lower() in text:
                scored.append((len(tag), paths))
        if scored:
            scored.sort(key=lambda item: -item[0])
            pool = scored[0][1]
        else:
            pool = [p for paths in self.tags.values() for p in paths]
        candidates = [p for p in pool if p != avoid] or pool
        return random.choice(candidates) if candidates else None

    def send(self, payload, path=None, context=''):
        path = path or self.pick(context)
        if not path or not os.path.exists(path):
            return False
        try:
            with open(path, 'rb') as handle:
                data = handle.read()
        except OSError as error:
            self.logger.warning('读表情失败: %s', error)
            return False
        segment = {'type': 'image', 'data': {'file': 'base64://' + base64.b64encode(data).decode()}}
        ok, hits = outbound_check(self.ctx, payload, context or '')
        if not ok:
            self.logger.warning('表情上下文命中安全策略，未发送: %s', hits)
            return False
        if payload.get('kind') == 'group':
            action = 'send_group_msg'
            api_payload = {'group_id': payload.get('group_id'), 'message': [segment]}
        else:
            action = 'send_private_msg'
            api_payload = {'user_id': payload.get('user_id'), 'message': [segment]}
        if delivery.is_shadow(self.ctx):
            delivery.record_simulated(self.ctx, kind='meme', action=action,
                                      payload=payload, text='[表情] %s' % os.path.basename(path))
            return False
        result = delivery.call_external(self.ctx, action, api_payload, kind='meme')
        state = result.get('delivery')
        if state == 'confirmed':
            return True
        self.logger.warning('发表情未确认（%s，%s）', state, result.get('reason') or '')
        return False

    # ---------- 存 ----------
    def save(self, data, tag, tags=None):
        if getattr(self, '_closed', False):
            return ''
        try:
            _, ext = net.validate_image(data, max_bytes=self.max_download, max_pixels=MAX_PIXELS)
        except net.DownloadError:
            return ''
        tag = safe_tag(tag)
        folder = os.path.join(self.root, tag)
        name = hashlib.sha1(data).hexdigest()[:16] + '.' + ext
        path = os.path.join(folder, name)
        with self._lock:
            if self._closed:
                return ''
            try:
                os.makedirs(folder, exist_ok=True)
                if not os.path.exists(path):
                    tmp = None
                    try:
                        with tempfile.NamedTemporaryFile(dir=folder, suffix='.tmp', delete=False) as handle:
                            tmp = handle.name
                            handle.write(data)
                        os.replace(tmp, path)
                    finally:
                        if tmp and os.path.exists(tmp):
                            os.remove(tmp)
            except OSError:
                return ''
            label = [safe_tag(t) for t in (tags or [tag])]
            record = {'file': path, 'tags': label, 'ts': int(time.time())}
            try:
                os.makedirs(os.path.dirname(self.index) or '.', exist_ok=True)
                with open(self.index, 'a', encoding='utf-8') as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + '\n')
            except OSError:
                pass
        return path

    def _download_image(self, url, meta=None, deadline=None):
        """按共享下载安全策略取一张图；返回 (data, error_reason)。"""
        meta = meta if isinstance(meta, dict) else {}
        url = str(url or '')
        source = str(meta.get('source') or 'unknown')
        if delivery.is_shadow(self.ctx):
            delivery.record_simulated(self.ctx, kind='external', action='meme_download',
                                      payload={'source': source}, text='')
            return None, 'simulated'
        if not url:
            return None, 'bad_url'
        if getattr(self, '_closed', False):
            return None, 'closed'
        if deadline is None:
            deadline = time.monotonic() + float(self.download_timeout or 15)
        timeout = max(0.1, min(float(self.download_timeout or 15),
                               float(deadline) - time.monotonic()))

        def download():
            if self._closed:
                return None
            # 统一图片入口：体积硬上限、逐跳重定向、共享截止时间，
            # 并用实际内容与像素上限校验，拒绝仅凭签名的伪造/损坏图片。
            data, _mime, _ext = net.download_image(
                url, max_bytes=self.max_download, timeout=timeout,
                headers={'User-Agent': 'Mozilla/5.0'}, max_pixels=MAX_PIXELS,
                purpose='image', deadline=deadline)
            return data

        try:
            data = self.run_task('io', download)
        except TaskBusy as error:
            self.logger.info('表情图片下载排队繁忙，跳过（%s）', error.reason)
            return None, 'busy'
        except net.DownloadError as error:
            # 只记录固定枚举，不记录 URL、查询串和上游响应正文。
            self.logger.info('表情图片下载被拒绝或失败（%s）', error.reason)
            return None, error.reason
        return data, ''

    def _auto_save_allowed(self, payload):
        """私聊纯图片自动收藏：明确检查授权主体、配置开关与直接来源。"""
        if not payload or payload.get('kind') != 'private':
            return False
        if getattr(self, 'auto_save_private', False) is not True or self._closed:
            return False
        if is_consumed(payload) or str(payload.get('text') or '').strip():
            return False
        if is_blocked(payload) or payload.get('sensitive'):
            return False
        if any(payload.get(k) for k in ('forwards', 'quoted', 'reply', 'reply_to',
                                         'reply_message_id', 'reply_user_id', 'injection')):
            return False
        images = list(payload.get('images') or [])
        metas = list(payload.get('image_meta') or [])
        # 元数据缺失或与图片数量不一致时保守拒绝。
        if not images or len(metas) != len(images):
            return False
        # 只收藏当前消息直接带来的图片；引用/转发/补挂的图片不自动入库。
        if any(not isinstance(meta, dict) or meta.get('source') != 'direct'
               or meta.get('url', url) != url for meta, url in zip(metas, images)):
            return False
        try:
            owner = int(str(self.cfg('commands.owner') or self.cfg('persona.owner') or 0))
        except (TypeError, ValueError):
            owner = 0
        if owner <= 0:
            return False
        try:
            uid = int(str(payload.get('user_id') or 0))
        except (TypeError, ValueError):
            return False
        return uid == owner

    def save_from(self, payload, tag):
        payload = payload if isinstance(payload, dict) else {}
        urls = list(payload.get('images') or [])
        metas = list(payload.get('image_meta') or [])
        if not urls:
            return '把图片和「/表情 存 <标签>」一起发过来，我才存得下'
        if delivery.is_shadow(self.ctx):
            delivery.record_simulated(self.ctx, kind='external', action='meme_download',
                                      payload=payload, text='')
            return '影子模式：未下载图片'
        saved = 0
        errors = []
        # 整批共享一个下载预算，禁止每张图片重新获得完整超时。
        deadline = time.monotonic() + float(self.download_timeout or 15)
        for index, url in enumerate(urls[:12]):
            if self._closed or time.monotonic() >= deadline:
                break
            meta = metas[index] if index < len(metas) and isinstance(metas[index], dict) else {}
            if not meta.get('url'):
                meta = dict(meta, url=url)
            data, reason = self._download_image(url, meta, deadline=deadline)
            if data is None:
                if reason and reason not in errors:
                    errors.append(reason)
                continue
            # 下载期间插件可能已卸载：写入前再次确认实例仍有效。
            if self._closed or time.monotonic() >= deadline:
                break
            if self.save(data, tag):
                saved += 1
        if not saved:
            if 'too_large' in errors:
                return '这次一张都没存下来，图片超过大小上限'
            if any(r in ('bad_url', 'bad_redirect', 'private_address', 'dns_failed') for r in errors):
                return '这次一张都没存下来，图片地址不允许下载'
            if any(r in ('bad_media',) for r in errors):
                return '这次一张都没存下来，图片格式不支持'
            if 'simulated' in errors:
                return '影子模式：未下载图片'
            return '这次一张都没存下来，图可能过期了'
        self.scan()
        total = sum(len(v) for v in self.tags.values())
        return '存好了，标签「%s」，现在一共 %d 张' % (safe_tag(tag), total)

    # ---------- 删 ----------
    def delete(self, keyword):
        keyword = str(keyword or '').strip()
        if not keyword:
            return '用法：/表情 删 <标签或关键词>'
        removed, keep_paths = 0, set()
        for path in list(self.files):
            tag = os.path.basename(os.path.dirname(path))
            if keyword in tag or keyword in os.path.basename(path):
                try:
                    os.remove(path)
                    removed += 1
                except OSError:
                    pass
            else:
                keep_paths.add(path)
        # 索引里指向已删文件的记录一并清掉
        if removed and os.path.exists(self.index):
            rows = []
            try:
                with open(self.index, encoding='utf-8') as handle:
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except ValueError:
                            continue
                        if (item.get('file') or '') in keep_paths:
                            rows.append(item)
                with open(self.index, 'w', encoding='utf-8') as handle:
                    for item in rows:
                        handle.write(json.dumps(item, ensure_ascii=False) + '\n')
            except OSError:
                pass
        self.scan()
        return ('删了 %d 张' % removed) if removed else ('没找到匹配「%s」的表情' % keyword)

    # ---------- 命令 ----------
    def cmd_meme(self, payload, rest):
        arg = (rest or '').strip()
        if delivery.is_shadow(self.ctx) and not arg.startswith(('列表', 'list', 'ls', '存', '加', '删')):
            if not self.tags:
                return '表情库还是空的'
            self.send(payload, context=arg)
            return '影子模式：表情未真实发送'
        if not arg:
            return '' if self.send(payload) else '表情库还是空的'
        if arg in ('列表', 'list', 'ls'):
            if not self.tags:
                return '表情库还是空的'
            lines = ['表情库（%d 张）：' % sum(len(v) for v in self.tags.values())]
            for tag, paths in sorted(self.tags.items(), key=lambda kv: -len(kv[1])):
                lines.append('  %s：%d 张' % (tag, len(paths)))
            return chr(10).join(lines)
        if arg.startswith('存') or arg.startswith('加'):
            tag = arg[1:].strip() or '默认'
            return self.save_from(payload, tag)
        if arg.startswith('删'):
            return self.delete(arg[1:].strip())
        return '' if self.send(payload, context=arg) else '没有「%s」这类表情' % arg

    def _auto_save_bg(self, payload, tag):
        if self._closed:
            return
        try:
            self.save_from(payload, tag)
        except Exception as error:
            self.logger.warning('自动收藏图片失败: %s', type(error).__name__)

    # ---------- 私聊发图自动入库 ----------
    def _sticker(self, payload):
        metas = payload.get('image_meta') or []
        return any(str(item.get('kind')) == 'sticker' for item in metas if isinstance(item, dict))

    def reply_sticker(self, payload):
        """群里收到纯表情包：按概率回一张表情，然后让 persona 闭嘴。"""
        key = payload.get('group_id') if payload.get('kind') == 'group' else payload.get('user_id')
        now = time.time()
        if not self.group_open(payload, mention=bool(payload.get('at_me'))):
            return False
        if not self.tags or not self.allowed(key):
            return False
        if now - self.last_sticker.get(str(key), 0) < self.group_cooldown:
            return False
        if random.random() > self.group_sticker_chance:
            return False
        path = self.pick('')
        if path and self.send(payload, path=path):
            self.last_sticker[str(key)] = now
            self.note(key)
            self.logger.info('表情包回复：%s', os.path.basename(path))
            return True
        return False

    @staticmethod
    def emotion_tag(text):
        body = str(text or '')
        groups = (
            ('开心', ('笑死', '哈哈', '搞笑', '好笑', '乐死', '绷不住', '难绷', '草')),
            ('可爱', ('可爱', '萌', '贴贴', '抱抱', '心化', '乖')),
            ('无语', ('离谱', '无语', '什么鬼', '服了', '逆天', '？？', '这也行')),
            ('生气', ('生气', '气死', '烦', '讨厌', '哼', '别')),
            ('委屈', ('委屈', '哭', '难过', '呜呜', '难受')),
            ('震惊', ('震惊', '卧槽', '我靠', '真的假的', '？？', '惊了')),
        )
        for tag, words in groups:
            if any(word in body for word in words):
                return tag
        return ''

    def maybe_send_group(self, payload, user_text='', reply_text=''):
        """群聊文字回复后，按情绪和概率补一张表情。"""
        key = payload.get('group_id')
        now = time.time()
        # persona 已经过了它那道闸，这里 mention=True：只补 off / 不在群聊开关里的情况
        if not self.group_open(payload, mention=True):
            return False
        if not self.tags or not self.allowed(key):
            return False
        if now - self.last_after.get(str(key), 0) < self.after_cooldown:
            return False
        emotion = self.emotion_tag(reply_text)
        chance = self.group_after_chance
        if emotion:
            chance = max(chance, self.group_emotion_chance)
        if random.random() > chance:
            return False
        context = '%s %s %s' % (emotion, user_text or '', reply_text or '')
        path = self.pick(context)
        if path and self.send(payload, path=path):
            self.last_after[str(key)] = now
            self.note(key)
            self.logger.info('群聊补表情：%s', os.path.basename(path))
            return True
        return False

    def on_message(self, payload):
        if not payload or is_consumed(payload) or self._closed:
            return None
        kind = payload.get('kind')
        if kind == 'private':
            if (payload.get('images') and not (payload.get('text') or '').strip()
                    and self._auto_save_allowed(payload)):
                # 私聊图片自动收藏走 io 后台队列：不阻塞消息总线与回复链路。
                snapshot = {'images': list(payload['images'][:12]),
                            'image_meta': [dict(m) for m in payload['image_meta'][:12]]}
                submitted = self.submit_task('io', self._auto_save_bg, snapshot, self.auto_save_tag)
                if not submitted:
                    self.logger.info('自动收藏图片队列已满或不可用（%s），跳过', submitted.reason)
            return None
        if kind != 'group' or not self._sticker(payload):
            return None
        text = str(payload.get('text') or '').strip()
        pure = not text or text in ('[图片]', '[表情]', '[动画表情]')
        if not pure:
            return None
        # 纯表情包：能发就发，发不了也保持安静，不转成文字回复
        self.reply_sticker(payload)
        mark_handled(payload)
        return None


PLUGIN = MemePlugin
