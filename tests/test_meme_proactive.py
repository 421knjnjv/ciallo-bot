# -*- coding: utf-8 -*-
"""表情库与主动冒泡自检。"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []
SENT = []
CALLS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


class FakeOneBot:
    def call(self, action, payload=None):
        CALLS.append((action, payload))
        return {'status': 'ok'}


def main():
    tmp = tempfile.mkdtemp()
    # 造两张表情
    os.makedirs(os.path.join(tmp, 'meme', '开心'))
    os.makedirs(os.path.join(tmp, 'meme', '无语'))
    open(os.path.join(tmp, 'meme', '开心', 'a.jpg'), 'wb').write(b'\xff\xd8\xff\xd9')
    open(os.path.join(tmp, 'meme', '无语', 'b.jpg'), 'wb').write(b'\xff\xd8\xff\xd9')

    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('meme.dir', os.path.join(tmp, 'meme'))
    cfg.set('proactive.enabled', True)
    cfg.set('proactive.groups', [100])
    cfg.set('proactive.idle_minutes', 0.01)   # 0.6 秒就算冷场
    cfg.set('proactive.cooldown_minutes', 0)
    cfg.set('proactive.max_per_day', 2)
    cfg.set('proactive.hours', [0, 24])
    cfg.set('persona.owner', 1000000002)
    cfg.set('persona.groups', [100])
    cfg.set('meme.group_sticker_chance', 1.0)
    cfg.set('meme.group_after_reply_chance', 1.0)
    cfg.set('meme.group_emotion_chance', 1.0)
    cfg.set('meme.group_cooldown', 0)
    cfg.set('meme.group_after_reply_cooldown', 0)

    ctx = AppContext(cfg)
    ctx.provide('onebot', FakeOneBot())
    ctx.provide('llm', lambda m, **k: '今天天气不错，适合发呆')
    ctx.provide('sender', lambda p, t: SENT.append(t))
    ctx.provide('diary', None) if False else None

    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'meme', 'proactive', 'persona', 'quality', 'memory'})
    names = {p.name for p in loaded}
    check('加载 meme + proactive', {'meme', 'proactive'} <= names, names)

    meme = ctx.get('meme')
    tags, total = meme.stats()
    check('表情扫描到 2 张', total == 2, total)
    picked = meme.pick('今天很开心')
    check('按标签挑图', picked and '开心' in picked, picked)
    check('情绪标签：好笑', meme.emotion_tag('笑死我了') == '开心', meme.emotion_tag('笑死我了'))
    check('情绪标签：可爱', meme.emotion_tag('好可爱') == '可爱', meme.emotion_tag('好可爱'))
    check('情绪标签：无语', meme.emotion_tag('这什么鬼') == '无语', meme.emotion_tag('这什么鬼'))
    ok = meme.send({'kind': 'group', 'group_id': 100}, picked)
    check('发表情调用', ok and CALLS and CALLS[-1][0] == 'send_group_msg', CALLS[-1:] if CALLS else [])

    before = len(CALLS)
    ok = meme.maybe_send_group({'kind': 'group', 'group_id': 100}, '今天很开心', '嗯嗯')
    check('群聊文字后补表情', ok and len(CALLS) == before + 1, CALLS[-1:] if CALLS else [])

    def sticker_for(gid, **extra):
        item = {'kind': 'group', 'group_id': gid, 'text': '', 'user_id': 1,
                'images': ['base64://' + 'aGVsbG8='], 'image_meta': [{'kind': 'sticker'}]}
        item.update(extra)
        return item

    # ① 群聊开关之外的群：一张都不发
    stray = sticker_for(101)
    before = len(CALLS)
    ctx.bus.emit('message', stray)
    check('不在群聊开关里的群不发图', len(CALLS) == before, CALLS[before:])
    check('未放行也标记 handled（免得转成文字回复）', stray.get('handled') is True, stray)

    # ② 正常群照旧发一张
    sticker = sticker_for(100)
    before = len(CALLS)
    ctx.bus.emit('message', sticker)
    check('群表情包回复', len(CALLS) == before + 1 and CALLS[-1][0] == 'send_group_msg',
          CALLS[-1:] if CALLS else [])
    check('纯表情包标记 handled', sticker.get('handled') is True, sticker)

    # ③ groupctl 群模式：off 不发、mention 没点名不发、点名才发
    class FakeCtl:
        modes = {}

        def mode(self, gid):
            return self.modes.get(str(gid), 'normal')

    ctl = FakeCtl()
    ctx.provide('groupctl', ctl)

    ctl.modes['100'] = 'off'
    before = len(CALLS)
    ctx.bus.emit('message', sticker_for(100))
    check('观察模式（off）群不发图', len(CALLS) == before, CALLS[before:])

    ctl.modes['100'] = 'mention'
    before = len(CALLS)
    ctx.bus.emit('message', sticker_for(100))
    check('mention 群没点我不发图', len(CALLS) == before, CALLS[before:])

    before = len(CALLS)
    ctx.bus.emit('message', sticker_for(100, at_me=True))
    check('mention 群被点名可以发', len(CALLS) == before + 1, CALLS[before:])

    # ④ 文字回复后的补图同样受闸门约束
    ctl.modes['100'] = 'off'
    before = len(CALLS)
    ok = ctx.get('meme').maybe_send_group({'kind': 'group', 'group_id': 100}, '今天很开心', '嗯嗯')
    check('off 群文字回复后不补图', ok is False and len(CALLS) == before, CALLS[before:])
    ctl.modes['100'] = 'normal'

    # 主动冒泡：模拟冷场
    ctx.bus.emit('message', {'kind': 'group', 'group_id': 100, 'text': 'hi', 'user_id': 1})
    ctx.plugins['proactive'].last_seen[100] = time.time() - 10
    before = len(SENT)
    ctx.plugins['proactive'].tick()
    check('有排队消息不冒泡', len(SENT) == before)
    persona = ctx.get('persona')
    with persona._plock:
        for timer in persona._timers.values():
            timer.cancel()
        persona._timers.clear()
        persona.pending.clear()
    persona.last_reply.clear()
    ctx.plugins['proactive'].tick()
    check('冷场后主动说话', len(SENT) > before, len(SENT) - before)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
