# -*- coding: utf-8 -*-
"""persona 合批自检：没点名时不跨人合并，点名时保留上下文。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.persona import PersonaPlugin

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    plugin = PersonaPlugin.__new__(PersonaPlugin)
    plugin.logger = __import__('logging').getLogger('test')
    plugin.names = ['测试角色甲']
    items = [
        {'user_id': 1, 'text': 'A 说话', 'nickname': 'A'},
        {'user_id': 2, 'text': 'B 说话', 'nickname': 'B'},
        {'user_id': 2, 'text': 'B 又说', 'nickname': 'B'},
    ]
    merged = plugin._merge(items)
    check('没点名只留最后说话人', len(merged['batch']) == 2 and merged['text'] == 'B 说话\nB 又说', merged)

    items[0]['at_me'] = True
    merged = plugin._merge(items)
    check('点名保留整批', len(merged['batch']) == 3 and merged['at_me'], merged)

    items = [{'user_id': 2, 'text': '测试角色甲在吗'}]
    merged = plugin._merge(items)
    check('文本叫名字也算点名', merged['at_me'] is False and len(merged['batch']) == 1)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
