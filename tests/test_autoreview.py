# -*- coding: utf-8 -*-
"""autoreview 自检：大问题分流、judge 解析、时段与消息格式。"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.autoreview import AutoReviewPlugin
from plugins.autoreview import judge as judge_mod

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    plugin = AutoReviewPlugin.__new__(AutoReviewPlugin)
    plugin.confidence = 0.65
    check('对象错算大问题', plugin._is_big({'decision': 'wrong_target', 'confidence': 0.9, 'note': 'x'}))
    check('低置信算大问题', plugin._is_big({'decision': 'speak', 'confidence': 0.4, 'note': 'x'}))
    check('身份/越界算大问题', plugin._is_big({'decision': 'speak', 'confidence': 0.9, 'note': '身份纠正'}))
    check('普通改写不算大问题', not plugin._is_big({'decision': 'speak', 'confidence': 0.9, 'note': '删第二段'}))

    class FakeLLM:
        def __call__(self, payload, timeout=None, kind='chat'):
            content = '{"decision":"speak","correction":"改短","note":"删第二段","confidence":0.9}'
            return {'choices': [{'message': {'content': content}}]}

    item = {'trigger': 'gates', 'sender': '测试管理员',
            'context': [{'role': 'user', 'name': '测试管理员', 'text': '在吗'}],
            'reply': '在的在的～\n\n不过话说回来'}
    result = judge_mod.judge(FakeLLM(), item)
    check('judge 解析 speak', result['decision'] == 'speak' and result['correction'] == '改短', result)

    class BadLLM:
        def __call__(self, payload, timeout=None, kind='chat'):
            return {'choices': [{'message': {'content': 'not json'}}]}

    try:
        judge_mod.judge(BadLLM(), item)
        failed = False
    except Exception:
        failed = True
    check('非 JSON 交给上层捕获', failed)

    lines = ['群友B: 晚上打游戏吗', '测试管理员: 晚点']
    class SumLLM:
        def __call__(self, payload, timeout=None, kind='chat'):
            return {'choices': [{'message': {'content': '约了晚点打游戏。'}}]}
    summary = judge_mod.summarize(SumLLM(), lines, '00:00–02:00')
    check('总结返回文本', summary == '约了晚点打游戏。', summary)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
