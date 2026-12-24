# -*- coding: utf-8 -*-
"""记忆插件：分层记忆（L1/L2/DL1/DL2/DL3）+ 衰减 + 整理。

和后端的关系：
- backend = json   —— 老实现，窗口 60 条 + 归档 md + 单条摘要（回滚用）
- backend = sqlite —— 分层库，按保持率淡出、按分数注入、按《出处》溯源

对上层保持同一套接口（remember/history/summary/set_summary/journal_*/data），
所以 persona、commands、webui、morning、asker 都不用改。
"""
import os
import threading
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.tools import Tool
from core.turn import conversation

from . import digest as digest_mod
from . import inject as inject_mod
from .json_backend import JsonMemory
from .store import SqliteStore, ReadOnlyError, StorageError

LIVE_MAX = 60


class MemoryService:
    """门面：外面只看这一层，换后端不动调用方。"""

    def __init__(self, base, conf=None, logger=None, *, migration_sources=None):
        conf = conf or {}
        self.log = logger
        self.backend = 'sqlite' if str(conf.get('backend') or '').lower() == 'sqlite' else 'json'
        self.live_max = int(conf.get('live_max') or LIVE_MAX)
        self.on_trim = None
        self.digest_lock = threading.Lock()
        self.last_digest = {}
        self.migrate_stats = None
        if self.backend == 'sqlite':
            mode = str(conf.get('write_mode') or 'auto').lower()
            if mode not in ('auto', 'readonly', 'exclusive'):
                if logger:
                    logger.warning('未知 write_mode=%s，按 auto 处理', mode)
                mode = 'auto'
            self.store = SqliteStore(
                os.path.join(base, conf.get('db') or 'memory.db'),
                journal_dir=os.path.join(base, conf.get('journal_dir') or 'journal'),
                live_max=self.live_max, logger=logger,
                reader=(mode == 'readonly'))
            self.read_only = self.store.read_only
            if mode == 'exclusive' and self.read_only:
                self.store.close()
                raise RuntimeError('记忆库写锁被其他进程占用，exclusive 模式下拒绝以只读启动')
            if not self.read_only:
                # 只有拿到写者资格的实例才允许恢复、建表和迁移
                try:
                    self.store.crash_recovery()
                    if conf.get('migrate', True):
                        if not self.store._meta('migrated_at'):
                            from . import migrate
                            self.migrate_stats = migrate.run(
                                self.store, base, self.store.journal_dir, logger, self.live_max,
                                bool(conf.get('migrate_journal')), **(migration_sources or {}))
                            if logger:
                                logger.info('记忆迁移完成：%s', self.migrate_stats)
                        # v2 来源回填独立于旧 JSON 导入标记；只在获得写者资格时执行。
                        with self.store.atomic():
                            if not self.store._meta('cognition_origin_backfill_v1'):
                                from .migrations_v2 import MigratorV2
                                stats = MigratorV2(self.store, self.store.index).backfill_entries_origin()
                                self.store._set_meta('cognition_origin_backfill_v1', 'done')
                                if logger:
                                    logger.info('来源迁移完成：%s', stats)
                    with self.store.atomic():
                        if not self.store._meta('derived_acl_repair_v1'):
                            from .migrations_v2 import MigratorV2
                            MigratorV2(self.store, self.store.index).repair_derived_permissions()
                            self.store._set_meta('derived_acl_repair_v1', 'done')
                except BaseException:
                    self.store.close()
                    raise
            elif logger:
                logger.info('记忆库以只读方式打开，跳过崩溃恢复与迁移')
        else:
            self.store = JsonMemory(
                os.path.join(base, conf.get('file') or 'memory.json'),
                os.path.join(base, conf.get('journal_dir') or 'journal'),
                self.live_max)
            self.read_only = False
        self.cfg = conf
        self.people = None
        self.lexicon = None
        self.rules = None
        self.learning = None
        self.recall_engine = None
        self.feedback_consumer = None
        self.migrator = None
        if self.backend == 'sqlite':
            from .people import PeopleRepo
            from .lexicon import LexiconRepo
            from .rule_store import RuleRepo
            from .learning import LearningScheduler
            from .recall import RecallEngine
            from .feedback import FeedbackConsumer
            from .migrations_v2 import MigratorV2
            self.people = PeopleRepo(self.store)
            self.lexicon = LexiconRepo(self.store)
            self.rules = RuleRepo(self.store)
            self.learning = LearningScheduler(self.store, self.lexicon, logger=logger)
            self.recall_engine = RecallEngine(
                self.store, getattr(self.store, 'index', None),
                self.people, self.lexicon, self.rules,
            )
            self.feedback_consumer = FeedbackConsumer(self.store, logger=logger)
            self.migrator = MigratorV2(self.store, getattr(self.store, 'index', None))

    # ---------- 兼容层 ----------
    @property
    def data(self):
        if self.backend == 'sqlite':
            return self.store.legacy_view()
        return self.store.data

    def remember(self, kind, key, role, text, name='', uid=None, ts=None, permit=None):
        try:
            if self.backend == 'sqlite':
                dropped, total = self.store.remember(
                    kind, key, role, text, name=name, uid=uid, ts=ts, permit=permit)
            else:
                if permit is not None:
                    from .eligibility import PERM_ARCHIVE, PERM_RECALL
                    if not (permit.allows(PERM_ARCHIVE) and permit.allows(PERM_RECALL)):
                        return [], 0
                dropped, total = self.store.remember(kind, key, role, text, name=name, uid=uid, ts=ts)
        except ReadOnlyError:
            if self.log:
                self.log.debug('记忆库只读，忽略写入')
            return [], 0
        if dropped and self.on_trim:
            try:
                self.on_trim({'kind': kind, 'key': key, 'dropped': len(dropped), 'total': total})
            except Exception:
                pass
        return dropped, total

    def remember_meta(self, kind, key, role, text, name='', uid=None, ts=None, **meta):
        if self.backend == 'sqlite':
            try:
                return self.store.remember_meta(kind, key, role, text, name=name, uid=uid, ts=ts, **meta)
            except ReadOnlyError:
                return None
            except StorageError:
                return None
        return self.remember(kind, key, role, text, name=name, uid=uid, ts=ts)

    def supersede(self, kind, key, match, reason='corrected'):
        """纠正后的旧事实标记失效（仅 sqlite 后端）。"""
        if self.backend != 'sqlite' or self.read_only:
            return 0
        try:
            n = self.store.supersede(kind, key, match, reason=reason)
        except StorageError:
            return 0
        if n:
            inject_mod.clear_cache(kind, key)
        return n

    def history(self, kind, key, limit=None):
        return self.store.history(kind, key, limit)

    def summary(self, kind, key):
        if self.backend == 'sqlite':
            # 走带缓存的那条路：persona 每次攒 prompt 都会问一遍
            return inject_mod.build(self.store, kind, key, self.cfg, None)
        return self.store.summary(kind, key)

    def set_summary(self, kind, key, text):
        if self.backend == 'sqlite':
            if self.read_only:
                return
            text = str(text or '').strip()
            if not text:
                return
            mark = 'legacy-sum:%s:%s' % (kind, key)
            with self.store.atomic():
                row = self.store.conn.execute(
                    'SELECT id FROM entries WHERE dedupe = ?', (mark,)).fetchone()
                if row:
                    self.store.patch([row['id']], text=text, updated_at=time.time())
                else:
                    self.store.insert(kind, key, text, role='', layer='DL3', kind='summary',
                                      importance=0.8, heat=1.5, ts=time.time(), dedupe=mark)
            inject_mod.clear_cache(kind, key)
            return
        self.store.set_summary(kind, key, text)

    def journal_path(self, kind, key):
        return self.store.journal_path(kind, key)

    def journal_tail(self, kind, key, lines=80):
        return self.store.journal_tail(kind, key, lines)

    def archived_count(self, kind, key):
        return self.store.archived_count(kind, key)

    def flush_journals(self):
        """补偿写入失败的 Markdown 归档；只读或非 sqlite 时跳过。
        返回待补偿失败条数（>=0），整体查询/存储异常返回 -1。
        """
        if self.backend != 'sqlite' or self.read_only:
            return 0
        try:
            return self.store.flush_pending_journals()
        except Exception as error:
            if self.log:
                self.log.warning('归档补偿失败: %s', error)
            return -1

    def set_media_lookup(self, lookup):
        """注入素材摘要查询；sqlite 后端在 lookup 就绪后触发启动归档补偿。"""
        self.media_lookup = lookup
        if self.backend == 'sqlite':
            try:
                return self.store.set_media_lookup(lookup)
            except Exception as error:
                if self.log:
                    self.log.warning('启动归档补偿失败: %s', error)
                return -1
        try:
            self.store.media_lookup = lookup
        except Exception:
            pass
        return 0

    def save(self):
        """定时落盘：sqlite 走存储层加锁提交；失败记录日志并向上抛 CommitError。"""
        if self.backend == 'json':
            try:
                self.store.save()
            except Exception as error:
                if self.log:
                    self.log.warning('保存记忆失败: %s', error)
                raise
            return False
        try:
            if self.read_only:
                return False
            return self.store.save()
        except StorageError as error:
            if self.log:
                self.log.error('保存记忆失败: %s', error)
            raise

    # ---------- 新能力 ----------
    def prompt_block(self, kind, key, query=None):
        if self.backend != 'sqlite':
            return self.store.summary(kind, key)
        return inject_mod.build(self.store, kind, key, self.cfg, query)

    def recall_scoped(self, scope, query, limit=6, explicit_uids=()):
        """统一授权多路召回（需提供 ReadScope）。"""
        if self.backend != 'sqlite' or self.recall_engine is None:
            return {'intent': 'casual', 'hits': [], 'tracebacks': [], 'target_uids': []}
        return self.recall_engine.recall(scope, query, limit=limit, explicit_uids=explicit_uids)

    def build_context_plan(self, scope, query, explicit_uids=()):
        """构造分区上下文与曝光清单（前缀稳态区 + 动态尾部区）。"""
        if self.backend != 'sqlite' or self.recall_engine is None:
            return {'intent': 'casual', 'stable_text': '', 'dynamic_text': '', 'traces': [], 'hits': []}
        return self.recall_engine.build_context_plan(scope, query, explicit_uids=explicit_uids)

    def search_hits(self, query, limit=6, kind=None, key=None):
        return self.store.search(query, limit=limit, kind=kind, key=key)

    def search_text(self, query, limit=6, kind=None, key=None):
        hits = self.search_hits(query, limit, kind=kind, key=key)
        if not hits:
            return '没找到相关的记忆。可以换个说法，或者用更短的关键词。'
        lines = []
        for hit in hits:
            tag = '[%s]' % hit.get('layer')
            mark = ('[#%s]' % hit['id']) if hit.get('id') else ''
            lines.append('- %s %s %s %s' % (hit.get('when') or '', tag, mark, hit.get('text')))
        lines.append('（确认这些确实相关，再调 memory_attend 传 id；只搜到不算数）')
        return '\n'.join(lines)

    def attend(self, ids, kind=None, key=None):
        if self.backend != 'sqlite' or self.read_only:
            return 0
        try:
            return self.store.attend(ids, kind=kind, key=key)
        except StorageError as error:
            if self.log:
                self.log.warning('attend 失败: %s', error)
            raise

    def forget(self, entry_id, reason='manual'):
        if self.backend != 'sqlite' or self.read_only:
            return False
        try:
            return self.store.forget(entry_id, reason)
        except StorageError as error:
            if self.log:
                self.log.warning('forget 失败: %s', error)
            raise

    def decay(self):
        if self.backend != 'sqlite' or self.read_only:
            return 0
        faded = self.store.decay_pass(self.cfg)
        if faded and self.log:
            self.log.info('衰减：%d 条淡出', faded)
        return faded

    def digest_once(self, kind, key, llm, scene=''):
        """整理一个会话。llm 是 ctx.get('llm')。"""
        if self.backend != 'sqlite' or self.read_only or llm is None:
            return {'ok': False, 'skipped': 'unavailable'}
        if not self.digest_lock.acquire(False):
            return {'ok': False, 'skipped': 'busy'}
        try:
            result = digest_mod.run_digest(self.store, llm, kind, key,
                                           scene=scene, log=self.log)
            self.last_digest['%s:%s' % (kind, key)] = dict(result, at=time.time())
            inject_mod.clear_cache(kind, key)
            return result
        finally:
            self.digest_lock.release()

    def digest_tick(self, llm, quiet_sec=180, min_batch=10, max_per_tick=2, backlog=50):
        """定时调度：安静的会话整理，积压太多的也整理。

        光看「安静」会饿死热闹的群：一直有人说话，idle_for 永远到不了阈值，
        待整理的原文就越堆越多（实测某个群堆到 59 条一次没整理过）。
        所以再加一条：待整理条数超过 backlog，不管吵不吵都先压一批。
        """
        if self.backend != 'sqlite' or self.read_only or llm is None:
            return []
        done = []
        for item in self.store.pending_batches(min_batch)[:max_per_tick]:
            quiet = self.store.idle_for(item['kind'], item['key']) >= quiet_sec
            if not quiet and item['n'] < backlog:
                continue
            result = self.digest_once(item['kind'], item['key'], llm)
            result['reason'] = 'quiet' if quiet else 'backlog(%d)' % item['n']
            done.append(result)
        return done

    def stats_text(self):
        if self.backend != 'sqlite':
            lines = []
            for bucket in ('private', 'groups'):
                for key, items in (self.data.get(bucket) or {}).items():
                    lines.append('%s %s：窗口 %d 条，归档 %d 条' % (
                        bucket, key, len(items), self.archived_count(
                            'group' if bucket == 'groups' else 'private', key)))
            return '\n'.join(lines) or '（还没有任何记忆）'
        counts = self.store.counts()
        total = sum(v['n'] for v in counts.values())
        parts = ['%s %d 条/%d 字' % (layer, v['n'], v['chars']) for layer, v in sorted(counts.items())]
        lines = ['后端 sqlite%s' % ('（只读）' if self.read_only else ''),
                 '总计 %d 条' % total,
                 ' · '.join(parts) or '（空）']
        pending = self.store.pending_batches(min_batch=1)
        if pending:
            lines.append('待整理：' + '，'.join('%s/%s %d 条' % (p['kind'], p['key'], p['n'])
                                           for p in pending[:5]))
        pending_journals = self.store.pending_journals()
        if pending_journals:
            lines.append('归档待补偿：%d 条' % len(pending_journals))
        failures = self.store.digest_failures()
        if failures:
            lines.append('整理失败待重试：' + '，'.join(
                '%s %d 条' % (state, n) for state, n in sorted(failures.items())))
        err = self.store._meta('last_digest_error')
        if err:
            lines.append('最近一次整理失败：%s' % err)
        return '\n'.join(lines)

    def close(self):
        try:
            self.store.close()
        except Exception:
            pass


class MemoryPlugin(Plugin):
    name = 'memory'
    description = '分层记忆：窗口 + 衰减 + 摘要 + 检索'
    version = '0.2'

    def setup(self):
        conf = self.cfg('memory', {}) or {}
        base = self.cfg('app.data_dir') or 'data'
        migration_sources = None
        if self.ctx.get('persona_card'):
            conf = dict(conf)
            for key, default in [('file', 'memory.json'), ('db', 'memory.db'), ('journal_dir', 'journal')]:
                conf[key] = os.path.abspath(state_path(self.ctx, conf.get(key), default))
            base = os.path.dirname(conf['db'])
            if str(conf.get('backend') or '').lower() == 'sqlite' and conf.get('migrate', True):
                migration_sources = {
                    'memory_file': conf['file'],
                    'logs_dir': state_path(self.ctx, self.cfg('chatlog.dir'), 'logs'),
                }
        self.service = MemoryService(base, conf, logger=self.logger, migration_sources=migration_sources)
        self.provide('memory', self.service)
        self.service.on_trim = lambda payload: self.ctx.bus.emit('memory:trim', payload)
        # 先注入 media_lookup，再由它触发启动归档补偿（避免素材摘要行被丢弃）。
        self.service.set_media_lookup(self._media_lookup)

        self.register_tool(Tool(
            name='memory_search',
            description='检索长期记忆：谁在什么时候说过什么、以前的约定和偏好。'
                        'query 给关键词或短句，别写整段话。',
            parameters={'type': 'object', 'properties': {
                'query': {'type': 'string', 'description': '关键词'},
                'limit': {'type': 'integer', 'description': '返回几条，默认 5'}},
                'required': ['query']},
            handler=self.tool_search, danger='low'))

        self.register_tool(Tool(
            name='memory_attend',
            description='确认哪些记忆 id 确实相关。被确认的记忆热度 +1；搜到但不确认不会涨。',
            parameters={'type': 'object', 'properties': {
                'ids': {'type': 'array', 'items': {'type': 'integer'},
                        'description': 'memory_search 返回里的 #id'}},
                'required': ['ids']},
            handler=self.tool_attend, danger='low'))

        if self.service.backend == 'sqlite' and not self.service.read_only:
            every = int(conf.get('digest_every') or 120)
            self.every('digest', every, self.tick_digest)
            self.every('decay', int(conf.get('decay_every') or 3600), self.service.decay)
            self.every('feedback', int(conf.get('feedback_every') or 120), self.tick_feedback)
        self.every('flush', 60, self.tick_flush)
        self.logger.info('记忆后端 %s，窗口 %d%s', self.service.backend, self.service.live_max,
                         '（只读）' if self.service.read_only else '')

    # ---------- 工具 ----------
    def tool_search(self, query='', limit=5):
        scope = conversation.get()
        if scope is None:
            return {'ok': False, 'error': '缺少可信会话范围'}
        try:
            limit = max(1, min(10, int(limit)))
        except (TypeError, ValueError):
            limit = 5
        text = self.service.search_text(str(query or '')[:240], limit, kind=scope[0], key=scope[1])
        return {'ok': True, 'result': text}

    def tool_attend(self, ids=None):
        scope = conversation.get()
        if scope is None:
            return {'ok': False, 'error': '缺少可信会话范围'}
        ids = ids if isinstance(ids, list) else []
        done = self.service.attend(ids[:20], kind=scope[0], key=scope[1])
        return {'ok': True, 'result': '已确认 %d 条' % done if done else '没有有效的 id'}

    # ---------- 素材摘要关联 ----------
    def _media_lookup(self, kind, key, ts):
        """归档/回顾时按真实发言时间戳取可归档的脱敏素材摘要行。

        素材依赖不可用或读取失败时向上抛出，由归档补偿保留队列重试；
        不再把异常吞成「没有素材」。
        """
        if kind not in ('group', 'private') or key is None or not ts:
            return []
        from core import media_journal
        journal = media_journal.journal_for(self.ctx)
        if journal is None:
            raise media_journal.MediaJournalError('素材摘要存储不可用')
        date = time.strftime('%Y-%m-%d', time.localtime(float(ts)))
        return journal.summaries_for_message(kind, key, ts, date=date, strict=True)

    # ---------- 定时 ----------
    def tick_flush(self):
        """定时提交事务并重试上次失败的归档补偿。"""
        failed = self.service.flush_journals()
        if failed:
            self.logger.warning('归档补偿仍有 %s 条待重试', failed)
        return self.service.save()

    def tick_feedback(self):
        """定时按事件 ID 幂等消费 reviews outbox（观察态，不自动改写人格）。"""
        consumer = getattr(self.service, 'feedback_consumer', None)
        reviews = self.ctx.get('reviews')
        if consumer is None or reviews is None or self.service.read_only:
            return {'consumed': 0, 'acked': 0}
        try:
            return consumer.consume_from_reviews(reviews)
        except Exception:
            self.logger.debug('反馈消费失败', exc_info=True)
            return {'consumed': 0, 'acked': 0}

    def tick_digest(self):
        learning = getattr(self.service, 'learning', None)
        if learning is not None and not self.service.read_only:
            try:
                learning.reclaim_expired_leases()
            except Exception:
                self.logger.debug('回收过期学习租约失败', exc_info=True)
        llm = self.ctx.get('llm')
        if llm is None:
            return
        # 整理属于后台模型任务：每次模型调用经过统一并发闸门，繁忙时整批保留。
        def gated(messages, **kwargs):
            return self.model_request(llm, messages, kind='digest', **kwargs)

        if bool(self.cfg('memory.v2_learning', False)) and learning is not None:
            if self.service.read_only:
                return
            def joint_call(system, user):
                return gated([{'role': 'system', 'content': system},
                              {'role': 'user', 'content': user}],
                             temperature=0.3, max_tokens=900)
            return learning.run_due(joint_call,
                max_sessions=int(self.cfg('memory.v2_max_sessions') or 2),
                batch_size=int(self.cfg('memory.v2_batch_size') or 20),
                digest_quiet=int(self.cfg('memory.quiet_sec') or 180),
                digest_min=int(self.cfg('memory.digest_min_batch') or 10),
                digest_backlog=int(self.cfg('memory.digest_backlog') or 50))

        results = self.service.digest_tick(
            gated, quiet_sec=int(self.cfg('memory.quiet_sec') or 180),
            min_batch=int(self.cfg('memory.digest_min_batch') or 10),
            backlog=int(self.cfg('memory.digest_backlog') or 50))
        for result in results:
            if result.get('ok'):
                self.logger.info('整理完成：%s', result)
            elif result.get('skipped') == 'busy':
                self.logger.info('整理模型繁忙，本批保留到下一轮')

    def teardown(self):
        try:
            super().teardown()
        finally:
            try:
                self.service.on_trim = None
                self.service.media_lookup = None
                store = getattr(self.service, 'store', None)
                if store is not None:
                    store.media_lookup = None
            except Exception:
                pass
            self.service.close()


PLUGIN = MemoryPlugin
