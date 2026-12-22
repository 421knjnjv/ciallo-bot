# -*- coding: utf-8 -*-
"""人格与回复自检：接话判断、上下文拼装、发送、记忆写入。"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext
from core.persona_card import load as load_persona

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


def main():
    tmp = tempfile.mkdtemp()
    open(os.path.join(tmp, 'persona.md'), 'w', encoding='utf-8').write('你是测试角色甲，测试用。')

    config = Config(os.path.join(tmp, 'config.json'), {})
    config.set('app.data_dir', tmp)
    config.set('persona.file', 'persona.md')
    config.set('persona.owner', 1000000002)
    config.set('persona.groups', [2000000005])
    config.set('persona.names', ['测试角色甲'])
    config.set('memory.live_max', 60)
    config.set('quality.enforce', False)
    config.set('persona.reply_delay', 0.05)
    config.set('persona.mention_delay', 0.05)
    config.set('persona.max_delay', 0.05)

    ctx = AppContext(config)
    ctx.provide('persona_card', load_persona(config))

    def fake_llm(messages, temperature=None, max_tokens=None):
        PROMPTS.append(messages)
        return '收到啦，主人～'

    ctx.provide('llm', fake_llm)
    ctx.provide('sender', lambda payload, text: SENT.append((payload.get('kind'), text)))

    class FakeVision:
        def describe_many(self, urls, question='', metas=None):
            return [{'kind': 'photo', 'brief': '一只白猫趴着，配字“干嘛”',
                     'text': '', 'sensitive': False}]

    ctx.provide('vision', FakeVision())

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                             only={'memory', 'quality', 'persona'})
    check('加载 memory/quality/persona',
          {p.name for p in loaded} == {'memory', 'quality', 'persona'}, [p.name for p in loaded])

    base_group = {'kind': 'group', 'group_id': 2000000005, 'user_id': 10086,
                  'nickname': '路人', 'self_id': 1000000001}

    # 1) 群里没人叫他 -> 不回
    ctx.bus.emit('message', dict(base_group, text='今天天气不错', at_me=False))
    time.sleep(0.2)
    check('未被点名不回', len(SENT) == 0, SENT)

    # 2) @ 他 -> 回
    ctx.bus.emit('message', dict(base_group, text='在吗', at_me=True))
    check('被 @ 会回', wait_for(lambda: len(SENT) == 1), SENT)
    # 模型即使叫了主人，群里也会被改成对方的昵称（只有主人本人能叫主人）
    check('回复内容（称呼被纠正成昵称）', SENT and SENT[0][1] == '收到啦，路人～', SENT)

    memory = ctx.get('memory')
    check('记忆写入三条（两条用户+一条回复）',
          wait_for(lambda: len(memory.history('group', 2000000005)) == 3),
          len(memory.history('group', 2000000005)))

    # 3) 叫名字 -> 回
    ctx.bus.emit('message', dict(base_group, text='测试角色甲你在干嘛', at_me=False))
    check('叫名字会回', wait_for(lambda: len(SENT) == 2), SENT)

    # 4) 未开启的群 -> 不回
    ctx.bus.emit('message', dict(base_group, group_id=999999, text='在吗', at_me=True))
    time.sleep(0.2)
    check('非白名单群不回', len(SENT) == 2, SENT)

    # 5) 私聊主人 -> 回
    ctx.bus.emit('message', {'kind': 'private', 'user_id': 1000000002, 'text': '在吗', 'nickname': '主人'})
    check('私聊主人会回', wait_for(lambda: len(SENT) == 3), SENT)

    # 6) 私聊陌生人 -> 不回
    ctx.bus.emit('message', {'kind': 'private', 'user_id': 123, 'text': '在吗'})
    time.sleep(0.2)
    check('私聊陌生人忽略', len(SENT) == 3, SENT)

    # 6.5) 纯图片 + 点名 -> 会用识图结果回复
    before = len(SENT)
    ctx.bus.emit('message', dict(base_group, text='', at_me=True, images=['http://x/1.jpg']))
    check('图片消息会回', wait_for(lambda: len(SENT) == before + 1), len(SENT) - before)
    if PROMPTS:
        joined = str(PROMPTS[-1])
        check('图片描述进了上下文', '白猫' in joined, joined[-120:])

    # 7) 上下文里有性格设定和历史
    wait_for(lambda: bool(PROMPTS))
    check('prompt 含人格', PROMPTS and '测试角色甲' in PROMPTS[-1][0]['content'], PROMPTS[-1][:1])

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
