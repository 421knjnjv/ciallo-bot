#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开源码树审计工具（通用规则）。

用于在开源仓库中检查两类问题：
  --check-files      禁止目录/文件、备份、数据库、日志、密钥、缓存、原 Git 目录
  --check-sensitive  常见密钥格式、非空凭据字面量、私网地址、本机绝对路径等
  --strict           把警告也视为失败（例如可疑的非示例凭据、占位符缺失）

只包含公开通用规则，不内置任何真实凭据或私有身份数据。
退出码：0 通过；1 发现问题；2 参数或运行错误。
"""
import argparse
import json
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------- 文件规则
# 根目录禁止的运行/历史目录（注意 plugins/shadow 是源码，不在禁止之列）
FORBIDDEN_ROOT_DIRS = (
    'data', 'prod', 'shadow', 'backups', 'eval', '.git', '.venv', 'venv',
    'secrets', 'personas', 'cards', '__pycache__', '.pytest_cache', '.mypy_cache',
)
# 任意位置禁止的目录名
FORBIDDEN_ANY_DIRS = (
    '__pycache__', '.git', '.pytest_cache', '.mypy_cache', '.venv', 'secrets',
)
FORBIDDEN_NAME_PATTERNS = (
    re.compile(r'\.bak($|[-_.])', re.I),
    re.compile(r'\.(orig|rej|tmp|log|db|db-wal|db-shm|sqlite|sqlite3|jsonl)$', re.I),
    re.compile(r'\.(key|pem|p12|pfx|crt|secret|totp|token|credentials)$', re.I),
    re.compile(r'\.tgz$|\.tar$|\.tar\.gz$|\.zip$', re.I),
    re.compile(r'\.py[cod]$', re.I),
    re.compile(r'^\.env(\..+)?$', re.I),
    re.compile(r'^\.DS_Store$', re.I),
)
# 允许的二进制文件（仅限必要前端图标）
ALLOWED_BINARY_SUFFIXES = ('.png', '.ico')
TEXT_SUFFIXES = (
    '.py', '.md', '.json', '.js', '.mjs', '.css', '.html', '.webmanifest',
    '.txt', '.yml', '.yaml', '.toml', '.ini', '.cfg', '.example', '.gitignore',
)
TEXT_NAMES = ('.gitignore', 'LICENSE', 'NOTICE')

# ---------------------------------------------------------------- 敏感规则
SECRET_PATTERNS = (
    ('private-key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('aws-access-key', re.compile(r'\bAKIA[0-9A-Z]{16}\b')),
    ('github-token', re.compile(r'\bgh[pousr]_[A-Za-z0-9]{20,}\b')),
    ('slack-token', re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b')),
    ('google-api-key', re.compile(r'\bAIza[0-9A-Za-z_-]{20,}\b')),
    ('openai-like-key', re.compile(r'\bsk-[A-Za-z0-9_-]{20,}\b')),
    ('bearer-literal', re.compile(r'Bearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{20,}')),
)
# JSON 中非空凭据字段（值为空串、placeholder 或环境变量表达式时放行）
CREDENTIAL_KEYS = frozenset((
    'password', 'passwd', 'secret', 'token', 'api_key', 'apikey',
    'private_key', 'access_key', 'client_secret', 'receive_token',
    'balance_key', 'authorization',
))
PLACEHOLDER_VALUES = re.compile(
    r'(?:CHANGE_ME|REPLACE_ME|TODO|placeholder|example|\$\{[A-Z_][A-Z0-9_]*\}|<[A-Z][A-Z0-9_ -]*>)', re.I)

PRIVATE_IPV4 = re.compile(
    r'\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|'
    r'172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|169\.254\.\d{1,3}\.\d{1,3})\b')
LOOPBACK_IPV4 = re.compile(r'\b127(?:\.\d{1,3}){3}\b')
PRIVATE_IPV6 = re.compile(r'\[(?:fc|fd|fe80|::1)[0-9a-fA-F:]*\]')

UNIX_PRIVATE_PATH = re.compile(
    r'(?<![\w/])/(?:root|home|Users|srv|opt|run|var/log|var/lib|mnt|media)/[\w./-]+|'
    r'\b[A-Za-z]:\\\\[^\s"\']+')
URL_WITH_PASSWORD = re.compile(r'[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@[^\s\'"]+', re.I)
# 10-12 位纯数字串（可能是 QQ 号/群号）；时间戳、纯零前缀等不提示
LONG_NUMBER = re.compile(r'(?<![\d.])(\d{10,12})(?![\d.])')

# 测试目录允许合成夹具：私网/保留 IP、示例手机号、示例号码段
TEST_DIR_NAMES = ('tests',)


def _is_test_path(rel):
    parts = rel.replace('\\', '/').split('/')
    return bool(parts) and parts[0] in TEST_DIR_NAMES


def _git_metadata(root):
    metadata = os.path.join(root, '.git')
    if os.path.islink(metadata) or not (os.path.isdir(metadata) or os.path.isfile(metadata)):
        return False
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    try:
        result = subprocess.run(
            ['git', '-C', root, 'rev-parse', '--show-toplevel', '--absolute-git-dir'],
            env=env, capture_output=True, check=True, timeout=5)
        top, git_dir = map(os.fsdecode, result.stdout.splitlines())
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return (os.path.realpath(top) == os.path.realpath(root)
            and (os.path.isfile(metadata) or os.path.realpath(git_dir) == os.path.realpath(metadata)))


def _iter_files(root, skip_git):
    def fail(error):
        raise error

    for dirpath, dirnames, filenames in os.walk(root, onerror=fail):
        if dirpath == root and skip_git:
            if '.git' in dirnames:
                dirnames.remove('.git')
            if '.git' in filenames:
                filenames.remove('.git')
        dirnames.sort()
        for directory, names in ((True, dirnames), (False, sorted(filenames))):
            for name in names:
                full = os.path.join(dirpath, name)
                if (directory and name not in FORBIDDEN_ANY_DIRS and not os.path.islink(full)
                        and (dirpath != root or name not in FORBIDDEN_ROOT_DIRS)):
                    continue
                rel = os.path.relpath(full, root).replace(os.sep, '/')
                yield rel, full, directory


def _looks_text(path, rel):
    name = os.path.basename(path)
    if name in TEXT_NAMES or rel.endswith('.example'):
        return True
    return path.lower().endswith(TEXT_SUFFIXES)


def _read_text(path):
    try:
        with open(path, 'rb') as handle:
            raw = handle.read()
        if b'\x00' in raw[:4096]:
            return None
        return raw.decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None


# ---------------------------------------------------------------- 文件检查
def check_files(root, skip_git=False):
    errors = []
    warnings = []
    total = 0
    for rel, full, directory in _iter_files(root, skip_git):
        total += not directory
        parts = rel.split('/')
        name = parts[-1]
        if (directory or len(parts) > 1) and parts[0] in FORBIDDEN_ROOT_DIRS:
            errors.append('%s: 禁止的根目录内容（%s）' % (rel, parts[0]))
            continue
        bad_dir = next((part for part in (parts if directory else parts[:-1]) if part in FORBIDDEN_ANY_DIRS), None)
        if bad_dir:
            errors.append('%s: 位于禁止目录 %s 内' % (rel, bad_dir))
            continue
        if name == '.git' or os.path.islink(full) or not os.path.isfile(full):
            errors.append('%s: 禁止的元数据文件、链接或特殊文件' % rel)
            continue
        matched = next((pat for pat in FORBIDDEN_NAME_PATTERNS if pat.search(name)), None)
        if matched:
            errors.append('%s: 禁止的文件类型/名称（%s）' % (rel, matched.pattern))
            continue
        if name.lower().endswith(ALLOWED_BINARY_SUFFIXES):
            continue
        if _read_text(full) is None:
            errors.append('%s: 文件无法以 UTF-8 文本读取' % rel)
        elif not _looks_text(full, rel):
            warnings.append('%s: 文本文件扩展名不在常规列表' % rel)
    return {'files': total, 'errors': errors, 'warnings': warnings}


# ---------------------------------------------------------------- 敏感检查
def _scan_json_credentials(rel, text, errors, warnings):
    try:
        data = json.loads(text)
    except RecursionError:
        errors.append('%s: JSON 嵌套过深，无法检查凭据' % rel)
        return
    except (ValueError, TypeError):
        return
    is_example = rel.startswith('examples/') or rel.endswith('.example.json')

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                child = '%s.%s' % (path, key) if path else str(key)
                norm = key.strip().lower()
                credential_key = norm in CREDENTIAL_KEYS or (
                    norm == 'key' and rel.rsplit('/', 1)[-1] != 'panel.json')
                if isinstance(value, str) and credential_key:
                    if value and not PLACEHOLDER_VALUES.fullmatch(value):
                        msg = '%s: JSON 字段 %s 存在非空字面量（长度 %d）' % (
                            rel, child, len(value))
                        if is_example:
                            errors.append(msg + '，示例配置应留空或使用占位符')
                        else:
                            warnings.append(msg)
                elif isinstance(value, bool):
                    if credential_key:
                        warnings.append('%s: JSON 字段 %s 为布尔值，请确认语义' % (rel, child))
                else:
                    walk(value, child)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, '%s[%d]' % (path, index))

    try:
        walk(data, '')
    except RecursionError:
        errors.append('%s: JSON 嵌套过深，无法检查凭据' % rel)


def check_sensitive(root, skip_git=False):
    errors = []
    warnings = []
    scanned = 0
    for rel, full, directory in _iter_files(root, skip_git):
        if rel == 'tools/audit_public_tree.py':
            continue
        if directory or os.path.islink(full) or not os.path.isfile(full):
            continue
        text = _read_text(full)
        if text is None:
            continue
        scanned += 1
        is_test = _is_test_path(rel)
        for lineno, line in enumerate(text.splitlines(), 1):
            where = '%s:%d' % (rel, lineno)
            # 纯哈希/ID 字面量（如 sha256、长 hex）不参与数字串检查
            check_line = re.sub(r'[0-9a-f]{16,}', '', line) if rel.lower().endswith('.json') else line
            for kind, pattern in SECRET_PATTERNS:
                match = pattern.search(line)
                if match:
                    # 测试中明确标注的合成密钥（demo/fake/example/synthetic/test）只记警告
                    token = match.group(0)
                    if is_test and re.search(r'demo|fake|example|synthetic|test', token, re.I):
                        warnings.append('%s: %s（测试合成夹具）' % (where, kind))
                    else:
                        errors.append('%s: 命中密钥格式规则 %s' % (where, kind))
            if URL_WITH_PASSWORD.search(line) and not is_test:
                errors.append('%s: URL 含内嵌账号密码' % where)
            if (PRIVATE_IPV6.search(line) or PRIVATE_IPV4.search(line)) and not is_test:
                errors.append('%s: 出现私网/链路本地地址' % where)
            path_match = UNIX_PRIVATE_PATH.search(line)
            if path_match:
                if is_test and re.search(r'/(etc|tmp)/', path_match.group(0)):
                    warnings.append('%s: 测试使用的系统路径样例' % where)
                else:
                    errors.append('%s: 出现本机绝对路径' % where)
            for value in LONG_NUMBER.findall(check_line):
                if value.startswith(('0', '17', '18', '19')) or re.fullmatch(r'0+', value):
                    continue
                # 明显的合成测试编号（如 2000000001 / 1000000002）放行
                if re.fullmatch(r'[12]0{6,}\d{1,3}', value):
                    continue
                # 常见数学常量（如 2^32）放行
                if int(value) >= 4000000000:
                    continue
                if not is_test:
                    warnings.append('%s: 出现长数字串（长度 %d，可能是 QQ/群号）' % (
                        where, len(value)))
        if rel.lower().endswith('.json'):
            _scan_json_credentials(rel, text, errors, warnings)
    return {'scanned': scanned, 'errors': errors, 'warnings': warnings}


def _dedupe(items):
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description='公开源码树审计（通用规则）')
    parser.add_argument('--root', default=BASE, help='待检查的仓库根目录（默认当前仓库）')
    parser.add_argument('--check-files', action='store_true', help='检查禁止目录/文件/缓存')
    parser.add_argument('--check-sensitive', action='store_true', help='检查密钥/凭据/私网地址/本机路径')
    parser.add_argument('--strict', action='store_true', help='把警告也视为失败')
    parser.add_argument('--quiet', action='store_true', help='只输出汇总')
    args = parser.parse_args(argv)
    if not (args.check_files or args.check_sensitive):
        parser.print_help()
        return 2
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print('根目录不存在：%s' % root, file=sys.stderr)
        return 2
    failed = False
    reports = []
    skip_git = _git_metadata(root)
    try:
        if args.check_files:
            reports.append(('files', check_files(root, skip_git)))
        if args.check_sensitive:
            reports.append(('sensitive', check_sensitive(root, skip_git)))
    except OSError:
        print('无法完整遍历待检查目录', file=sys.stderr)
        return 2
    for label, report in reports:
        errors = _dedupe(report['errors'])
        warnings = _dedupe(report['warnings'])
        count_key = 'files' if label == 'files' else 'scanned'
        print('[%s] 检查文件 %d 个；错误 %d；警告 %d' % (
            label, report[count_key], len(errors), len(warnings)))
        if not args.quiet:
            for item in errors:
                print('  ERROR ' + item)
            for item in warnings:
                print('  WARN  ' + item)
        if errors or (args.strict and warnings):
            failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
