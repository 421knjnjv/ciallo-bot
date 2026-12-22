# -*- coding: utf-8 -*-
"""情绪插件自检：判定、封顶、漂移、切换、混合、注入分档、亲密门禁、落盘。"""
import os
import random
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext
from plugins.mood import core

FAILS = []
SENT = []
PROMPTS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def wait_for(pred, timeout=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


# ---------------------------------------------------------------- 纯逻辑
def test_core():
    print('\n══ 状态与判定 ══')
    state = core.new_state()
    check('新装是平静', state['current'] == 'calm', state['current'])
    check('新装按基线起步', state['values']['calm'] == 45, state['values']['calm'])

    changes, word = core.judge('谢谢你，太好了，真棒')
    check('夸人会加分', changes.get('happy', 0) > 0, changes)
    check('正常消息不是痛苦信号', word == '', word)

    changes, word = core.judge('我不想活了')
    check('痛苦信号能认出来', word == '不想活', word)
    changes2, word2 = core.judge('想死我了，你终于回来了')
    check('习语不算痛苦信号', word2 == '', word2)

    # 痛苦信号的误报 / 漏报回归（2026-11-08 实际踩到的）
    #   · 「后来就自杀了的那个」说的是号，报警之后 bot 反过来追问主人状态 —— 误报
    #   · 例外词原来整条一票否决，真信号会被连坐放过 —— 漏报
    print('\n══ 痛苦信号：误报与漏报 ══')
    distress_cases = [
        ('是真想死', '想死', '明确信号照报'),
        ('就是我当时一直说在调等等再放群里。后来就自杀了的那个', '', '机器/号自杀了 → 不报'),
        ('我那个号自杀了', '', '带"号"的机器义 → 不报'),
        ('从楼上跳下去看看（游戏）', '', '游戏语境 → 不报'),
        ('我不想死', '', '否定 → 不报'),
        ('我没想过自杀', '', '否定 → 不报'),
        ('撑不住了，先睡了', '', '没有第一人称的歧义词 → 不报'),
        ('想死我了，你终于回来了', '', '习语 → 不报'),
        ('我想死你了，但我真的不想活了', '不想活', '例外词不再一票否决（原来会漏报）'),
        ('我撑不住了', '撑不住了', '有第一人称的歧义词 → 报'),
        ('我不行了，想自杀', '自杀', '就近有第一人称 → 报'),
        ('遗书我已经写好了', '遗书', '明确信号不论语序 → 报'),
    ]
    for text, want, why in distress_cases:
        got, snippet = core.find_distress(text)
        check(why, got == want, '%r → %r（期望 %r）' % (text, got, want))
        if want:
            check('  命中带原文片段：' + why, bool(snippet), snippet)

    # apply_message 要把片段落到状态里，日志才追得回来
    state = core.new_state()
    info = core.apply_message(state, '就是我当时一直说在调等等再放群里。后来就自杀了的那个')
    check('误报不落 distressAt', not info.get('distress') and not state.get('distressAt'), info)
    state = core.new_state()
    info = core.apply_message(state, '我真的不想活了')
    check('真信号落 distressAt', bool(state.get('distressAt')) and info.get('distress') == '不想活', info)
    check('真信号带原文片段', info.get('snippet') and '不想活' in info['snippet'], info)
    check('片段进状态文件', state.get('distressSnippet') == info.get('snippet'), state.get('distressSnippet'))

    # 单条封顶：一段长文命中很多词，正向总和也不超过 4
    long_text = ('谢谢你 太好了 真棒 厉害 哈哈 搞定了 可以了 优秀 给力 舒服 ' * 6
                 + '不行 错了 烦 无语 崩溃 垃圾 浪费 白做 ' * 4)
    changes, _ = core.judge(long_text)
    capped = core.cap_deltas(changes)
    positive = sum(v for v in capped.values() if v > 0)
    negative = sum(-v for v in capped.values() if v < 0)
    check('正向总和封顶 4', positive <= 4.0001, round(positive, 3))
    check('负向总和封顶 4', negative <= 4.0001, round(negative, 3))
    check('长文确实会超出（说明封顶真的在起作用）',
          sum(v for v in changes.values() if v > 0) > 4, sum(changes.values()))

    # 一句话翻不动心情
    state = core.new_state()
    before = dict(state['values'])
    core.apply_message(state, '烦死了，又报错，不行啊，怎么回事啊')
    moved = max(abs(state['values'][mid] - before[mid]) for mid in core.MOOD_IDS)
    check('单条消息最多推动 4 分', moved <= 4.0001, round(moved, 3))
    check('单条消息不会直接切换', state['current'] == 'calm', state['current'])

    print('\n══ 漂移 / 切换 / 混合 ══')
    values = {mid: 0.0 for mid in core.MOOD_IDS}
    values['calm'] = 100.0
    decayed = core.decay_values(values, ratio=0.25, noise=0.0)
    check('向基线回落 25%', abs(decayed['calm'] - 86.25) < 0.001, decayed['calm'])

    state = core.new_state(now=1000)
    state['current'] = 'calm'
    state['values']['calm'] = 40
    state['values']['annoyed'] = 44          # 差 4 < margin 5
    state['lastSwitchAt'] = 1000 * 1000
    result = core.transition(state, 'test', now=2000)
    check('差值不够不切换', not result['switched'], result)
    state['values']['annoyed'] = 46
    result = core.transition(state, 'test', now=2000)
    check('过了余量且过了保持期才切换', result['switched'], result)
    check('切换记进历史', state['history'] and state['history'][-1]['to'] == 'annoyed',
          state['history'][-1:])

    state = core.new_state()
    state['values']['calm'] = 40
    state['values']['curious'] = 36
    state['values']['focused'] = 20
    label = core.blend_label(state)
    check('混合态能说出来', '掺着' in label, label)
    state['values']['focused'] = 39
    state['values']['happy'] = 38
    _, mixed = core.blend(state)
    check('混合最多 3 种（含主导）', len(mixed) <= core.LIMITS['blend_max'] - 1, mixed)

    print('\n══ 注入渲染 ══')
    state = core.new_state()
    block = core.render(state, kind='private', is_owner=True)
    check('私聊有当前心情', '【当前心情】' in block, block[:40])
    check('注入带分寸段', '【分寸】' in block, block[-60:])
    check('注入不超过 900 字', len(block) <= 900, len(block))
    check('注入不摊分值', not any(ch.isdigit() for ch in block), block)

    state = core.new_state()
    state['values']['love'] = 90
    private_block = core.render(state, kind='private', is_owner=True)
    group_owner = core.render(state, kind='group', is_owner=True)
    group_other = core.render(state, kind='group', is_owner=False)
    check('私聊可以说亲密', '恋慕' in private_block or '撒娇' in private_block, private_block[:60])
    check('群聊对主人也可以', '恋慕' in group_owner or '撒娇' in group_owner, group_owner[:60])
    check('群聊对别人不点名亲密', '恋慕' not in group_other and '吃醋' not in group_other,
          group_other[:80])
    check('群聊对别人明说别撒娇', '不撒娇' in group_other, group_other[:100])

    state = core.new_state()
    state['values']['calm'] = 96
    state['distressAt'] = core.now_ms()
    block = core.render(state)
    check('痛苦信号时只看停止表演', '【先停一下】' in block and '倾向' not in block, block[:80])
    state['distressAt'] = core.now_ms() - 31 * 60 * 1000
    block = core.render(state)
    check('超过 30 分钟自动恢复', '【当前心情】' in block, block[:40])

    print('\n══ 落盘 ══')
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'mood.json')
    state = core.new_state()
    state['values']['happy'] = 77
    core.save(path, state)
    loaded = core.load(path)
    check('存了能读回来', abs(loaded['values']['happy'] - 77) < 0.001, loaded['values']['happy'])
    check('文件是合法 JSON', os.path.getsize(path) > 0)
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write('{ 坏掉的')
    fallback = core.load(path)
    check('坏文件退回初始状态', fallback['current'] == 'calm', fallback['current'])
    check('坏文件被留档成 .bad', os.path.exists(path + '.bad'))


# ---------------------------------------------------------------- 框架里
def test_plugin():
    print('\n══ 接进 persona ══')
    tmp = tempfile.mkdtemp()
    open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8').write('你是测试角色甲，测试用。')
    config = Config(os.path.join(tmp, 'config.json'), {})
    config.set('app.data_dir', tmp)
    config.set('persona.file', 'persona.md')
    config.set('persona.owner', 10000002)
    config.set('persona.groups', [2000000005])
    config.set('persona.names', ['测试角色甲'])
    config.set('memory.live_max', 60)
    config.set('quality.enforce', False)
    config.set('mood.file', 'mood.json')
    config.set('persona.reply_delay', 0.05)
    config.set('persona.mention_delay', 0.05)
    config.set('persona.max_delay', 0.05)

    ctx = AppContext(config)

    def fake_llm(messages, temperature=None, max_tokens=None):
        PROMPTS.append(messages)
        return '嗯，在的。'

    ctx.provide('llm', fake_llm)
    ctx.provide('sender', lambda payload, text: SENT.append((payload.get('kind'), text)))

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                             only={'memory', 'quality', 'persona', 'mood'})
    check('四个插件都起来了',
          {p.name for p in loaded} == {'memory', 'quality', 'persona', 'mood'},
          [p.name for p in loaded])
    mood = ctx.get('mood')
    check('mood 服务注册了', mood is not None)

    group = {'kind': 'group', 'group_id': 2000000005, 'user_id': 10086,
             'nickname': '路人', 'self_id': 1000000001}
    ctx.bus.emit('message', dict(group, text='在吗', at_me=True))
    wait_for(lambda: bool(PROMPTS))
    joined = str(PROMPTS[-1]) if PROMPTS else ''
    check('群消息注入了心情', '【当前心情】' in joined, joined[-200:])
    check('注入里带分寸', '【分寸】' in joined)

    # 群里对非主人：亲密心情不能点名
    mood.state['values']['love'] = 95
    mood.state['values']['calm'] = 40
    mood.state['current'] = 'love'
    n = len(PROMPTS)
    ctx.bus.emit('message', dict(group, text='在吗', at_me=True))
    wait_for(lambda: len(PROMPTS) > n)
    joined = str(PROMPTS[-1]) if len(PROMPTS) > n else ''
    check('群里对路人收起亲密', '恋慕' not in joined, joined[-200:])
    check('群里对路人明说别撒娇', '不撒娇' in joined, joined[-200:])

    # 群里对主人：可以
    n = len(PROMPTS)
    ctx.bus.emit('message', {'kind': 'group', 'group_id': 2000000005,
                             'user_id': 10000002, 'nickname': '主人',
                             'self_id': 1000000001, 'text': '测试角色甲在吗', 'at_me': True})
    wait_for(lambda: len(PROMPTS) > n)
    joined = str(PROMPTS[-1]) if len(PROMPTS) > n else ''
    check('群里对主人可以说亲密', '恋慕' in joined, joined[-200:])

    # 私聊：可以
    n = len(PROMPTS)
    ctx.bus.emit('message', {'kind': 'private', 'user_id': 10000002, 'text': '在吗'})
    wait_for(lambda: len(PROMPTS) > n)
    joined = str(PROMPTS[-1]) if len(PROMPTS) > n else ''
    check('私聊可以说亲密', '恋慕' in joined, joined[-200:])

    # 命令
    out = ctx.run_command('/心情', {'kind': 'private', 'user_id': 10000002})
    check('/心情 有输出', bool(out) and '分值' in out, out)

    # 落盘：消息进来后 dirty，flush 后可读
    mood.flush()
    check('心情已落盘', os.path.exists(os.path.join(tmp, 'mood.json')))

    loader.unload_all(ctx)


def main():
    test_core()
    test_plugin()
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
