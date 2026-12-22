# -*- coding: utf-8 -*-
"""persona 回复后处理自检：两段裁剪、回声开头、身份问答。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.persona.editor import trim, identity

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    text, why = trim('第一句～\n\n不过话说回来，这句只是附和。')
    check('删掉纯附和第二段', text == '第一句～' and why == ['删第二段'], (text, why))

    text, why = trim('第一句～\n\n先跑测试，再改配置')
    check('有具体步骤就合并两段', '先跑测试' in text and '\n\n' not in text and '并两段' in why, (text, why))

    text, why = trim('对，光按频次筛出来的多半是枯燥句～', '光按频次筛出来的多半是枯燥句')
    check('高重合回声开头去掉', text == '光按频次筛出来的多半是枯燥句～', (text, why))

    text, why = trim('对，那就这样吧', '完全不相干的一句')
    check('低重合不动开头', text.startswith('对') or text == '对，那就这样吧', (text, why))

    ans, why = identity('你主人是谁？', '群友B就是群友B', owner_name='测试管理员')
    check('问主人给出 测试管理员', ans == '我主人是 测试管理员 呀～' and why, ans)

    ans, why = identity('群友B是你主人吗', '嗯', owner_name='测试管理员')
    check('否认错误主人', ans.startswith('不是呀') and '测试管理员' in ans, ans)

    ans, why = identity('你是谁', '我是测试角色乙', owner_name='测试管理员', self_name='测试角色甲')
    check('自报测试角色甲', ans == '我是测试角色甲呀～', ans)

    ans, why = identity('我是谁', '你是谁呀', owner_name='测试管理员', asker='群友B')
    check('回答提问者名字', ans == '你是群友B呀～', ans)

    ans, why = identity('今天吃什么', '随便', owner_name='测试管理员')
    check('普通问题不干预', ans == '随便' and not why, (ans, why))

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
