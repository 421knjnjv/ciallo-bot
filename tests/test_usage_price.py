# -*- coding: utf-8 -*-
"""用量计价自检：高峰/空闲、节假日、搜索按次计费。"""
import json
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.usage import UsagePlugin  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def ts(text):
    return time.mktime(time.strptime(text, '%Y-%m-%d %H:%M'))


def main():
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'usage.jsonl')
    u = UsagePlugin.__new__(UsagePlugin)
    u.file = path
    u.holidays = set()
    u.search_price = 0.005

    check('工作日 10 点算高峰', u._in_peak(ts('2026-11-06 10:00')) is True)
    check('工作日 13 点算空闲', u._in_peak(ts('2026-11-06 13:00')) is False)
    check('周末算空闲', u._in_peak(ts('2026-11-07 10:00')) is False)
    check('国庆 10 点算空闲', u._in_peak(ts('2026-10-01 10:00')) is False)
    u.holidays.add('2026-11-05')   # 只影响这一天，别污染后面的高峰用例
    check('配置里的假期也算空闲', u._in_peak(ts('2026-11-05 10:00')) is False)

    # 一条高峰调用：输入 1000（命中 400）、输出 100
    rows = [{'ts': int(ts('2026-11-06 10:00')), 'kind': 'chat', 'model': 'deepseek-flash',
             'prompt': 1000, 'completion': 100, 'cached': 400}]
    # 一条搜索请求
    rows.append({'ts': int(ts('2026-11-06 11:00')), 'kind': 'search', 'model': '',
                 'prompt': 0, 'completion': 0, 'cached': 0, 'requests': 2})
    with open(path, 'w', encoding='utf-8') as h:
        for r in rows:
            h.write(json.dumps(r) + chr(10))

    text = u.report(3, now=ts('2026-11-06 23:59'))
    # 600 未命中 × 2 元 / 1e6 + 400 命中 × 0.04 / 1e6 + 100 出 × 8 / 1e6 + 2 × 0.005
    expect = 600 / 1e6 * 2 + 400 / 1e6 * 0.04 + 100 / 1e6 * 8 + 2 * 0.005
    check('搜索结果行出现', '搜索 2 次：¥0.010' in text, text)
    check('搜索不再显示成 0 token 行', '入 0 / 出 0' not in text, text)
    check('总费用包含搜索', '¥%.3f' % expect in text, (text, expect))
    print(('  ' + text.replace(chr(10), chr(10) + '  ')) if False else '', end='')

    print(chr(10) + '结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
