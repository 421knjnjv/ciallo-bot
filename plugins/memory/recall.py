# -*- coding: utf-8 -*-
"""统一授权检索与上下文规划引擎：意图路由 + 多路 RRF 融合 + 摘要两跳回溯 + 曝光元数据。"""
import hashlib
import re
import time

from .eligibility import PERM_RECALL, ReadScope, normalize_scope, normalize_uid
from . import tiers

# 意图识别正则（首版纯确定性规则，零额外模型开销）
_HIST_RE = re.compile(r'上次|之前|以前|那天|哪天|记得|说过|聊过|提到|当初|最早|什么时候|怎么说来着')
_MEME_RE = re.compile(r'什么梗|啥梗|什么意思|啥意思|什么来头|黑话|怎么接')
_CORR_RE = re.compile(r'不对|不是这样|别这么说|说错了|你搞错|记错了|改一下|以后记住|别忘了')

# 场景预算上限（日常默认紧凑 1100 字，追问/知识查询动态放宽）
INTENT_BUDGETS = {
    'casual': {'total': 1100, 'stable': 350, 'facts': 300, 'recall': 200, 'lexicon': 250},
    'person': {'total': 1600, 'stable': 400, 'facts': 500, 'recall': 450, 'lexicon': 250},
    'historical': {'total': 2200, 'stable': 450, 'facts': 650, 'recall': 850, 'lexicon': 250},
    'meme': {'total': 1400, 'stable': 350, 'facts': 250, 'recall': 250, 'lexicon': 550},
    'correction': {'total': 1600, 'stable': 700, 'facts': 500, 'recall': 400, 'lexicon': 0},
}

# RRF 通道权重
CHANNEL_WEIGHTS = {
    'index': 1.0,
    'person': 1.2,
    'lexicon_expand': 0.6,
    'like': 0.8,
}

INTENT_FLOOR = {
    'casual': 0.5,
    'person': 0.8,
    'historical': 0.85,
    'meme': 0.5,
    'correction': 0.85,
}


def classify_intent(query, target_uids=()):
    q = str(query or '').strip()
    if _CORR_RE.search(q):
        return 'correction'
    if _HIST_RE.search(q):
        return 'historical'
    if _MEME_RE.search(q):
        return 'meme'
    if target_uids:
        return 'person'
    return 'casual'


def _content_hash(text):
    return hashlib.sha1(str(text or '').encode('utf-8')).hexdigest()[:12]


class RecallEngine:
    def __init__(self, store, index, people_repo, lexicon_repo, rule_repo):
        self.store = store
        self.index = index
        self.people = people_repo
        self.lexicon = lexicon_repo
        self.rules = rule_repo

    def _resolve_target_uids(self, scope, query, explicit_uids=()):
        """解析本轮涉及的可信 UID：显式 @UID > 同群唯一确认称呼（歧义直接放弃）。"""
        uids = []
        seen = set()
        for u in (explicit_uids or ()):
            nu = normalize_uid(u)
            if nu and nu not in seen:
                seen.add(nu)
                uids.append(nu)
        if scope.kind == 'group' and query:
            aliases = self.people.list_aliases_in_group(scope.key, status='active')
            q_cf = str(query).casefold()
            # 按称呼长度降序匹配，命中后再通过 lookup_uids_by_alias 确认无歧义
            for row in sorted(aliases, key=lambda r: len(r['alias']), reverse=True):
                if len(row['alias']) >= 2 and row['alias'].casefold() in q_cf:
                    res = self.people.lookup_uids_by_alias(scope.key, row['alias'])
                    if res['status'] == 'unique':
                        u = res['uids'][0]
                        if u not in seen:
                            seen.add(u)
                            uids.append(u)
        return uids

    def _fetch_entries_map(self, kind, key, entry_ids):
        if not entry_ids:
            return {}
        placeholders = ','.join('?' for _ in entry_ids)
        with self.store.lock:
            rows = self.store.conn.execute(
                'SELECT e.*, o.mask AS permit_mask, o.src AS origin_src '
                'FROM entries e '
                'JOIN origin o ON o.k = e.session_kind AND o.s = e.session_key AND o.e = e.id '
                'WHERE e.session_kind = ? AND e.session_key = ? '
                'AND (o.mask & ?) <> 0 '
                "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                'AND e.id IN (' + placeholders + ')',
                [kind, str(key), PERM_RECALL] + [int(x) for x in entry_ids],
            ).fetchall()
        return {int(r['id']): dict(r) for r in rows}

    def traceback_sources(self, scope, summary_ids, max_per_summary=2, max_total=4, max_chars=400):
        """DL3 摘要 -> entry_source -> DL2 原文两跳回溯（严格同会话 + RECALL 权限复核）。"""
        if not summary_ids or not scope.valid():
            return []
        k, s = normalize_scope(scope.kind, scope.key)
        out = []
        seen = set()
        used_chars = 0
        with self.store.lock:
            c = self.store.conn
            for did in summary_ids:
                if len(out) >= max_total:
                    break
                rows = c.execute(
                    'SELECT e.id, e.text, e.speaker, e.created_at, e.layer '
                    'FROM entry_source es '
                    'JOIN origin o ON o.k = es.k AND o.s = es.s AND o.e = es.source '
                    'JOIN entries e ON e.id = es.source AND e.session_kind = es.k AND e.session_key = es.s '
                    'WHERE es.k = ? AND es.s = ? AND es.derived = ? '
                    'AND (o.mask & ?) <> 0 '
                    "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                    'ORDER BY e.created_at ASC LIMIT ?',
                    (k, s, int(did), PERM_RECALL, int(max_per_summary)),
                ).fetchall()
                for r in rows:
                    eid = int(r['id'])
                    if eid in seen:
                        continue
                    text = str(r['text'] or '').strip()
                    if used_chars + len(text) > max_chars and out:
                        continue
                    seen.add(eid)
                    used_chars += len(text)
                    out.append(dict(r))
                    if len(out) >= max_total:
                        break
        return out

    def recall(self, scope, query, *, limit=6, explicit_uids=(), layers=('L2', 'DL1', 'DL2', 'DL3'),
               now=None):
        """多路授权混合召回（RRF 融合 + 衰减保持率重排）。"""
        if not isinstance(scope, ReadScope) or not scope.valid():
            return {'intent': 'casual', 'hits': [], 'tracebacks': [], 'target_uids': []}
        k, s = normalize_scope(scope.kind, scope.key)
        q = str(query or '').strip()
        target_uids = self._resolve_target_uids(scope, q, explicit_uids=explicit_uids)
        intent = classify_intent(q, target_uids=target_uids)
        now_ts = time.time() if now is None else float(now)

        channels = {}
        # 通道 1：中文倒排索引（FTS5 / gram）
        if q:
            idx_hits = self.index.search(k, s, q, layers=layers, limit=80)
            if idx_hits:
                channels['index'] = [eid for eid, _ in idx_hits]

        # 通道 2：明确人物关系直连
        if target_uids:
            p_ids = []
            seen_p = set()
            for uid in target_uids:
                for eid in self.people.entries_for_uid(k, s, uid, limit=40):
                    if eid not in seen_p:
                        seen_p.add(eid)
                        p_ids.append(eid)
            if p_ids:
                channels['person'] = p_ids

        # 通道 3：群词库 Query 扩展
        if k == 'group' and q:
            extra = self.lexicon.expand_query_terms(s, q, max_terms=6)
            if extra:
                exp_hits = self.index.search(k, s, ' '.join(extra), layers=layers, limit=30)
                if exp_hits:
                    channels['lexicon_expand'] = [eid for eid, _ in exp_hits]

        # 通道 4：授权 LIKE 补召（当主索引无结果或处于历史追问场景时启用）
        if q and (not channels.get('index') or intent == 'historical'):
            like_hits = self.index.search_like_scoped(k, s, q, layers=layers, limit=40)
            if like_hits:
                channels['like'] = [eid for eid, _ in like_hits]

        # RRF 融合
        rrf_scores = {}
        for ch_name, id_list in channels.items():
            w = CHANNEL_WEIGHTS.get(ch_name, 1.0)
            for rank, eid in enumerate(id_list, 1):
                rrf_scores[eid] = rrf_scores.get(eid, 0.0) + (w / (60.0 + float(rank)))

        if not rrf_scores:
            return {'intent': intent, 'hits': [], 'tracebacks': [], 'target_uids': target_uids}

        entries_map = self._fetch_entries_map(k, s, list(rrf_scores.keys()))
        floor = INTENT_FLOOR.get(intent, 0.5)
        q_lower = q.lower()
        scored = []
        for eid, rrf in rrf_scores.items():
            row = entries_map.get(eid)
            if not row:
                continue
            if int(row.get('pinned') or 0):
                mult = 1.0
            else:
                ret = tiers.retention(row, now=now_ts)
                mult = floor + (1.0 - floor) * ret
            final_score = rrf * mult
            exact = 1 if (q_lower and q_lower in str(row.get('text') or '').lower()) else 0
            scored.append((final_score, exact, float(row.get('created_at') or 0.0), eid, row))

        scored.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        hits = []
        for score, _, _, eid, row in scored[:int(limit)]:
            item = dict(row)
            item['score'] = round(score, 5)
            hits.append(item)

        tracebacks = []
        if intent == 'historical':
            dl3_ids = [h['id'] for h in hits if h.get('layer') == 'DL3']
            if dl3_ids:
                tracebacks = self.traceback_sources(scope, dl3_ids)

        return {
            'intent': intent,
            'hits': hits,
            'tracebacks': tracebacks,
            'target_uids': target_uids,
        }

    def build_context_plan(self, scope, query, *, explicit_uids=(), now=None):
        """构造分区上下文（前缀稳态区 + 动态尾部区）及可供 LLM 边界记录的曝光元数据清单。"""
        if not isinstance(scope, ReadScope) or not scope.valid():
            return {'intent': 'casual', 'stable_text': '', 'dynamic_text': '', 'traces': []}
        k, s = normalize_scope(scope.kind, scope.key)
        res = self.recall(scope, query, limit=6, explicit_uids=explicit_uids, now=now)
        intent = res['intent']
        budget = INTENT_BUDGETS.get(intent, INTENT_BUDGETS['casual'])
        traces = []

        # 1. 前缀稳态区：已批准规则（独立预算，不被动态区反向裁剪）
        rule_scope = 'group:%s' % s if k == 'group' else 'global'
        active_rules = self.rules.active_rules(scope=rule_scope)
        stable_lines = []
        used_stable = 0
        pos = 0
        for r in active_rules:
            line = '- ' + r['body']
            if used_stable + len(line) + 1 > budget['stable']:
                break
            stable_lines.append(line)
            used_stable += len(line) + 1
            pos += 1
            traces.append({
                'item_type': 'rule', 'item_id': str(r['id']), 'version': int(r['revision']),
                'scope': [k, s], 'section': 'stable', 'position': pos,
                'content_hash': _content_hash(r['body']), 'partial': 0,
            })

        # 2. 动态尾部区：本轮召回记忆 + 回溯原文 + 命中词库
        dyn_sections = []
        used_recall = 0
        recall_lines = []
        for idx, hit in enumerate(res['hits'], 1):
            piece = '- [%s] %s' % (hit.get('layer') or 'L2', str(hit.get('text') or '').strip()[:120])
            if used_recall + len(piece) + 1 > budget['facts'] + budget['recall']:
                break
            recall_lines.append(piece)
            used_recall += len(piece) + 1
            traces.append({
                'item_type': 'entry', 'item_id': str(hit['id']), 'version': 1,
                'scope': [k, s], 'section': 'recall', 'position': idx,
                'content_hash': _content_hash(hit.get('text')), 'partial': 0,
            })
        for idx, tb in enumerate(res['tracebacks'], 1):
            piece = '  ↳ 原文：%s' % str(tb.get('text') or '').strip()[:100]
            if used_recall + len(piece) + 1 > budget['facts'] + budget['recall']:
                break
            recall_lines.append(piece)
            used_recall += len(piece) + 1
            traces.append({
                'item_type': 'entry', 'item_id': str(tb['id']), 'version': 1,
                'scope': [k, s], 'section': 'traceback', 'position': idx,
                'content_hash': _content_hash(tb.get('text')), 'partial': 0,
            })
        if recall_lines:
            dyn_sections.append('【相关记忆】\n' + '\n'.join(recall_lines))

        if k == 'group' and budget['lexicon'] > 0:
            lex_lines = []
            used_lex = 0
            j_hits = self.lexicon.lookup(query, gid=s, include_public=True, now=now)[:4]
            for idx, j in enumerate(j_hits, 1):
                line = '- %s：%s' % (j['term'], j['meaning'])
                if used_lex + len(line) + 1 > budget['lexicon']:
                    break
                lex_lines.append(line)
                used_lex += len(line) + 1
                traces.append({
                    'item_type': 'lexicon', 'item_id': str(j['id']), 'version': int(j['version']),
                    'scope': [k, s], 'section': 'lexicon', 'position': idx,
                    'content_hash': _content_hash(line), 'partial': 0,
                })
            if lex_lines:
                dyn_sections.append('【本群词库】\n' + '\n'.join(lex_lines))

        return {
            'intent': intent,
            'stable_text': '\n'.join(stable_lines),
            'dynamic_text': '\n\n'.join(dyn_sections),
            'traces': traces,
            'hits': res['hits'],
        }
