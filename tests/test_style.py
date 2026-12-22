# -*- coding: utf-8 -*-
"""风格审计自检：客服总结只记录，不误伤有立场的回复。"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.persona.style import audit, overlap

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    prev = '修过的腔调最容易被听出来，因为它还是腔调'
    check('客服总结被识别', audit('嗯，修过的腔调也是腔调。', prev)['summary'] is True,
          audit('嗯，修过的腔调也是腔调。', prev))
    check('有立场的一句不被误伤', audit('这也太真实了', prev)['summary'] is False,
          audit('这也太真实了', prev))
    check('笑死不算总结', audit('笑死，这什么操作', prev)['summary'] is False)
    check('一个字反应不算总结', audit('草', prev)['summary'] is False)
    check('技术判断不算总结', audit('这个我踩过，问题在缓存', prev)['summary'] is False)
    check('普通短回应不算总结', audit('嗯，好的。', '今天吃什么')['summary'] is False)
    check('重合度可计算', overlap('数据和索引是两回事', '数据和索引是两回事，别混') > 0.5,
          overlap('数据和索引是两回事', '数据和索引是两回事，别混'))
    check('改语序建议被识别',
          audit('改语序的规则，别一开始就写一大堆，拿样例试试', '改语序规则')['summary'] is True)
    check('背规则建议被识别',
          audit('背规则这条走不通，给它看几句真人怎么说，比写十行规则管用',
                '一句话三层意思还得猜语气')['summary'] is True)
    check('我认+总结被识别',
          audit('掷骰抽例句这个我认，跨档乱跳才出戏', '本地掷骰抽一个')['summary'] is True)
    check('看懂了式总结被识别',
          audit('看懂了，全在骂限额和高峰期卡', '怎么限额了 服务器繁忙 使用额度已达上限')['summary'] is True)
    check('懂不是立场但也不误伤', audit('懂，一句话三层意思还得猜语气，累死个人',
                                        '中国人聊天太复杂了')['summary'] is False)

    from plugins.persona.style import rewrite
    fixed, hits = rewrite('这个说法我认，学时机比学词有用')
    check('我认被换掉', '我认' not in fixed and hits, fixed)
    fixed, hits = rewrite('这条我不接，破限的东西不掺和')
    check('我不接被换掉', '我不接' not in fixed and hits, fixed)
    fixed, hits = rewrite('我不跟，图就那几张')
    check('我不跟被换掉', '我不跟' not in fixed and hits, fixed)
    fixed, hits = rewrite('我认真看了一下这个方案')
    check('我认真不误伤', '我认真' in fixed and not hits, fixed)

    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
