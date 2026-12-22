# -*- coding: utf-8 -*-
"""迁移自检：memory.json + chat 日志 → 分层库；幂等；窗口抬回。"""
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.memory import migrate  # noqa: E402
from plugins.memory.store import SqliteStore  # noqa: E402

FAILS = []
NOW = time.time()


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def write_fixture(tmp):
    old = NOW - 3600
    mem = {'private': {'1000000002': [
                {'role': 'user', 'content': '旧窗口的一条', 'ts': old},
                {'role': 'assistant', 'content': '旧窗口的回答', 'ts': old + 1}]},
           'groups': {'2000000005': [
                {'role': 'user', 'content': '群里旧的一条', 'ts': old + 2, 'name': '主人'}]},
           'summaries': {'groups': {'2000000005': '以前聊过换服务器的事，最后决定先不动。'}},
           'archived': {'groups': {'2000000005': 42}, 'private': {}},
           'windows': {}}
    with open(os.path.join(tmp, 'memory.json'), 'w', encoding='utf-8') as handle:
        json.dump(mem, handle, ensure_ascii=False)
    os.makedirs(os.path.join(tmp, 'logs'), exist_ok=True)
    rows = [
        {'ts': old - 100, 'kind': 'group', 'key': '2000000005', 'role': 'user', 'text': '太老的日志'},
        {'ts': NOW - 60, 'kind': 'group', 'key': '2000000005', 'role': 'user', 'name': '主人', 'text': '日志里更新的那条'},
        {'ts': NOW - 30, 'kind': 'group', 'key': '2000000005', 'role': 'assistant', 'text': '日志里我的回复'},
        {'ts': NOW - 20, 'kind': 'group', 'key': '999999', 'role': 'user', 'text': '测试污染会话'},
        {'ts': NOW - 10, 'kind': 'private', 'key': '1000000002', 'role': 'user', 'text': '私聊补的一条'},
    ]
    with open(os.path.join(tmp, 'logs', 'chat-%s.jsonl' % time.strftime('%Y-%m-%d')), 'w',
              encoding='utf-8') as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + '\n')
        handle.write('{ 半行坏的\n')


def main():
    tmp = tempfile.mkdtemp()
    write_fixture(tmp)
    store = SqliteStore(os.path.join(tmp, 'memory.db'), journal_dir=os.path.join(tmp, 'journal'),
                        live_max=60)
    stats = migrate.run(store, tmp, os.path.join(tmp, 'journal'), live_max=60)
    check('窗口导入', stats['windows'] == 3, stats)
    check('摘要导入', stats['summaries'] == 1, stats)
    check('归档计数导入', stats['archived'] == 42, stats)
    check('只导比旧窗口新的日志', stats['logs'] == 3, stats)
    check('坏行被记下', stats['bad_lines'] == 1, stats)
    counts = store.counts()
    check('摘要落在 DL3', counts.get('DL3', {}).get('n') == 1, counts)
    check('测试污染会话被跳过',
          not any(session[1] == '999999' for session in store.sessions()), store.sessions())
    check('最近窗口抬回 L1', counts.get('L1', {}).get('n', 0) >= 2, counts)

    again = migrate.run(store, tmp, os.path.join(tmp, 'journal'))
    check('重跑幂等（跳过）', again.get('skipped') == 'already', again)

    total_before = sum(v['n'] for v in store.counts().values())
    store2 = SqliteStore(os.path.join(tmp, 'memory2.db'), journal_dir=os.path.join(tmp, 'journal2'))
    again2 = migrate.run(store2, tmp, os.path.join(tmp, 'journal2'))
    total_after = sum(v['n'] for v in store2.counts().values())
    check('换库重导不重复太多', total_after == total_before, (total_before, total_after))
    report = os.path.join(tmp, 'memory-migrate-report.json')
    check('写了迁移报告', os.path.exists(report), report)
    store.close()
    store2.close()

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
