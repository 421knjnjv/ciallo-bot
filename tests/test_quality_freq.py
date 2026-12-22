# -*- coding: utf-8 -*-
"""按群接话频率自检：调高之后的群更爱说话，其他群不受影响。"""
import os
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.quality import Quality  # noqa: E402

HOT = 2000000001          # 调高的群
COLD = 2000000005          # 普通群
FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp()
    q = Quality(os.path.join(tmp, 'state.json'),
                profiles={str(HOT): {'threshold': 0.15, 'bonus': 0.25,
                                     'cooldown': 45, 'min_base': 0.05}})

    def payload(text, gid):
        return {'kind': 'group', 'group_id': gid, 'user_id': 1, 'nickname': '某人', 'text': text}

    ok, p, why = q.should_reply(payload('今天好累啊', HOT))
    check('调高的群：普通聊天也接', ok and p >= 0.15, (ok, p, why))

    ok2, p2, _ = q.should_reply(payload('今天好累啊', COLD))
    check('普通群：普通聊天不接', not ok2, (ok2, p2))

    ok3, _, _ = q.should_reply(payload('在吗', HOT))
    check('调高的群：招呼必接', ok3)

    ok4, p4, why4 = q.should_reply(payload('嗯嗯', HOT))
    check('调高的群：纯语气词还是不接', not ok4, (ok4, p4, why4))

    ok5, p5, why5 = q.should_reply(payload('今天好累啊', HOT), last_bot_ts=time.time())
    check('刚说完话会冷却', not ok5, (ok5, p5, why5))

    # 私聊不受影响
    ok6, _, _ = q.should_reply({'kind': 'private', 'user_id': 1, 'text': '在吗'})
    check('私聊不走闸门（由 persona 自己判断）', not ok6)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
