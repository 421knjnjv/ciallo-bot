"""管理员 SSH 终端扫码。所有失败只显示固定状态。"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import qrcode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import secure
from plugins.bili import credentials
from plugins.bili.inspector import API, BROWSER_HEADERS, checked_url

PASSPORT = 'https://passport.bilibili.com/x/passport-login/web/qrcode/'
PATH = Path(credentials.DEFAULT_FILE)


def login_proxy():
    proxy = os.getenv('BILI_PROXY', '').strip()
    if proxy:
        return proxy
    try:
        config = json.loads((ROOT / 'data/config.json').read_text(encoding='utf-8'))
        proxy = config.get('bili', {}).get('proxy')
    except (OSError, ValueError, AttributeError, RecursionError):
        return None
    return (proxy.strip() or None) if isinstance(proxy, str) else None


def from_jar(jar):
    data = {}
    for item in jar:
        if (item.name not in credentials.NAMES or item.is_expired()
                or item.domain.lower() not in ('.bilibili.com', 'bilibili.com')
                or not item.domain_specified or item.path != '/'):
            continue
        if item.name in data:
            raise ValueError()
        data[item.name] = item.value
        if item.name == 'SESSDATA' and item.expires:
            data['expires'] = item.expires
    return credentials.validate(data)


async def query(client, url, *, headers=None, params=None):
    checked_url(url, {'passport.bilibili.com', 'api.bilibili.com'})
    headers = {**BROWSER_HEADERS, **(headers or {})}
    async with client.stream('GET', url, headers=headers, params=params) as response:
        if response.status_code != 200:
            raise ValueError()
        buf = bytearray()
        async for part in response.aiter_bytes(8192):
            buf.extend(part)
            if len(buf) > 262144:
                raise ValueError()
        obj = json.loads(buf)
        if obj.get('code') != 0 or not isinstance(obj.get('data'), dict):
            raise ValueError()
        return obj['data']


async def verify(client, data):
    client.cookies.clear()
    header = '; '.join(f'{k}={v}' for k, v in credentials.cookies(data).items())
    result = await query(client, API + '/x/web-interface/nav', headers={'Cookie': header})
    if result.get('isLogin') is not True:
        raise ValueError()


async def login(client, path):
    qr = await query(client, PASSPORT + 'generate')
    checked_url(qr['url'], {'account.bilibili.com', 'passport.bilibili.com'})
    key = qr['qrcode_key']
    if not isinstance(key, str) or not key or len(key) > 256:
        raise ValueError()
    code = qrcode.QRCode(border=2)
    code.add_data(qr['url'])
    code.print_ascii(tty=True)
    print('请用哔哩哔哩客户端扫码')
    while True:
        await asyncio.sleep(3)
        result = await query(client, PASSPORT + 'poll', params={'qrcode_key': key})
        status = result['code']
        if status == 86101:
            continue
        if status == 86090:
            print('等待手机确认')
            continue
        if status == 86038:
            print('二维码已过期')
            return 1
        if status != 0:
            raise ValueError()
        data = from_jar(client.cookies.jar)
        await asyncio.sleep(1.5)
        await verify(client, data)
        credentials.save(path, data)
        print('登录有效，凭据已保存')
        return 0


async def main(action):
    with credentials.private_http():
        async with httpx.AsyncClient(proxy=login_proxy(), trust_env=False,
                                     follow_redirects=False, timeout=10) as client:
            if action == 'status':
                data = credentials.load(PATH)
                if data:
                    await verify(client, data)
                print('有效' if data else '匿名', time.strftime('%F %T'))
                return 0
            if action != 'login' or not sys.stdout.isatty() or not sys.stdin.isatty():
                print('请在 SSH 交互终端使用 login 或 status')
                return 1
            PATH.parent.mkdir(mode=0o700, exist_ok=True)
            credentials.check_folder(PATH.parent)
            with secure.file_lock(str(PATH)):
                async with asyncio.timeout(180):
                    return await login(client, PATH)


if __name__ == '__main__':
    try:
        sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) == 2 else '')))
    except (Exception, KeyboardInterrupt):
        print('登录失效或检查失败', time.strftime('%F %T'))
        sys.exit(1)
