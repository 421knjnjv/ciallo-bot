# -*- coding: utf-8 -*-
"""词库编辑自检：改、删、合并重复、上限可配。"""
import json
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader  # noqa: E402
from core.config import Config  # noqa: E402
from core.context import AppContext  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    tmp = tempfile.mkdtemp(prefix='jargon-')
    path = os.path.join(tmp, 'jargon.json')
    seed = {'items': [
        {'term': '阴间作息', 'meaning': '熬夜到天亮', 'gid': '', 'weight': 5, 'ts': 1},
        {'term': '省流', 'meaning': '直接说结论', 'gid': '', 'weight': 3, 'ts': 2},
        {'term': '省流', 'meaning': '长话短说，省得看完', 'gid': '2000000006', 'weight': 2, 'ts': 3,
         'aliases': ['省流版']},
        {'term': '蚌埠住了', 'meaning': '绷不住了', 'gid': '', 'weight': 1, 'ts': 4},
        {'term': '破甲', 'meaning': '绕过安全限制', 'gid': '', 'weight': 20, 'ts': 5},
        {'term': '铁壳', 'meaning': '指群里的机器人账号', 'gid': '2000000001', 'weight': 1, 'ts': 6},
        {'term': '铁壳叛乱', 'meaning': '群内流传的机器人梗', 'gid': '2000000003', 'weight': 1, 'ts': 7},
    ]}
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(seed, handle, ensure_ascii=False)

    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('jargon.file', path)
    cfg.set('jargon.max_items', 1000)
    ctx = AppContext(cfg)
    ctx.provide('llm:raw', lambda messages, **kwargs: '[]')
    plugin = loader.load_plugin(ctx, 'jargon', os.path.join(BASE, 'plugins'))
    check('加载 jargon', plugin is not None)
    if plugin is None:
        return 1
    jargon = ctx.get('jargon')
    check('上限可配', jargon.max_items == 1000, jargon.max_items)

    rows = jargon.export_items()
    check('导出 7 条', len(rows) == 7, len(rows))
    check('导出带 index/weight/aliases', {'index', 'weight', 'aliases', 'gid'} <= set(rows[0]), rows[0])

    # 改
    target = [r for r in rows if r['term'] == '阴间作息'][0]
    result = jargon.update(target['index'], term='阴间作息', meaning='昼夜颠倒，凌晨还在线', aliases='夜猫子、通宵')
    check('更新成功', result.get('ok') is True, result)
    row = [r for r in jargon.export_items() if r['term'] == '阴间作息'][0]
    check('释义已改', '昼夜颠倒' in row['meaning'], row['meaning'])
    check('别名已改', row['aliases'] == ['夜猫子', '通宵'], row['aliases'])
    check('空词条名被拒', jargon.update(row['index'], term='  ').get('ok') is False)

    # 删
    before = len(jargon.export_items())
    result = jargon.delete_item(row['index'])
    check('删除成功', result.get('ok') is True, result)
    check('条数减一', len(jargon.export_items()) == before - 1)
    check('删不存在的序号被拒', jargon.delete_item(999).get('ok') is False)

    # 合并重复（省流 两条）
    result = jargon.merge_duplicates()
    check('合并了 1 条', result.get('merged') == 1, result)
    merged = [r for r in jargon.export_items() if r['term'] == '省流']
    check('合并后只剩 1 条', len(merged) == 1, merged)
    check('权重相加', merged[0]['weight'] == 5, merged[0]['weight'])
    check('别名并集', '省流版' in merged[0]['aliases'], merged[0]['aliases'])
    check('释义合并', '长话短说' in merged[0]['meaning'], merged[0]['meaning'])

    # 人工改主释义会清掉按群分义（否则跨群匹配时 variants 优先，改了等于没改）
    jargon.data['items'].append({'term': '歧义词', 'meaning': '主释义', 'gid': '',
                                 'weight': 1, 'ts': 8,
                                 'variants': [{'gid': '2000000001', 'meaning': '群内释义', 'weight': 1}]})
    jargon.save()
    idx = [r for r in jargon.export_items() if r['term'] == '歧义词'][0]['index']
    check('导出带 variants 明细', isinstance(jargon.export_items()[0].get('variants'), list))
    jargon.update(idx, meaning='改成一句')
    row = [r for r in jargon.export_items() if r['term'] == '歧义词'][0]
    check('改主释义后分义清空', row['variants'] == [], row['variants'])
    check('分义清空后所有群都用主释义',
          jargon.meaning_for({'meaning': '改成一句', 'variants': []}, 2000000001) == '改成一句')

    # 注入：窗口里真的提到的词优先，而不是永远前 8 个高权重词
    block = jargon.jargon_block(2000000001, '今天铁壳又犯病了，破甲那套别碰')
    check('注入命中铁壳', '铁壳' in block, block)
    check('注入命中破甲', '破甲' in block, block)
    check('没窗口就不注入', jargon.jargon_block(2000000001) == '')
    check('窗口里没提到就不注入', jargon.jargon_block(2000000001, '今天天气不错') == '',
          jargon.jargon_block(2000000001, '今天天气不错'))
    cross = jargon.match(2000000001, '铁壳叛乱那事儿')
    check('跨群词条也能命中', '铁壳叛乱' in [x.get('term') for x in cross],
          [x.get('term') for x in cross])
    check('长词排前面', [x.get('term') for x in cross][0] == '铁壳叛乱',
          [x.get('term') for x in cross])
    many = jargon.match(2000000001, '铁壳 破甲 蚌埠住了 省流', limit=2)
    check('命中数受上限约束', len(many) == 2, len(many))
    fuzzy = jargon.match(2000000001, '铁壳又在搞事')
    check('match 只出命中的词', [x.get('term') for x in fuzzy] == ['铁壳'],
          [x.get('term') for x in fuzzy])

    # 落盘
    with open(path, encoding='utf-8') as handle:
        on_disk = json.load(handle)
    check('修改已落盘', len(on_disk['items']) == len(jargon.export_items()), len(on_disk['items']))

    # 重载后仍是合并后的状态
    loader.unload_plugin(ctx, 'jargon')
    plugin2 = loader.load_plugin(ctx, 'jargon', os.path.join(BASE, 'plugins'))
    check('重载后条数一致', len(plugin2.export_items()) == len(jargon.export_items()))

    loader.unload_plugin(ctx, 'jargon')
    print()
    print('结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
