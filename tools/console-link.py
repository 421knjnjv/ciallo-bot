# -*- coding: utf-8 -*-
"""签发控制台访问链接（密钥模式）。

用法（在服务器上执行）：
    python3 tools/console-link.py                          # 打印 10 分钟有效的一次性链接
    python3 tools/console-link.py --ttl 3600               # 1 小时
    python3 tools/console-link.py --base https://console.example.invalid
    python3 tools/console-link.py --rotate                 # 换密钥：所有会话和链接立即失效

不打印密钥本身；链接里只有「过期时间 + 签名」。
"""
import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
import time

DEFAULT_CONFIG = './data/config.json'


def load_console(config_path):
    with open(config_path, encoding='utf-8') as handle:
        config = json.load(handle)
    console = config.get('console') or {}
    data_dir = (config.get('app') or {}).get('data_dir') or 'data'
    key_file = console.get('key_file') or 'console.key'
    if not os.path.isabs(key_file):
        key_file = os.path.join(data_dir, key_file)
    return console, os.path.abspath(key_file)


def read_key(path):
    with open(path, encoding='utf-8') as handle:
        key = handle.read().strip()
    if len(key) < 32:
        raise SystemExit('密钥文件内容太短：%s' % path)
    return key


def rotate(path):
    key = secrets.token_hex(32)
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(key + '\n')
    os.chmod(path, 0o600)
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description='签发 ciallo-bot 控制台的一次性访问链接')
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    parser.add_argument('--ttl', type=int, default=0, help='链接有效期（秒），默认用配置里的 link_ttl')
    parser.add_argument('--base', default='', help='站点地址，例如 https://console.example.invalid')
    parser.add_argument('--rotate', action='store_true', help='重新生成密钥文件（会让所有会话失效）')
    args = parser.parse_args(argv)

    console, key_path = load_console(args.config)
    mode = (console.get('auth') or 'password').lower()
    if mode != 'key':
        print('注意：当前 console.auth = %r，控制台还在用口令模式；'
              '把配置改成 "auth": "key" 并重启后链接才会生效。' % mode, file=sys.stderr)

    if args.rotate:
        rotate(key_path)
        print('已轮换密钥：%s（权限 0600）' % key_path)
        print('所有已签发的会话和链接都已失效。')
        return 0

    if not os.path.isfile(key_path):
        raise SystemExit('找不到密钥文件：%s\n先让控制台以 key 模式启动一次，它会自动生成；'
                         '或者加 --rotate 直接生成。' % key_path)
    key = read_key(key_path)

    ttl = args.ttl or int(console.get('link_ttl') or 600)
    exp = int(time.time()) + ttl
    sig = hmac.new(key.encode('utf-8'), ('link:%d' % exp).encode('utf-8'), hashlib.sha256).hexdigest()[:32]
    token = '%d.%s' % (exp, sig)
    path = '/auth?t=' + token

    base = args.base.rstrip('/')
    print(base + path if base else path)
    print('\n有效期：%d 分钟，一次性；打开后会话保持 %d 天。'
          % (max(1, ttl // 60), int(console.get('session_days') or 30)), file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
