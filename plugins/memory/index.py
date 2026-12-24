# -*- coding: utf-8 -*-
"""中文检索索引：统一分词 normalize_v1 + FTS5 预分词索引（自动降级 gram 倒排表与 LIKE）。

设计要点：
1. 索引端与查询端共享同一版本化分词函数 normalize_v1；
2. 优先使用 SQLite FTS5 存储预分词双字空格文本（压缩倒排块、低写放大、零外部扩展依赖）；
   若环境未编译 FTS5，自动退化为持久化中文双字倒排表 gram (WITHOUT ROWID)；
3. 所有查询均强制绑定 (session_kind, session_key) 及 origin RECALL 权限位，
   在候选截断前完成授权和状态过滤；
4. 支持双代际索引重建与安全 LIKE 降级。
"""
import re
import sqlite3
import time
import unicodedata

from .eligibility import PERM_RECALL

TOKENIZER_VERSION = 1
MAX_QUERY_CHARS = 240
MAX_QUERY_TOKENS = 12
MAX_EXPAND_TOKENS = 6
MAX_DOC_TOKENS = 512

_HAN_RE = re.compile(r'[\u4e00-\u9fff]+')
_WORD_RE = re.compile(r'[a-z0-9_]+')
_SEG_RE = re.compile(r'[\u4e00-\u9fff]+|[a-z0-9_]+')


def normalize_v1(text, max_tokens=MAX_DOC_TOKENS):
    """统一版本化分词：NFKC -> casefold -> 连续汉字重叠双字 + ASCII 词 -> 保序去重。

    返回 (tokens, truncated)。不会跨标点拼接不存在的双字组合。
    """
    raw = unicodedata.normalize('NFKC', str(text or '')).casefold()
    tokens = []
    seen = set()
    truncated = False

    def _add(tok):
        nonlocal truncated
        if not tok or tok in seen:
            return
        if len(tokens) >= max_tokens:
            truncated = True
            return
        seen.add(tok)
        tokens.append(tok)

    for seg in _SEG_RE.findall(raw):
        if _HAN_RE.fullmatch(seg):
            n = len(seg)
            if n == 1:
                _add(seg)
            else:
                for i in range(n - 1):
                    _add(seg[i:i + 2])
                    if truncated:
                        return tokens, True
        else:
            if len(seg) >= 2 or seg.isdigit():
                _add(seg)
                if truncated:
                    return tokens, True
    return tokens, truncated


def escape_like(term):
    """转义 SQL LIKE 通配符 %、_ 及转义符自身。"""
    return str(term or '').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def fts5_available(conn):
    """检测当前 SQLite 连接是否支持 FTS5。"""
    try:
        opts = [row[0] for row in conn.execute('PRAGMA compile_options').fetchall()]
        if any('FTS5' in str(o).upper() for o in opts):
            return True
    except sqlite3.Error:
        pass
    try:
        conn.execute('CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x)')
        conn.execute('DROP TABLE temp._fts5_probe')
        return True
    except sqlite3.Error:
        return False


class ChineseIndex:
    """持久化中文检索索引管理器，绑定于 SqliteStore。"""

    def __init__(self, store):
        self.store = store
        self.has_fts5 = False

    def init_schema(self, conn):
        """在写者连接上初始化倒排索引结构（FTS5 + gram 兼容表 + index_state）。"""
        conn.execute(
            'CREATE TABLE IF NOT EXISTS index_state ('
            ' name TEXT PRIMARY KEY,'
            ' active_gen INTEGER NOT NULL DEFAULT 1,'
            ' building_gen INTEGER,'
            ' tokenizer_version INTEGER NOT NULL DEFAULT 1,'
            ' cursor INTEGER NOT NULL DEFAULT 0,'
            " state TEXT NOT NULL DEFAULT 'ready',"
            ' verified_at REAL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS gram ('
            ' gen INTEGER NOT NULL,'
            ' k TEXT NOT NULL,'
            ' s TEXT NOT NULL,'
            ' t TEXT NOT NULL,'
            ' e INTEGER NOT NULL,'
            ' PRIMARY KEY(gen, k, s, t, e),'
            ' FOREIGN KEY(k, s, e) REFERENCES origin(k, s, e) ON DELETE CASCADE'
            ') WITHOUT ROWID'
        )
        conn.execute('CREATE INDEX IF NOT EXISTS ix_gram_entry ON gram(k, s, e, gen)')
        self.has_fts5 = fts5_available(conn)
        if self.has_fts5:
            conn.execute(
                'CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5('
                ' tokens, k UNINDEXED, s UNINDEXED, gen UNINDEXED,'
                " tokenize='unicode61')"
            )
        conn.execute(
            "INSERT OR IGNORE INTO index_state (name, active_gen, tokenizer_version, state, verified_at)"
            " VALUES ('memory_zh', 1, ?, 'ready', ?)",
            (TOKENIZER_VERSION, time.time()),
        )

    def active_gen(self, conn=None):
        c = conn or self.store.conn
        try:
            row = c.execute(
                "SELECT active_gen FROM index_state WHERE name = 'memory_zh'"
            ).fetchone()
            return int(row['active_gen']) if row else 1
        except sqlite3.Error:
            return 1

    def index_entry(self, conn, kind, key, entry_id, text, gen=None):
        """同步写入/更新单条记录的中文检索投影（调用方已持事务）。"""
        gen = self.active_gen(conn) if gen is None else int(gen)
        tokens, _ = normalize_v1(text, max_tokens=MAX_DOC_TOKENS)
        self.remove_entry(conn, kind, key, entry_id, gen=gen)
        if not tokens:
            return 0
        if self.has_fts5:
            conn.execute(
                'INSERT INTO entries_fts (rowid, tokens, k, s, gen) VALUES (?, ?, ?, ?, ?)',
                (int(entry_id), ' '.join(tokens), kind, str(key), gen),
            )
        else:
            conn.executemany(
                'INSERT OR IGNORE INTO gram (gen, k, s, t, e) VALUES (?, ?, ?, ?, ?)',
                [(gen, kind, str(key), tok, int(entry_id)) for tok in tokens],
            )
        return len(tokens)

    def remove_entry(self, conn, kind, key, entry_id, gen=None):
        """移除单条记录的索引投影。"""
        if self.has_fts5:
            try:
                conn.execute('DELETE FROM entries_fts WHERE rowid = ?', (int(entry_id),))
            except sqlite3.Error:
                pass
        if gen is None:
            conn.execute(
                'DELETE FROM gram WHERE k = ? AND s = ? AND e = ?',
                (kind, str(key), int(entry_id)),
            )
        else:
            conn.execute(
                'DELETE FROM gram WHERE gen = ? AND k = ? AND s = ? AND e = ?',
                (int(gen), kind, str(key), int(entry_id)),
            )

    def rebuild(self, batch_size=200):
        """重建有效且具备 RECALL 权限条目的中文索引（双代际安全切换）。"""
        self.store._require_writable()
        indexed = 0
        with self.store.atomic():
            conn = self.store.conn
            cur_gen = self.active_gen(conn)
            new_gen = cur_gen + 1
            conn.execute(
                "UPDATE index_state SET building_gen = ?, state = 'building' WHERE name = 'memory_zh'",
                (new_gen,),
            )
            if self.has_fts5:
                conn.execute('DELETE FROM entries_fts')
            rows = conn.execute(
                'SELECT e.id, e.session_kind, e.session_key, e.text '
                'FROM entries e '
                'JOIN origin o ON o.k = e.session_kind AND o.s = e.session_key AND o.e = e.id '
                "WHERE e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                'AND (o.mask & ?) <> 0 '
                'ORDER BY e.id ASC',
                (PERM_RECALL,),
            ).fetchall()
            for row in rows:
                self.index_entry(
                    conn, row['session_kind'], row['session_key'],
                    row['id'], row['text'], gen=new_gen,
                )
                indexed += 1
            conn.execute(
                "UPDATE index_state SET active_gen = ?, building_gen = NULL, "
                "state = 'ready', verified_at = ? WHERE name = 'memory_zh'",
                (new_gen, time.time()),
            )
            if not self.has_fts5:
                conn.execute('DELETE FROM gram WHERE gen <> ?', (new_gen,))
        return {'indexed': indexed, 'gen': new_gen, 'engine': 'fts5' if self.has_fts5 else 'gram'}

    def search(self, kind, key, query, layers=('L2', 'DL1', 'DL2', 'DL3'),
               limit=80, extra_tokens=()):
        """授权中文倒排检索：返回按匹配度排序的 [(entry_id, score)]。

        若查询无有效双字词或索引异常，返回空列表由上层切至授权 LIKE 降级。
        """
        q = str(query or '').strip()[:MAX_QUERY_CHARS]
        tokens, _ = normalize_v1(q, max_tokens=MAX_QUERY_TOKENS)
        if extra_tokens:
            seen = set(tokens)
            added = 0
            for tok in extra_tokens:
                if tok and tok not in seen and added < MAX_EXPAND_TOKENS:
                    seen.add(tok)
                    tokens.append(tok)
                    added += 1
        if not tokens:
            return []

        layer_list = tuple(layers or ('L2', 'DL1', 'DL2', 'DL3'))
        placeholders = ','.join('?' for _ in layer_list)

        with self.store.lock:
            conn = self.store.conn
            gen = self.active_gen(conn)
            if self.has_fts5:
                # FTS5 OR 匹配，按 BM25 排序；所有会话/权限/状态过滤在 LIMIT 前完成
                fts_q = ' OR '.join('"%s"' % t.replace('"', '') for t in tokens if t.replace('"', ''))
                if not fts_q:
                    return []
                sql = (
                    'SELECT e.id AS id, bm25(entries_fts) AS rank_score '
                    'FROM entries_fts '
                    'JOIN entries e ON e.id = entries_fts.rowid '
                    'JOIN origin o ON o.k = e.session_kind AND o.s = e.session_key AND o.e = e.id '
                    'WHERE entries_fts MATCH ? '
                    'AND e.session_kind = ? AND e.session_key = ? '
                    'AND (o.mask & ?) <> 0 '
                    "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                    'AND e.layer IN (' + placeholders + ') '
                    'ORDER BY rank_score ASC, e.created_at DESC, e.id DESC '
                    'LIMIT ?'
                )
                args = [fts_q, kind, str(key), PERM_RECALL] + list(layer_list) + [int(limit)]
                try:
                    rows = conn.execute(sql, args).fetchall()
                    # bm25 返回负值（越小越相关），转为正分
                    return [(int(r['id']), max(0.01, -float(r['rank_score']))) for r in rows]
                except sqlite3.Error:
                    return []
            else:
                t_placeholders = ','.join('?' for _ in tokens)
                sql = (
                    'SELECT g.e AS id, COUNT(*) AS matched '
                    'FROM gram g '
                    'JOIN origin o ON o.k = g.k AND o.s = g.s AND o.e = g.e '
                    'JOIN entries e ON e.id = g.e AND e.session_kind = g.k AND e.session_key = g.s '
                    'WHERE g.gen = ? AND g.k = ? AND g.s = ? '
                    'AND g.t IN (' + t_placeholders + ') '
                    'AND (o.mask & ?) <> 0 '
                    "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
                    'AND e.layer IN (' + placeholders + ') '
                    'GROUP BY g.e '
                    'ORDER BY matched DESC, e.created_at DESC, g.e DESC '
                    'LIMIT ?'
                )
                args = [gen, kind, str(key)] + list(tokens) + [PERM_RECALL] + list(layer_list) + [int(limit)]
                try:
                    rows = conn.execute(sql, args).fetchall()
                    return [(int(r['id']), float(r['matched']) / float(len(tokens))) for r in rows]
                except sqlite3.Error:
                    return []

    def search_like_scoped(self, kind, key, query, layers=('L2', 'DL1', 'DL2', 'DL3'),
                           limit=40):
        """授权 LIKE 降级通道（转义通配符 + 强制会话与 RECALL 权限校验）。"""
        q = str(query or '').strip()[:MAX_QUERY_CHARS]
        if not q:
            return []
        tokens, _ = normalize_v1(q, max_tokens=6)
        terms = tokens[:4] if tokens else [q[:12]]
        like_clauses = ["e.text LIKE ? ESCAPE '\\'" for _ in terms]
        like_args = ['%' + escape_like(t) + '%' for t in terms]
        layer_list = tuple(layers or ('L2', 'DL1', 'DL2', 'DL3'))
        placeholders = ','.join('?' for _ in layer_list)
        sql = (
            'SELECT e.id AS id FROM entries e '
            'JOIN origin o ON o.k = e.session_kind AND o.s = e.session_key AND o.e = e.id '
            'WHERE e.session_kind = ? AND e.session_key = ? '
            'AND (o.mask & ?) <> 0 '
            "AND e.state IN ('live', 'faded') AND e.superseded_by IS NULL "
            'AND e.layer IN (' + placeholders + ') '
            'AND (' + ' OR '.join(like_clauses) + ') '
            'ORDER BY e.created_at DESC, e.id DESC LIMIT ?'
        )
        args = [kind, str(key), PERM_RECALL] + list(layer_list) + like_args + [int(limit)]
        with self.store.lock:
            rows = self.store.conn.execute(sql, args).fetchall()
        return [(int(r['id']), 1.0) for r in rows]
