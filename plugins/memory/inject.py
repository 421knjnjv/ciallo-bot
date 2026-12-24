# -*- coding: utf-8 -*-
"""注入块：把三层记忆拼成一段稳定文本。

排序按"变化频率"：长期（很少变）→ 最近（偶尔变）→ 相关旧事（每轮变）。
DeepSeek 是按前缀命中的，稳定的放前面、易变的放后面，能多命中一段缓存。

预算默认 800 字（长期 360 / 最近 240 / 旧事 200）——短回复场景下、
一条回复几十字，给太多会把人格和当下话题挤掉。
"""
import time
import threading
import weakref
from collections import OrderedDict

from . import tiers

DEFAULTS = {
    'total': 800,
    'long': 360,
    'cons': 240,
    'recall': 200,
    'cache_sec': 30,
    'line': 80,
}

_CACHE = weakref.WeakKeyDictionary()
_LOCK = threading.RLock()
# 失效代际：写入清缓存时递增；并发计算期间发生过失效的结果不回填缓存，
# 避免「读旧快照 → 写入清缓存 → 旧快照回填」把失效内容重新缓存起来。
_GEN = 0


def _cfg(cfg=None):
    return dict(DEFAULTS, **(cfg or {}))


def _day(ts):
    try:
        return time.strftime('%m-%d', time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return '??-??'


def _clip(text, limit):
    text = str(text or '').replace('\n', ' ').strip()
    return text if len(text) <= limit else text[:limit - 1] + '…'


def _is_command_text(text):
    """命令不该占「最近记得的」的位置——那是给事实和对话留的。"""
    body = str(text or '').strip()
    if not body:
        return True
    if body.startswith('/'):
        return True
    return len(body) <= 12 and body.split()[0] in (
        '/dsh', '/agent', '/用量', '/表情', '/群聊', '/菜单', '/早报', '/日记',
        '/提醒', '/记忆', '/状态', '/成长', '/人设', '/撤销人设', '/令牌')


def _pack(lines, budget, line_limit):
    out, used = [], 0
    for line in lines:
        piece = _clip(line, line_limit)
        if used + len(piece) + 2 > budget:
            break
        out.append(piece)
        used += len(piece) + 2
    return out


def _row_source(row):
    """记忆条目的来源标签：人物发言用昵称，机器人旧回答明确标成旧回答。"""
    if str(row.get('speaker') or '') == 'assistant':
        return '我（旧回答）'
    people = row.get('people')
    if isinstance(people, str):
        try:
            import json as _json
            people = _json.loads(people or '[]')
        except (TypeError, ValueError):
            people = []
    if isinstance(people, (list, tuple)) and people:
        name = str(people[0] or '').strip()
        if name:
            return name
    return '群友'


def _fresh_rank(row, now, cfg):
    """最近记忆选择顺序：重要度 + 新鲜度，而不是先取 30 条再从头打包。"""
    try:
        age = max(0.0, float(now) - float(row.get('created_at') or now))
    except (TypeError, ValueError):
        age = 0.0
    fresh = 1.0 / (1.0 + age / 3600.0)
    try:
        importance = float(row.get('importance') or 0.5)
    except (TypeError, ValueError):
        importance = 0.5
    return 0.65 * fresh + 0.35 * importance


def stable_block(store, kind, key, cfg=None, now=None):
    """长期（DL3 按分取）+ 最近（L2 按重要度和新鲜度选取后恢复时间顺序）。"""
    cfg = _cfg(cfg)
    now = time.time() if now is None else now
    parts = []

    summaries = store.summaries(kind, key, limit=40)
    if summaries:
        ranked = sorted(summaries, key=lambda row: tiers.score(row, now, cfg), reverse=True)
        lines = ['- %s %s' % (_day(row.get('span_from') or row.get('created_at')), row.get('text'))
                 for row in ranked]
        picked = _pack(lines, cfg['long'], cfg['line'])
        if picked:
            head = '【群里聊过的事】' if kind == 'group' else '【我记得的事】'
            parts.append(head + '\n' + '\n'.join(picked))
            if kind == 'group':
                parts.append('（以上是群友聊的，是他们的项目和话题；可以评论，但别当成你自己的事）')

    try:
        l2_rows = store.rows(kind, key, 'L2', limit=30, order='DESC', recall_only=True)
    except TypeError:
        l2_rows = store.rows(kind, key, 'L2', limit=30, order='DESC')
    recent = [row for row in l2_rows
              if not _is_command_text(row.get('text')) and row.get('superseded_by') is None]
    if recent:
        # 先按重要度+新鲜度挑选，再恢复时间顺序；小预算时留下的是更近、更重要的事。
        ranked = sorted(recent, key=lambda row: _fresh_rank(row, now, cfg), reverse=True)
        picked_rows = []
        used = 0
        for row in ranked:
            line = '- %s %s：%s' % (_day(row.get('created_at')), _row_source(row),
                                    _clip(row.get('text'), cfg['line']))
            piece = _clip(line, cfg['line'] + 12)
            if used + len(piece) + 2 > cfg['cons']:
                break
            picked_rows.append((row.get('created_at') or 0, piece))
            used += len(piece) + 2
        picked_rows.sort(key=lambda pair: pair[0])
        picked = [piece for _ts, piece in picked_rows]
        if picked:
            head = '【最近群里聊的】' if kind == 'group' else '【最近记得的】'
            parts.append(head + '\n' + '\n'.join(picked))
    return '\n'.join(parts)


def recall_block(store, query, cfg=None, kind=None, key=None):
    cfg = _cfg(cfg)
    query = str(query or '').strip()
    if not query:
        return ''
    hits = store.search(query, limit=8, kind=kind, key=key, layers=('DL3', 'L2', 'DL2'), partial=True)
    hits = [h for h in hits if h.get('layer') in ('DL3', 'L2', 'DL2')]
    # 机器人自己的旧回答只作参考，不当作人物事实召回；被纠正的旧事实已由
    # store.search 的 superseded_by IS NULL 过滤。
    hits = [h for h in hits if str(h.get('speaker') or '') != 'assistant']
    if not hits:
        return ''
    lines = []
    for h in hits:
        source = str(h.get('source') or '').strip()
        body = _clip(h.get('text'), cfg['line'])
        lines.append('- %s %s%s' % (h.get('when'), (source + '：') if source else '', body))
    picked = _pack(lines, cfg['recall'], cfg['line'] + 12)
    return ('【和这句话有关的旧事】\n' + '\n'.join(picked)) if picked else ''


def build(store, kind, key, cfg=None, query=None, now=None):
    """拼完整注入块（带 30 秒缓存；query 变了立刻重算）。

    存储处于写事务中时不读/不写全局稳定块缓存：事务内读取自己的未提交修改，
    回滚后不会把未提交快照留在缓存里；锁外检查事务状态，避免锁顺序冲突。
    """
    cfg = _cfg(cfg)
    cache_key = (kind, str(key), tuple((k, repr(cfg[k])) for k in DEFAULTS),
                 getattr(store, 'recall_acl_epoch', lambda: '0')())
    stamp = time.monotonic()
    # 只读连接接收不到其他进程的提交失效通知，直接使用最新的数据库视图。
    cacheable = (not getattr(store, 'read_only', False)
                 and not getattr(store, 'in_write_transaction', lambda: False)())
    stable = None
    generation = None
    if cacheable:
        with _LOCK:
            cache = _CACHE.setdefault(store, OrderedDict())
            cached = cache.get(cache_key)
            generation = _GEN
            if cached and stamp - cached[0] < cfg['cache_sec'] and now is None:
                cache.move_to_end(cache_key)
                stable = cached[1]
    if stable is None:
        stable = stable_block(store, kind, key, cfg, now)
        if now is None and cacheable:
            with _LOCK:
                if generation == _GEN:
                    cache = _CACHE.setdefault(store, OrderedDict())
                    cache[cache_key] = (stamp, stable)
                    cache.move_to_end(cache_key)
                    while len(cache) > 256:
                        cache.popitem(last=False)
    total = max(0, int(cfg['total']))
    extra = recall_block(store, query, cfg, kind, key) if query else ''
    if extra:
        extra = extra[:total]
        room = max(0, total - len(extra) - 1)
        if len(stable) > room:
            stable = stable[:room].rsplit('\n', 1)[0] if '\n' in stable[:room] else ''
        return '\n'.join(part for part in (stable, extra) if part)
    return stable[:total]


def clear_cache(kind=None, key=None):
    global _GEN
    with _LOCK:
        _GEN += 1
        if kind is None:
            _CACHE.clear()
            return
        for cache in list(_CACHE.values()):
            for entry in list(cache):
                if entry[:2] == (kind, str(key)):
                    cache.pop(entry, None)
