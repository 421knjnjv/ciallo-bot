# -*- coding: utf-8 -*-
"""dsh 会话索引自检：命名、搜索、进度、JSON 解析。"""
import json
import logging
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.dsh import DSHPlugin

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def make_plugin():
    plugin = DSHPlugin.__new__(DSHPlugin)
    plugin.logger = logging.getLogger('test.dsh')
    plugin.state_path = os.path.join(tempfile.mkdtemp(prefix='dsh-test-'), 'sessions.json')
    plugin.state = {'version': 1, 'sessions': {}, 'recent': [], 'current': '', 'last_search': {}}
    plugin._state_lock = __import__('threading').RLock()
    plugin._lock = __import__('threading').Lock()
    plugin.session_days = 7
    plugin.session_limit = 20
    return plugin


def main():
    plugin = make_plugin()
    plugin._touch('session-a', '把示例项目打包发到测试环境', '已经发到测试环境，等待校验')
    plugin._touch('session-b', '修改控制台批量判决的按钮', '按钮已加，等待测试')
    plugin.state['sessions']['session-a']['updated'] = time.time() - 3600
    plugin.state['sessions']['session-b']['updated'] = time.time() - 7200

    recent = plugin._recent()
    check('最近会话按时间排序', recent[0][0] == 'session-a', recent)

    rows = plugin._search('打包发布')
    check('模糊搜索命中打包', len(rows) == 1 and rows[0][0] == 'session-a', rows)

    rows = plugin._search('控制台')
    check('搜索命中控制台', len(rows) == 1 and rows[0][0] == 'session-b', rows)

    text = plugin._format_rows(recent, '最近会话')
    check('列表含会话标题', '打包' in text and '控制台' in text, text)
    check('列表含进度', '进度' in text and '等待校验' in text, text)

    plugin._remember_search('打包', [('session-a', plugin.state['sessions']['session-a'])])
    check('记住上次搜索结果', plugin.state['last_search']['ids'] == ['session-a'])

    final, sid, err = DSHPlugin._parse_json(
        '\n'.join([
            '{"type":"session","sessionId":"session-abc"}',
            '{"type":"text","text":"中间"}',
            '{"type":"final","text":"完成"}',
        ]))
    check('解析 session', sid == 'session-abc', sid)
    check('解析 final', final == '完成', final)
    check('没有错误', err == '', err)

    final, sid, err = DSHPlugin._parse_json('{"type":"error","message":"boom"}')
    check('解析 error', err == 'boom', err)

    title = plugin._title('请帮我 看下 磁盘还剩多少空间')
    check('标题去掉客套', title.startswith('磁盘'), title)
    check('关键词有磁盘', '磁盘' in plugin._keywords('看下磁盘还剩多少空间'))

    plugin.enabled = True
    listing = plugin.cmd_dsh({}, '列表')
    check('列表命令', '最近会话' in listing and '打包' in listing, listing)
    found = plugin.cmd_dsh({}, '搜 打包')
    check('搜索命令', '打包' in found and '要继续' in found, found)
    status = plugin.cmd_dsh({}, '状态')
    check('状态命令', '当前默认会话' in status, status)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
