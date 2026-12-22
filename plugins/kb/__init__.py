# -*- coding: utf-8 -*-
"""知识库：把日记、归档、文档切片存进 SQLite，给模型按需检索。"""
import hashlib
import json
import os
import sqlite3
import re
import threading
import time

from core.plugin import Plugin
from core.tools import Tool
from core.turn import conversation, model_tools

CHUNK = 400
OVERLAP = 80
SESSION_DIR_RE = re.compile(r'(?:^|[\\/])(group|private)-(\d+)(?:[\\/]|$)')


def _parse_meta(meta):
    if isinstance(meta, dict):
        return meta
    if not meta:
        return {}
    try:
        value = json.loads(meta)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def visibility_of(source, meta=''):
    """资料可见范围：public / session(kind,key) / admin / unclassified。

    未标注且路径无法识别归属会话的资料归为 unclassified，默认不开放群聊检索。
    """
    data = _parse_meta(meta)
    raw = data.get('visibility')
    if raw is None:
        raw = data.get('scope')
    if raw is not None and str(raw).strip() != '':
        scope = str(raw).strip().lower()
        if scope in ('public', 'open'):
            return ('public',)
        if scope in ('admin', 'management', 'trusted', 'admin_only'):
            return ('admin',)
        match = re.fullmatch(r'(group|private)[:\-]([^\s]+)', scope)
        if match and match.group(2).isdigit():
            return ('session', match.group(1), match.group(2))
        # 显式权限非法或冲突：拒绝普通会话访问，不回退路径识别。
        return ('admin',)
    match = SESSION_DIR_RE.search(str(source or ''))
    if match:
        return ('session', match.group(1), match.group(2))
    return ('unclassified',)


class KnowledgeBase:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.conn.execute('CREATE TABLE IF NOT EXISTS chunks ('
                          'id INTEGER PRIMARY KEY, hash TEXT UNIQUE, source TEXT, '
                          'meta TEXT, text TEXT, at REAL)')
        # 增量导入状态：按来源记录最近一次成功导入的正文+权限指纹与切片数，
        # 持久化在库里，重启后重复导入可直接跳过未变化文件，结果一致。
        self.conn.execute('CREATE TABLE IF NOT EXISTS ingest_state ('
                          'source TEXT PRIMARY KEY, digest TEXT, chunks INTEGER, '
                          'added INTEGER, updated_at REAL, status TEXT, error TEXT)')
        self.conn.commit()
        # 当前配置管理的文件型来源权限映射：source -> meta；None 表示未启用。
        self._auth_map = None

    def set_authorized(self, mapping):
        self._auth_map = dict(mapping) if mapping is not None else None

    @staticmethod
    def _chunks(text):
        pieces = []
        if not text:
            return pieces
        for start in range(0, len(text), CHUNK - OVERLAP):
            piece = text[start:start + CHUNK].strip()
            if len(piece) >= 20:
                pieces.append(piece)
        return pieces

    def _apply_pieces(self, source, pieces, meta, remove_missing=False):
        """写入/同步切片，返回本次真正新增的切片数。

        用当前 INSERT 语句的 rowcount（而不是连接累计 total_changes）判断新增，
        重复导入同一内容返回 0。
        """
        added = 0
        with self.lock:
            try:
                hashes = []
                for piece in pieces:
                    digest = hashlib.sha1((source + piece).encode('utf-8')).hexdigest()
                    hashes.append(digest)
                    cur = self.conn.execute(
                        'INSERT OR IGNORE INTO chunks (hash, source, meta, text, at) '
                        'VALUES (?, ?, ?, ?, ?)',
                        (digest, source, meta, piece, time.time()))
                    added += max(0, int(cur.rowcount or 0))
                    self.conn.execute(
                        'UPDATE chunks SET meta = ? WHERE hash = ? AND meta IS NOT ?',
                        (meta, digest, meta))
                if remove_missing:
                    if hashes:
                        marks = ','.join('?' for _ in hashes)
                        self.conn.execute(
                            'DELETE FROM chunks WHERE source = ? AND hash NOT IN (' + marks + ')',
                            [source] + hashes)
                    else:
                        self.conn.execute('DELETE FROM chunks WHERE source = ?', (source,))
                    self.conn.execute('UPDATE chunks SET meta = ? WHERE source = ?', (meta, source))
                self.conn.commit()
            except sqlite3.Error:
                self.conn.rollback()
                raise
        return added

    @staticmethod
    def content_digest(text, meta=''):
        raw = (str(meta or '') + '\x00' + str(text or '')).encode('utf-8')
        return hashlib.sha1(raw).hexdigest()

    def source_state(self, source):
        with self.lock:
            row = self.conn.execute(
                'SELECT source, digest, chunks, added, updated_at, status, error '
                'FROM ingest_state WHERE source = ?', (source,)).fetchone()
        if not row:
            return None
        return {'source': row[0], 'digest': row[1], 'chunks': row[2], 'added': row[3],
                'updated_at': row[4], 'status': row[5], 'error': row[6]}

    def _chunk_count(self, source):
        with self.lock:
            row = self.conn.execute(
                'SELECT COUNT(*) FROM chunks WHERE source = ?', (source,)).fetchone()
        return int(row[0] if row else 0)

    def set_source_state(self, source, digest, chunks, added, status='ok', error=''):
        with self.lock:
            try:
                self.conn.execute(
                    'INSERT INTO ingest_state (source, digest, chunks, added, updated_at, status, error)'
                    ' VALUES (?, ?, ?, ?, ?, ?, ?)'
                    ' ON CONFLICT(source) DO UPDATE SET digest=excluded.digest,'
                    ' chunks=excluded.chunks, added=excluded.added,'
                    ' updated_at=excluded.updated_at, status=excluded.status,'
                    ' error=excluded.error',
                    (source, digest, int(chunks), int(added), time.time(), status,
                     str(error or '')[:64]))
                self.conn.commit()
            except sqlite3.Error:
                self.conn.rollback()
                raise

    def sync_if_changed(self, source, text, meta=''):
        """内容与权限指纹未变且切片数一致时跳过写入；返回 (added, skipped)。"""
        text = (text or '').strip()
        digest = self.content_digest(text, meta)
        state = self.source_state(source)
        if state and state.get('digest') == digest and state.get('status') == 'ok':
            pieces = self._chunks(text)
            if int(state.get('chunks') or 0) == len(pieces) \
                    and self._chunk_count(source) == len(pieces):
                return 0, True
        added = self._apply_pieces(source, self._chunks(text), meta, remove_missing=True)
        self.set_source_state(source, digest, self._chunk_count(source), added)
        return added, False

    def ingest(self, source, text, meta=''):
        text = (text or '').strip()
        if not text:
            return 0
        return self._apply_pieces(source, self._chunks(text), meta, remove_missing=False)

    def sync(self, source, text, meta=''):
        """文件型来源事务同步：读取成功后以当前正文重建切片集合，删除旧切片。"""
        return self._apply_pieces(source, self._chunks((text or '').strip()), meta,
                                  remove_missing=True)

    def _effective_meta(self, source, meta):
        if self._auth_map is not None:
            if source not in self._auth_map:
                return None
            return self._auth_map[source]
        return meta

    def _allowed(self, source, meta, scope):
        effective = self._effective_meta(source, meta)
        if effective is None:
            return False
        vis = visibility_of(source, effective)
        if not scope:
            # 无会话范围的宿主直调保持旧行为；模型工具路径由 tool_search 校验范围。
            return True
        if vis[0] == 'public':
            return True
        if vis[0] == 'session':
            try:
                kind, key = scope[0], scope[1]
            except (TypeError, IndexError):
                return False
            return str(kind) == vis[1] and str(key) == vis[2]
        # admin / unclassified 不通过普通会话检索开放
        return False

    def search(self, query, limit=5, scope=None):
        """关键词检索。scope=(kind, key) 时只返回公开资料和当前会话资料。

        未分类/管理类/其他会话资料只对当前会话可见范围内过滤掉；
        scope=None 保持旧接口行为（宿主/测试直接调用）。
        """
        query = (query or '').strip()
        if not query:
            return []
        limit = max(1, int(limit))
        like = '%' + query.replace('%', '').replace('_', '') + '%'
        def _query(pattern):
            with self.lock:
                rows = self.conn.execute(
                    'SELECT source, meta, text, at FROM chunks WHERE text LIKE ? ORDER BY at DESC',
                    (pattern,)).fetchall()
            out = []
            for source, meta, text, at in rows:
                if not self._allowed(source, meta, scope):
                    continue
                effective = self._effective_meta(source, meta)
                vis = visibility_of(source, effective)
                out.append({'source': source, 'text': text, 'at': at, 'visibility': vis[0]})
                if len(out) >= limit:
                    break
            return out
        out = _query(like)
        if not out and len(query) >= 2:
            # 短词回退应基于授权后的结果为空，而不是全库是否存在精确命中。
            out = _query('%' + query[:2] + '%')
        return out

    def drop_unlisted(self, keep_sources):
        with self.lock:
            rows = self.conn.execute('SELECT DISTINCT source FROM chunks').fetchall()
            stale = [r[0] for r in rows if r[0] not in keep_sources]
            states = self.conn.execute('SELECT DISTINCT source FROM ingest_state').fetchall()
            stale_states = [r[0] for r in states if r[0] not in keep_sources]
            try:
                for source in stale:
                    self.conn.execute('DELETE FROM chunks WHERE source = ?', (source,))
                for source in stale_states:
                    self.conn.execute('DELETE FROM ingest_state WHERE source = ?', (source,))
                if stale or stale_states:
                    self.conn.commit()
            except sqlite3.Error:
                self.conn.rollback()
                raise
        return len(stale)

    def stats(self):
        with self.lock:
            total = self.conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0]
            sources = self.conn.execute('SELECT source, COUNT(*) FROM chunks GROUP BY source').fetchall()
        return {'chunks': total, 'sources': {s: c for s, c in sources}}

    def close(self):
        with self.lock:
            try:
                self.conn.close()
            except Exception:
                pass


class KBPlugin(Plugin):
    name = 'kb'
    description = '知识库检索'
    version = '0.1'
    needs = ()

    def setup(self):
        conf = self.cfg('kb', {}) or {}
        base = self.cfg('app.data_dir') or 'data'
        self.kb = KnowledgeBase(os.path.join(base, conf.get('file') or 'kb.db'))
        self.provide('kb', self.kb)
        # 是否由配置管理来源（配置过来源后，撤销来源应让旧切片不可检索）。
        self._managed = bool(conf.get('sources'))
        # 统一的来源登记项为 (path, meta) 二元组，增量导入时必须继续携带可见范围。
        self.sources = []
        for src in (conf.get('sources') or []):
            if isinstance(src, dict):
                path = src.get('path') or ''
                meta = json.dumps({k: src[k] for k in ('visibility', 'scope') if k in src},
                                  ensure_ascii=False)
                if path:
                    self.sources.append((path, meta))
                    self.ingest_source(path, meta=meta)
            elif src:
                self.sources.append((src, ''))
                self.ingest_source(src)
        self._update_auth_map()
        # 日记/归档会持续更新，小时级增量导入（hash 去重，重复导入是幂等的）
        self.every('ingest', 3600, self.ingest_all)
        self.register_tool(Tool(
            name='knowledge_search',
            description='在自己的知识库里检索：日记、聊天归档、收藏的文档。问“以前/上次/我记得”时先查这个。',
            parameters={'type': 'object', 'properties': {
                'query': {'type': 'string', 'description': '要检索的关键词'},
                'limit': {'type': 'integer', 'description': '返回几条，默认 5'}},
                'required': ['query']},
            handler=self.tool_search, danger='low'))
        stats = self.kb.stats()
        self.logger.info('知识库就绪：%d 段', stats['chunks'])

    def teardown(self):
        try:
            super().teardown()
        finally:
            try:
                self.kb.close()
            except Exception:
                pass

    def _source_files(self):
        """当前配置来源中仍存在的文件及各自元数据映射。"""
        mapping = {}
        for src in getattr(self, 'sources', []):
            if isinstance(src, (tuple, list)) and len(src) == 2:
                path, meta = src
            elif isinstance(src, dict):
                path = src.get('path') or ''
                meta = json.dumps({k: src[k] for k in ('visibility', 'scope') if k in src},
                                  ensure_ascii=False)
            else:
                path, meta = src, ''
            if not path:
                continue
            if os.path.isdir(path):
                for root, _dirs, files in os.walk(path):
                    for name in sorted(files):
                        if name.endswith(('.md', '.txt', '.jsonl')):
                            mapping[os.path.join(root, name)] = meta
            elif os.path.isfile(path):
                mapping[path] = meta
        return mapping

    def _update_auth_map(self):
        if not getattr(self, '_managed', False):
            self.kb.set_authorized(None)
            return None
        mapping = self._source_files()
        self.kb.set_authorized(mapping)
        self.kb.drop_unlisted(set(mapping))
        return mapping

    def ingest_source(self, path, meta=''):
        """目录会递归（日记按群分文件夹）。"""
        try:
            if os.path.isdir(path):
                for root, _dirs, files in os.walk(path):
                    for name in sorted(files):
                        if name.endswith(('.md', '.txt', '.jsonl')):
                            self.ingest_file(os.path.join(root, name), meta=meta)
            elif os.path.isfile(path):
                self.ingest_file(path, meta=meta)
        except Exception as error:
            self.logger.warning('知识库导入失败 %s: %s', path, error)

    def ingest_all(self):
        mapping = self._source_files()
        # 来源配置移除或文件删除后，其旧切片不得继续可检索。
        if getattr(self, '_managed', False):
            self.kb.set_authorized(mapping)
            self.kb.drop_unlisted(set(mapping))
        else:
            self.kb.set_authorized(None)
        summary = {'checked': 0, 'added': 0, 'skipped': 0, 'failed': 0, 'files': {}}
        for path, meta in mapping.items():
            summary['checked'] += 1
            result = self.ingest_file(path, meta=meta, detailed=True)
            summary['added'] += int(result.get('added') or 0)
            if result.get('skipped'):
                summary['skipped'] += 1
            if result.get('status') != 'ok':
                summary['failed'] += 1
            summary['files'][os.path.basename(path)] = {
                'status': result.get('status'), 'added': int(result.get('added') or 0),
                'chunks': int(result.get('chunks') or 0),
                'error': result.get('error') or ''}
        self.last_ingest = dict(summary, at=time.time())
        return summary

    def ingest_file(self, path, meta='', detailed=False):
        def _ret(result):
            if detailed:
                return result
            return int(result.get('added') or 0)
        try:
            with open(path, encoding='utf-8', errors='replace') as handle:
                text = handle.read()
        except Exception as error:
            err = type(error).__name__
            try:
                self.kb.set_source_state(path, '', self.kb._chunk_count(path), 0,
                                         status='error', error=err)
            except Exception:
                pass
            return _ret({'status': 'error', 'added': 0, 'skipped': False,
                         'chunks': 0, 'error': err})
        try:
            added, skipped = self.kb.sync_if_changed(path, text, meta=meta)
        except Exception as error:
            err = type(error).__name__
            try:
                self.kb.set_source_state(path, '', self.kb._chunk_count(path), 0,
                                         status='error', error=err)
            except Exception:
                pass
            return _ret({'status': 'error', 'added': 0, 'skipped': False,
                         'chunks': 0, 'error': err})
        chunks = self.kb._chunk_count(path)
        return _ret({'status': 'ok', 'added': added, 'skipped': skipped,
                     'chunks': chunks, 'error': ''})

    def tool_search(self, query, limit=5):
        scope = conversation.get()
        if model_tools.get():
            try:
                kind, key = scope[0], scope[1]
            except (TypeError, IndexError):
                return {'ok': False, 'error': '缺少可信会话范围'}
            if kind not in ('group', 'private') or not str(key or '').strip():
                return {'ok': False, 'error': '缺少可信会话范围'}
        try:
            limit = max(1, min(10, int(limit)))
        except (TypeError, ValueError):
            limit = 5
        hits = self.kb.search(query, limit, scope=scope)
        if not hits:
            return {'ok': True, 'result': '知识库里没有相关内容'}
        lines = ['%d. [%s] %s' % (i, os.path.basename(h['source']), h['text'].replace('\n', ' ')[:200])
                 for i, h in enumerate(hits, 1)]
        return {'ok': True, 'result': '\n'.join(lines)}


PLUGIN = KBPlugin
