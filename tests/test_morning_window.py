# -*- coding: utf-8 -*-
"""早报自检：只在早上窗口发，且每天只发一次（重启不重复）。"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.morning import MorningPlugin  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def at(text):
    return time.strptime(text, '%Y-%m-%d %H:%M')


def main():
    tmp = tempfile.mkdtemp()
    m = MorningPlugin.__new__(MorningPlugin)
    m.at = '09:00'
    m.end = '12:00'
    m.done_day = ''
    m.state_file = os.path.join(tmp, 'morning-state.json')

    check('09:30 该发', m.should_send(at('2026-11-09 09:30')) is True)
    check('08:30 不发', m.should_send(at('2026-11-09 08:30')) is False)
    check('13:00 不发（过了窗口不补）', m.should_send(at('2026-11-09 13:00')) is False)
    check('21:46 重启不发', m.should_send(at('2026-11-08 21:46')) is False)

    m.done_day = '2026-11-09'
    check('当天发过就不再发', m.should_send(at('2026-11-09 10:00')) is False)

    m.save_state('2026-11-09')
    check('状态落盘', os.path.exists(m.state_file))
    m2 = MorningPlugin.__new__(MorningPlugin)
    m2.state_file = m.state_file
    check('重启后读回状态', m2.load_state() == '2026-11-09', m2.load_state())

    print(chr(10) + '结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
