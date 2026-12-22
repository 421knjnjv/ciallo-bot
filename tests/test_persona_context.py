# -*- coding: utf-8 -*-
"""上下文拼装自检：同一句不重复出现，历史与当前消息相邻。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.persona import PersonaPlugin, strip_batch_tail  # noqa: E402

FAILS = []


def check(name, got, want):
    ok = got == want
    print(('  PASS ' if ok else '  FAIL ') + name + ('' if ok else ' -> %r（期望 %r）' % (got, want)))
    if not ok:
        FAILS.append(name)


class Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def error(self, *a, **k): pass


class Mem:
    def __init__(self, rows):
        self.rows = rows
        self.asked = None

    def history(self, kind, key, limit=None):
        self.asked = limit
        return list(self.rows)[-limit:] if limit else list(self.rows)

    def summary(self, kind, key):
        return ''


class Ctx:
    def __init__(self, mem):
        self.mem = mem

    def get(self, name, default=None):
        return self.mem if name == 'memory' else default


def make_plugin(rows):
    plugin = object.__new__(PersonaPlugin)
    plugin.prompt = '【人设】'
    plugin.ctx = Ctx(Mem(rows))
    plugin.history_limit = 10
    plugin.fewshot = 0
    plugin.owner = 0
    plugin.logger = Log()
    plugin.image_ask_at = {}
    plugin.names = ['测试角色甲']
    return plugin


def main():
    rows = [
        {'role': 'user', 'content': 'A', 'name': '甲', 'uid': 1},
        {'role': 'assistant', 'content': 'B'},
        {'role': 'user', 'content': 'C', 'name': '乙', 'uid': 2},
        {'role': 'user', 'content': 'D', 'name': '乙', 'uid': 2},
    ]
    batch = [{'text': 'C', 'user_id': 2, 'nickname': '乙'},
             {'text': 'D', 'user_id': 2, 'nickname': '乙'}]

    rest, removed = strip_batch_tail(rows, batch)
    check('整批摘掉', [x['content'] for x in rest], ['A', 'B'])
    check('摘掉条数', removed, 2)
    check('历史本来就干净时不动', strip_batch_tail(rows[:2], batch), (rows[:2], 0))
    check('尾部不是这批就不动', strip_batch_tail(rows[:3], [{'text': 'D'}])[1], 0)

    plugin = make_plugin(rows)
    payload = {'kind': 'group', 'group_id': 1, 'user_id': 2, 'nickname': '乙',
               'text': 'D', 'batch': batch}
    msgs = plugin.build_messages(payload)
    roles = [m['role'] for m in msgs]
    check('第一条是 system', roles[0], 'system')
    check('最后两条是当前消息', roles[-2:], ['user', 'user'])
    check('开头之外没有 system 块', 'system' in roles[1:], False)
    contents = [m['content'] for m in msgs]
    check('C 只出现一次', sum(1 for c in contents if c.endswith('：C') or c == 'C'), 1)
    check('D 只出现一次', sum(1 for c in contents if c.endswith('：D') or c == 'D'), 1)
    check('历史顺序没乱', [c for c in contents if c in ('甲：A', 'B')], ['甲：A', 'B'])
    check('取历史时多要了 len(batch)', plugin.ctx.mem.asked, 12)

    # 新预算：32000/8000 下，旧上限 16000/4000 内会被截断的消息不再被截断。
    from plugins.persona.context_budget import fit_messages
    big_plugin = make_plugin([])
    big_plugin.context_chars = 32000
    big_plugin.message_chars = 8000
    long_text = '长' * 6000
    big_msgs = big_plugin.build_messages(
        {'kind': 'group', 'group_id': 1, 'user_id': 2, 'nickname': '乙',
         'text': long_text, 'batch': [{'text': long_text, 'user_id': 2, 'nickname': '乙'}]})
    last = big_msgs[-1]['content']
    check('8000 内单条长消息完整保留', long_text in last, True)

    # 32000 预算下，总长超过旧 16000 但在新预算内的历史消息不被截断。
    system = {'role': 'system', 'content': '核心'}
    history = [{'role': 'user', 'content': '历史%02d：' % i + '字' * 2000} for i in range(6)]
    current = [{'role': 'user', 'content': '甲：现在'}]
    all_msgs = [system] + history + current
    fitted_new = fit_messages(all_msgs, 1, 32000, 8000)
    kept_new = [m['content'] for m in fitted_new if m['role'] == 'user']
    check('32000 预算保留全部历史', kept_new[:-1] == [m['content'] for m in history], True)
    fitted_old = fit_messages(all_msgs, 1, 16000, 4000)
    kept_old = [m['content'] for m in fitted_old if m['role'] == 'user']
    check('旧 16000 预算仍会裁剪历史', kept_old[:-1] != [m['content'] for m in history], True)

    # 小预算裁剪语义不回归：核心人设保留、超出预算的内容被截断。
    small_msgs = [{'role': 'system', 'content': '核心'},
                  {'role': 'user', 'content': '甲：' + '长' * 1000}]
    fitted_small = fit_messages(small_msgs, 1, 300, 200)
    check('小预算仍裁剪', fitted_small[0]['content'] == '核心' and len(fitted_small[-1]['content']) <= 200, True)

    # 默认预算：未配置时默认 32000/8000。
    import inspect
    src = inspect.getsource(PersonaPlugin.setup)
    check('默认 context_chars=32000', "conf.get('context_chars', 32000)" in src, True)
    check('默认 message_chars=8000', "conf.get('message_chars', 8000)" in src, True)

    print('')
    if FAILS:
        print('失败 %d 项：%s' % (len(FAILS), '，'.join(FAILS)))
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
