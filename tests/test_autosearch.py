# -*- coding: utf-8 -*-
"""自主搜索自检：该搜没搜时能强制补一刀，且不会乱搜。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.agent import Agent  # noqa: E402
from plugins.persona import PersonaPlugin  # noqa: E402

FAILS = []


def check(name, got, want):
    ok = got == want
    print(('  PASS ' if ok else '  FAIL ') + name + ('' if ok else ' -> %r（期望 %r）' % (got, want)))
    if not ok:
        FAILS.append(name)


def spec(name):
    return {'type': 'function', 'function': {
        'name': name, 'description': name,
        'parameters': {'type': 'object', 'properties': {}, 'required': []}}}


class FakeTools:
    def __init__(self):
        self.calls = []

    def specs(self, allowed=None, scope='all'):
        return [spec('web_search'), spec('memory_search')]

    def call(self, name, args, allowed=None, scope='all'):
        self.calls.append((name, args))
        return {'ok': True, 'result': '搜到的结果'}


class Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def error(self, *a, **k): pass


def test_agent_force_tool():
    script = [
        {'tool_calls': [{'id': '1', 'function': {'name': 'web_search',
                                                 'arguments': '{"query":"哈基米"}'}}]},
        {'content': '搜完了的答案'},
    ]
    seen = []

    def chat(history, specs, temperature=None, max_tokens=None, tool_choice=None):
        seen.append(([s['function']['name'] for s in specs], tool_choice))
        return script[len(seen) - 1]

    tools = FakeTools()
    agent = Agent(chat, tools, max_steps=3)
    text, trace = agent.run([{'role': 'user', 'content': '这是什么'}],
                            force_tool='web_search')
    check('第一步只给被强制的工具', seen[0][0], ['web_search'])
    check('第一步 tool_choice 指向它', (seen[0][1] or {}).get('function', {}).get('name'),
          'web_search')
    check('第二步放开全部工具', sorted(seen[1][0]), ['memory_search', 'web_search'])
    check('第二步回到 auto', seen[1][1], None)
    check('最终答案', text, '搜完了的答案')
    check('轨迹记了一次搜索', [t['tool'] for t in trace], ['web_search'])

    seen2 = []

    def chat2(history, specs, temperature=None, max_tokens=None, tool_choice=None):
        seen2.append(tool_choice)
        return {'content': '直接答'}

    agent2 = Agent(chat2, FakeTools(), max_steps=2)
    agent2.run([{'role': 'user', 'content': '闲聊'}])
    check('没传 force_tool 就不强制', seen2[0], None)


def make_plugin():
    plugin = object.__new__(PersonaPlugin)
    plugin.logger = Log()
    plugin.allowed_tools = lambda scope: {'web_search'}
    return plugin


def test_hedge_detection():
    plugin = make_plugin()
    check('开头就是不确定 -> 该搜', plugin._looks_hedged('这个我不确定，得看具体情况。'), True)
    check('不知道开头也算', plugin._looks_hedged('不知道，没听说过这东西。'), True)
    check('正常回答不算', plugin._looks_hedged('鸿蒙 4 还能装 apk，升到 5 就不行了。'), False)
    check('长回答里带不确定不算', plugin._looks_hedged('不确定' + '啊' * 300), False)
    check('问句触发', plugin._asks_fact({'kind': 'group', 'text': '@测试角色甲 你解释一下这是什么'}), True)
    check('问 QQ 号不搜', plugin._asks_fact({'kind': 'group', 'text': '他 QQ 号是多少'}), False)
    check('陈述句不触发', plugin._asks_fact({'kind': 'group', 'text': '今天好累'}), False)


def test_autosearch():
    plugin = make_plugin()
    calls = []

    def fake_generate(messages, kind, force_tool=None):
        calls.append(force_tool)
        return '搜过了：哈基米是个网络梗', [{'tool': 'web_search'}]

    plugin.generate = fake_generate
    payload = {'kind': 'group', 'text': '@测试角色甲 你解释一下这是什么'}
    text, trace = plugin._autosearch(payload, [], '这个我不确定，得看具体情况。', [])
    check('不确定 -> 强制搜后换答案', text, '搜过了：哈基米是个网络梗')
    check('确实传了 force_tool', calls, ['web_search'])

    calls.clear()
    text2, _ = plugin._autosearch(payload, [], '鸿蒙 5 只能用 hap', [])
    check('正常回答不重试', text2, '鸿蒙 5 只能用 hap')
    check('正常回答没触发重试', calls, [])

    calls.clear()
    text3, _ = plugin._autosearch({'kind': 'group', 'text': '他 QQ 号是多少'},
                                  [], '不知道，这个不方便讲。', [])
    check('问私人信息不搜', text3, '不知道，这个不方便讲。')
    check('问私人信息没触发重试', calls, [])


def main():
    test_agent_force_tool()
    test_hedge_detection()
    test_autosearch()
    print('')
    if FAILS:
        print('失败 %d 项：%s' % (len(FAILS), '，'.join(FAILS)))
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
