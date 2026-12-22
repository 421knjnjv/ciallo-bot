# -*- coding: utf-8 -*-
"""旁路比对：拿历史聊天回放进新框架，看「决策」和「回复」跟旧脑差多少。

用法：
    python3 tools/replay.py --config data/config.json --group 20001 --dry
    python3 tools/replay.py --config data/config.json --private 10001 --dry
"""
import argparse
import difflib
import json
import os
import sys
import time
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader            # noqa: E402
from core.credentials import CredentialError, credential
from core.persona_card import PersonaError, load as load_persona
from core.config import Config     # noqa: E402
from core.context import AppContext  # noqa: E402


def load_pairs(log_file, kind, key):
    """取「用户说了话 → 助手回了话」的配对。"""
    rows = []
    try:
        with open(log_file, encoding='utf-8') as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if item.get('kind') != kind or str(item.get('key')) != str(key):
                    continue
                rows.append(item)
    except FileNotFoundError:
        return []
    pairs = []
    for idx, item in enumerate(rows):
        if item.get('role') != 'user':
            continue
        for follow in rows[idx + 1:idx + 3]:
            if follow.get('role') == 'assistant' and follow.get('text'):
                pairs.append({'user': item, 'reply': follow})
                break
    return pairs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--day', default=time.strftime('%Y-%m-%d'))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument('--group', type=int)
    scope.add_argument('--private', type=int)
    parser.add_argument('--config', required=True)
    parser.add_argument('--logs', help='日志目录，默认读取所选人格的日志')
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--dry', action='store_true', help='不调模型，只看决策')
    args = parser.parse_args()
    try:
        day = time.strftime('%Y-%m-%d', time.strptime(args.day, '%Y-%m-%d'))
    except ValueError:
        parser.error('日期必须使用 YYYY-MM-DD')
    if args.limit <= 0:
        parser.error('--limit 必须为正数')
    config = Config(args.config).load(strict=True)
    try:
        service = load_persona(config)
        llm = config.get('llm', {}) or {}
        if not args.dry and (not llm.get('api') or not llm.get('model') or not credential(llm, 'key')):
            parser.error('在线回放需要配置模型地址、模型名和凭据')
    except (PersonaError, CredentialError) as error:
        parser.error(str(error))
    from core.persona_card.state import state_path
    ctx = AppContext(config)
    ctx.provide('persona_card', service)
    kind, key = ('private', args.private) if args.private is not None else ('group', args.group)
    logs = args.logs or state_path(ctx, config.get('chatlog.dir'), 'logs')
    log_file = os.path.join(logs, 'chat-%s.jsonl' % day)
    pairs = load_pairs(log_file, kind, key)
    print('找到可回放对话：%d 组（%s %s %s）' % (len(pairs), args.day, kind, key))
    if not pairs:
        return 1

    with tempfile.TemporaryDirectory(prefix='ciallo-replay-') as workspace:
        config.set('app.data_dir', workspace)
        config.set('persona.groups', [key] if kind == 'group' else [])
        return run_replay(ctx, args, kind, key, pairs)


def run_replay(ctx, args, kind, key, pairs):
    config = ctx.config
    conf = config.get('llm', {}) or {}
    calls = []

    def llm(messages, **kwargs):
        if args.dry:
            return '（dry）'
        payload = {'model': conf['model'], 'messages': messages,
                   'temperature': 0.85, 'max_tokens': 400}
        import urllib.request
        key_text = credential(conf, 'key')
        request = urllib.request.Request(
            conf['api'],
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={'Authorization': 'Bearer ' + key_text, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=90) as response:
            data = json.loads(response.read().decode())
        calls.append(len(messages))
        return data['choices'][0]['message']['content'].strip()

    ctx.provide('llm', llm)
    ctx.provide('sender', lambda payload, text: True)
    loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'memory', 'quality', 'persona'})

    sample = pairs[-args.limit:]
    ratios = []
    print('\n新旧回复对比（新框架 / 旧脑）：\n')
    for idx, pair in enumerate(sample, 1):
        payload = {
            'kind': kind,
            'group_id': key if kind == 'group' else None,
            'user_id': pair['user'].get('uid') or key,
            'nickname': pair['user'].get('name') or '',
            'text': pair['user'].get('text') or '',
            'at_me': True if kind == 'group' else False,
            'self_id': config.get('onebot.self_id'),
        }
        start = time.time()
        out = ctx.plugins['persona'].reply(payload, why='replay')
        cost = time.time() - start
        old = str(pair['reply'].get('text') or '')
        ratio = difflib.SequenceMatcher(None, out or '', old).ratio()
        ratios.append(ratio)
        print('[%d] 用户：%s' % (idx, payload['text'][:60]))
        print('    新：%s' % (out or '（不回）')[:120])
        print('    旧：%s' % old[:120])
        print('    相似度 %.2f ｜ 耗时 %.1f 秒' % (ratio, cost))
        print()

    if ratios:
        print('平均相似度：%.2f（样本 %d）' % (sum(ratios) / len(ratios), len(ratios)))
    loader.unload_all(ctx)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
