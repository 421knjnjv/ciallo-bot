# -*- coding: utf-8 -*-
"""管理控制台的动态码（TOTP）密钥。

用法（在服务器上执行）：
    python3 tools/console-totp.py show      # 打印绑定信息（otpauth:// 链接 + 密钥）
    python3 tools/console-totp.py show --qr # 有 qrencode 时直接出二维码
    python3 tools/console-totp.py rotate    # 换密钥：所有认证器都要重新绑定

密钥文件默认是 <data_dir>/console.totp（0600），由控制台首次以动态码模式启动时生成。
"""
import argparse
import base64
import json
import os
import secrets
import shutil
import subprocess
import sys
from urllib.parse import quote

DEFAULT_CONFIG = './data/config.json'


def load_config(path):
    with open(path, encoding='utf-8') as handle:
        config = json.load(handle)
    console = config.get('console') or {}
    data_dir = (config.get('app') or {}).get('data_dir') or 'data'
    totp_file = console.get('totp_file') or 'console.totp'
    if not os.path.isabs(totp_file):
        totp_file = os.path.join(data_dir, totp_file)
    return console, os.path.abspath(totp_file)


def read_secret(path):
    with open(path, encoding='utf-8') as handle:
        secret = handle.read().strip().replace(' ', '').upper()
    if len(secret) < 16:
        raise SystemExit('密钥文件内容太短：%s' % path)
    return secret


def write_secret(path):
    secret = base64.b32encode(secrets.token_bytes(20)).decode('ascii').rstrip('=')
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(secret + '\n')
    os.chmod(path, 0o600)
    return secret


def uri_for(secret, label, issuer):
    return ('otpauth://totp/%s?secret=%s&issuer=%s&period=30&digits=6&algorithm=SHA1'
            % (quote(label), secret, quote(issuer)))


def main(argv=None):
    parser = argparse.ArgumentParser(description='ciallo-bot 控制台动态码密钥')
    parser.add_argument('action', choices=['show', 'rotate'], nargs='?', default='show')
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    parser.add_argument('--label', default='ciallo-bot:admin')
    parser.add_argument('--issuer', default='ciallo-bot')
    parser.add_argument('--qr', action='store_true', help='用 qrencode 输出二维码（如已安装）')
    parser.add_argument('--pair', default='', help='输出 PWA 配对链接的站点地址，例如 https://console.example.invalid')
    args = parser.parse_args(argv)

    console, path = load_config(args.config)
    mode = (console.get('auth') or 'password').lower()

    if args.action == 'rotate':
        if not os.path.isfile(path):
            print('还没有密钥文件，直接生成：%s' % path)
        write_secret(path)
        print('已轮换动态码密钥：%s（0600）' % path)
        print('所有已绑定的认证器都需要重新绑定，已登录会话不受影响（会话用的是另一套签名）。')
        return 0

    if not os.path.isfile(path):
        raise SystemExit('找不到密钥文件：%s\n先让控制台以 totp 模式启动一次，或运行 '
                         'python3 tools/console-totp.py rotate 生成。' % path)
    secret = read_secret(path)
    uri = uri_for(secret, args.label, args.issuer)

    if mode not in ('totp', 'password+totp'):
        print('提示：当前 console.auth = %r，动态码还没启用。' % mode, file=sys.stderr)

    print('issuer : %s' % args.issuer)
    print('account: %s' % args.label)
    print('secret : %s' % secret)
    print('uri    : %s' % uri)

    if args.pair:
        base = args.pair.rstrip('/')
        print()
        print('配对链接（密钥在 # 片段里，不会发给服务器）：')
        print('%s/otp#secret=%s&label=%s' % (base, secret, quote(args.label)))
        print('在手机浏览器打开即可绑定；这条消息用完请删掉。', file=sys.stderr)
        return 0

    if args.qr:
        binary = shutil.which('qrencode')
        if not binary:
            print('\n没有 qrencode，直接上面这串 secret 手动添加即可。', file=sys.stderr)
        else:
            print()
            subprocess.run([binary, '-t', 'ANSIUTF8', uri])
    else:
        print('\n在认证器里选「手动输入」：类型 TOTP、密钥填 secret、位数 6、周期 30 秒。', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
