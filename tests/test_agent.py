# -*- coding: utf-8 -*-
"""Agent 循环自检：工具调用 → 结果回填 → 最终回复。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core.agent import Agent
from core.tools import Tool, ToolRegistry

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    registry = ToolRegistry()
    registry.register(Tool('echo', '回显', {'type': 'object', 'properties': {'text': {'type': 'string'}}},
                           lambda text='': {'ok': True, 'result': 'echo:' + text}))
    registry.register(Tool('danger', '危险操作', {'type': 'object', 'properties': {}},
                           lambda: {'ok': True, 'result': 'done'}, danger='high'))

    calls = []

    def fake_llm(messages, specs, **kwargs):
        calls.append([s['function']['name'] for s in specs])
        if len(calls) == 1:
            return {'content': '', 'tool_calls': [{'id': 'c1', 'function': {
                'name': 'echo', 'arguments': '{"text":"你好"}'}}]}
        return {'content': '处理完了'}

    agent = Agent(fake_llm, registry, max_steps=3)
    text, trace = agent.run([{'role': 'user', 'content': '测试'}], allowed={'echo'}, scope='group')
    check('拿到最终回复', text == '处理完了', text)
    check('执行了一次工具', len(trace) == 1 and trace[0]['tool'] == 'echo', trace)
    check('工具结果正确', trace[0]['result'].get('result') == 'echo:你好', trace[0])
    check('高危险工具未暴露', 'danger' not in calls[0], calls[0])
    check('低危险工具暴露', 'echo' in calls[0], calls[0])

    # 死循环保护
    def loop_llm(messages, specs, **kwargs):
        return {'content': '', 'tool_calls': [{'id': 'c', 'function': {
            'name': 'echo', 'arguments': '{"text":"x"}'}}]}

    agent2 = Agent(loop_llm, registry, max_steps=2)
    text2, trace2 = agent2.run([{'role': 'user', 'content': '循环'}], allowed={'echo'}, scope='group')
    check('达到步数上限会停', len(trace2) == 2, len(trace2))

    # 工具不存在
    bad = registry.call('nope', {})
    check('未知工具返回错误', bad.get('ok') is False, bad)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
