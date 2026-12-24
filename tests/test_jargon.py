# -*- coding: utf-8 -*-
"""黑话词库自检：解析、按群隔离、增删。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.jargon import JargonPlugin, parse_items  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    items = parse_items('这是结果：[{"term":"蚌埠住了","meaning":"绷不住了"},'
                        '{"term":"http://x.com","meaning":"坏"}]')
    check('解析出 1 条，脏数据被丢', items == [{'term': '蚌埠住了', 'meaning': '绷不住了'}], items)
    check('没有数组返回空', parse_items('我不知道') == [])

    tmp = tempfile.mkdtemp()
    p = JargonPlugin.__new__(JargonPlugin)
    p.file = os.path.join(tmp, 'jargon.json')
    p.limit = 8
    p.data = {'items': [
        {'term': '蚌埠住了', 'meaning': '绷不住了', 'gid': '20000001', 'weight': 3},
        {'term': '绝绝子', 'meaning': '很棒', 'gid': '20000002', 'weight': 1},
    ]}
    p.jargon = p.data

    check('无上下文不注入', not p.jargon_block('20000001'))
    block = p.jargon_block('20000001', '蚌埠住了')
    check('只注入命中的黑话', '蚌埠住了' in block and '绝绝子' not in block, block)
    check('标题正确', '【群里的黑话】' in block, block)
    p.data['items'].append({'term': '手动词', 'meaning': '手动意思', 'gid': '', 'weight': 2})
    check('手动记的（无群号）全局生效', '手动词' in p.jargon_block('20000009', '手动词'))
    check('无匹配返回空', not p.jargon_block('20000009', '你好'))
    check('跨群私有词隔离', '绷不住了' not in p.jargon_block('20000009', '蚌埠住了'))


    print(chr(10) + '结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
