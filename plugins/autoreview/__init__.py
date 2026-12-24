# -*- coding: utf-8 -*-
"""自动评审：12:00-02:00 每两小时小结群聊、初判新回复，小问题自动判，大问题 QQ 提醒。"""
import json
import os
import tempfile
import threading
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.tasks import TaskBusy
from core.policy import outbound_check
from core import delivery

from .judge import judge as judge_reply, summarize

BIG_WORDS = ('对象', '身份', '越界', '敏感', '注入', '安全', '泄露')
INTERNAL = ('提示词', '系统提示', '记忆库', '内核', '插件')


class AutoReviewPlugin(Plugin):
    name = 'autoreview'
    description = '定时小结 + 自动初判 + 大问题提醒'
    version = '0.1'
    needs = ('llm', 'reviews', 'sender')

    def setup(self):
        conf = self.cfg('autoreview', {}) or {}
        self.enabled = bool(conf.get('enabled', True))
        self.hours = set(int(h) for h in (conf.get('hours') or [0, 2, 12, 14, 16, 18, 20, 22]))
        self.groups = set(str(g) for g in (conf.get('groups') or []))
        self.owner = str(self.cfg('persona.owner') or '')
        self.confidence = float(conf.get('confidence') or 0.65)
        self.max_msgs = int(conf.get('max_msgs') or 400)
        self.chat_dir = state_path(self.ctx, self.cfg('chatlog.dir'), 'logs',
                                   legacy=self.cfg('chatlog.dir') or './data/logs')
        self.state_path = state_path(self.ctx, conf.get('state_file'), 'autoreview.json')
        self.state = self._load()
        self.llm_raw = self.ctx.get('llm:raw')
        self.reviews = self.ctx.get('reviews')
        self._running = False
        self.every('tick', 240, self.tick)
        self.logger.info('自动评审就绪：时段 %s，群 %s', sorted(self.hours), sorted(self.groups))

    # ---------- 状态 ----------
    def _load(self):
        try:
            with open(self.state_path, encoding='utf-8') as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self):
        folder = os.path.dirname(self.state_path) or '.'
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.autoreview', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self.state, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # ---------- 调度 ----------
    def tick(self):
        if not self.enabled:
            return
        self._flush_pending()
        now = time.time()
        local = time.localtime(now)
        if local.tm_hour not in self.hours:
            return
        slot = time.strftime('%Y%m%d%H', local)
        if slot == self.state.get('last_slot'):
            return
        if self._running:
            return
        self._running = True
        try:
            self._run(now, slot)
        except Exception:
            self.logger.error('自动评审失败', exc_info=True)
        finally:
            self._running = False

    @staticmethod
    def _is_partial_delivery(item):
        snapshot = item.get('snapshot')
        return ((isinstance(snapshot, dict) and snapshot.get('delivery') == 'partial')
                or str(item.get('trigger') or '').split(':')[-1] == 'partial_delivery')

    def _run(self, now, slot):
        start = float(self.state.get('last_run') or (now - 7200))
        if start >= now:
            start = now - 7200
        if now - start > 14 * 3600:
            start = now - 14 * 3600
        messages = self._messages(start, now)
        pending = [item for item in (self.reviews.pending_since(start, limit=300) or [])
                   if float(item.get('ts') or 0) <= now]
        # 部分投递记录的是已确认前缀，不代表模型的完整回答；仅保留供人工检查，
        # 避免自动把传输中断误判为人格/回答质量问题。
        eligible = [item for item in pending if not self._is_partial_delivery(item)]
        judged = self._judge_all(eligible) if eligible else []

        small, big, failed = [], [], []
        for item, result in judged:
            rid = str(item.get('id') or '')
            if result is None:
                failed.append(item)
                continue
            note = str(result.get('note') or '')
            expected_rev = item.get('revision')
            is_big = self._is_big(result)
            dec = '' if is_big else result.get('decision')
            corr = '' if is_big else result.get('correction')
            full_note = ('[待人工] ' if is_big else '[自动] ') + note
            try:
                ok = self.reviews.revise(rid, dec, corr, full_note,
                                         actor_type='auto', expected_revision=expected_rev)
            except TypeError:
                ok = self.reviews.revise(rid, dec, corr, full_note)
            if ok is False:
                self.logger.info('自动评审跳过已被人工或新版本更新的记录：%s', rid)
                continue
            if is_big:
                big.append(result)
            else:
                small.append(result)

        summary = self._summary(messages, start, now)
        span = '%s–%s' % (self._fmt(start, '%H:%M'), self._fmt(now, '%H:%M'))
        lines = ['【%s 群聊小结】' % self._fmt(now, '%H:%M'), summary,
                 '机器人这段回了 %d 条，自动判了 %d 条。' % (len(pending), len(small))]
        pending_left = int((self.reviews.stats() or {}).get('pending') or 0)
        if big:
            lines.append('⚠ 有 %d 条需要你看：%s' % (len(big), '；'.join(
                str(x.get('note') or '')[:24] for x in big[:3])))
            lines.append('去控制台 → 回复 → 待判 里看。')
        elif pending_left:
            lines.append('控制台还有 %d 条待判（含之前留下的）。' % pending_left)
        else:
            lines.append('没有需要你裁决的。')
        if failed:
            lines.append('另有 %d 条自动判失败，留在待判。' % len(failed))

        should_push = bool(messages or pending or big or failed)
        if should_push:
            text = chr(10).join(lines)
            try:
                result = self._push_result(text)
                state = result.get('delivery') if isinstance(result, dict) else 'unknown'
                if state == 'confirmed':
                    self.logger.info('推送内容：%s', text.replace(chr(10), ' / ')[:200])
                elif state == 'rejected' and result.get('reason') == 'safety_blocked':
                    pass
                elif state == 'rejected':
                    self.logger.warning('自动评审推送被拒绝（%s），稍后重试',
                                        result.get('reason') or '')
                    self.state['pending_push'] = text
                elif state == 'simulated':
                    self.logger.info('影子模式：自动评审未真实推送')
                else:
                    # unknown/queued：不自动重发，避免重复消息
                    self.logger.warning('自动评审推送结果未确认（%s），不自动重发', state)
            except Exception as error:
                self.logger.warning('自动评审推送失败，稍后重试: %s', error)
                self.state['pending_push'] = text
        self.state.update({'last_run': now, 'last_slot': slot,
                           'last_counts': {'messages': len(messages), 'replies': len(pending),
                                           'small': len(small), 'big': len(big),
                                           'failed': len(failed)}})
        self._save()
        self.logger.info('自动评审完成 %s：消息 %d，回复 %d，自动 %d，待人工 %d',
                         slot, len(messages), len(pending), len(small), len(big))

    def _flush_pending(self):
        text = str(self.state.get('pending_push') or '')
        if not text:
            return
        try:
            result = self._push_result(text)
        except Exception as error:
            self.logger.debug('待推送消息仍未发出: %s', error)
            return
        state = result.get('delivery') if isinstance(result, dict) else 'unknown'
        if state == 'rejected' and result.get('reason') != 'safety_blocked':
            # 明确拒绝：保留待推送，下个周期重试
            return
        if state != 'confirmed':
            self.logger.info('待推送消息未确认（%s），不再自动重发', state)
        self.state.pop('pending_push', None)
        self._save()

    # ---------- 判断 ----------
    def _is_big(self, result):
        if result.get('decision') == 'wrong_target':
            return True
        if float(result.get('confidence') or 0) < self.confidence:
            return True
        note = str(result.get('note') or '')
        if any(word in note for word in BIG_WORDS):
            return True
        return False

    def _judge_all(self, items):
        """并发初判走统一有界 model 队列，不再自建线程池与主回复争抢模型资源。"""
        if not self.llm_raw or not items:
            return [(item, None) for item in items]
        out = []
        limit = int(self.cfg('autoreview.judge_concurrency') or 4)
        limit = max(1, min(8, limit))
        pending = list(items)
        service = self.ctx.get('persona_card')
        options = {'card': service.card, 'model': self.cfg('llm.model') or 'deepseek-chat'} if service else {}
        while pending:
            batch, pending = pending[:limit], pending[limit:]
            futures = []
            for item in batch:
                def run(item=item):
                    return self.model_request(judge_reply, self.llm_raw, item, kind='review', **options)
                submitted = self.submit_task('model', run)
                if not submitted:
                    self.logger.info('自动判队列已满或不可用（%s），留待下轮', submitted.reason)
                    out.append((item, None))
                    continue
                futures.append((item, submitted))
            for item, handle in futures:
                try:
                    out.append((item, handle.result(timeout=75)))
                except TaskBusy as error:
                    self.logger.info('单条自动判模型繁忙 %s: %s', item.get('id'), error.reason)
                    out.append((item, None))
                except Exception as error:
                    self.logger.warning('单条自动判失败 %s: %s', item.get('id'), error)
                    out.append((item, None))
        return out

    # ---------- 群聊记录 ----------
    def _messages(self, start, end):
        rows = []
        try:
            names = sorted(n for n in os.listdir(self.chat_dir)
                           if n.startswith('chat-') and n.endswith('.jsonl'))
        except OSError:
            return rows
        days = set()
        cursor = start
        while cursor <= end:
            days.add(time.strftime('%Y-%m-%d', time.localtime(cursor)))
            cursor += 12 * 3600
        days.add(time.strftime('%Y-%m-%d', time.localtime(end)))
        for name in names:
            if name[5:-6] not in days:
                continue
            try:
                with open(os.path.join(self.chat_dir, name), encoding='utf-8', errors='replace') as handle:
                    for line in handle:
                        try:
                            item = json.loads(line)
                        except Exception:
                            continue
                        ts = float(item.get('ts') or 0)
                        if ts < start or ts > end:
                            continue
                        if item.get('kind') != 'group' or str(item.get('key')) not in self.groups:
                            continue
                        text = str(item.get('text') or '').strip()
                        if not text or text in ('[图片]', '[表情]', '[语音]', '[视频]'):
                            continue
                        rows.append({'ts': ts, 'name': item.get('name') or '群友',
                                     'text': text[:160]})
            except OSError:
                continue
        # 回顾层：把已脱敏、可归档的素材摘要按真实发言时间戳附加到原行（不另造发言）。
        media_by_ts = {}
        try:
            from core import media_journal
            sessions = set(media_journal.session_hash('group', g) for g in self.groups)
            journal = media_journal.MediaJournal(self.chat_dir)
            for day in sorted(days):
                for rec in journal.records_for_day(day):
                    if not rec.get('archive') or rec.get('kind') != 'group':
                        continue
                    if sessions and str(rec.get('session') or '') not in sessions:
                        continue
                    key_ts = float(rec.get('chat_ts') or rec.get('message_ts') or 0)
                    if key_ts and start <= key_ts <= end:
                        media_by_ts.setdefault(round(key_ts, 3), []).extend(
                            media_journal.render_lines(rec.get('summary')))
        except Exception:
            media_by_ts = {}
        if media_by_ts:
            for row in rows:
                extra = media_by_ts.get(round(float(row.get('ts') or 0), 3)) or []
                if extra:
                    row['text'] = (row['text'] + '\n' + '\n'.join(extra))[:400]
        rows.sort(key=lambda x: x['ts'])
        return rows[-self.max_msgs:]

    def _summary(self, messages, start, end):
        if not messages:
            return '这段时间群里没人说话。'
        if not self.llm_raw:
            return '收到 %d 条消息（没有可用的总结模型）。' % len(messages)
        lines = ['%s: %s' % (row['name'], row['text']) for row in messages]
        try:
            text = self.model_request(
                summarize, self.llm_raw, lines,
                '%s–%s' % (self._fmt(start, '%m-%d %H:%M'), self._fmt(end, '%H:%M')),
                kind='review')
            if text:
                return text
        except TaskBusy as error:
            self.logger.info('群聊小结模型繁忙（%s）', error.reason)
        except Exception as error:
            self.logger.warning('群聊小结生成失败: %s', error)
        return '收到 %d 条消息，总结生成失败。' % len(messages)

    # ---------- 推送 ----------
    def _push_result(self, text):
        if not self.owner:
            raise RuntimeError('没有 sender 或 owner')
        payload = {'kind': 'private', 'user_id': self.owner}
        ok, hits = outbound_check(self.ctx, payload, text)
        if not ok:
            self.logger.warning('自动评审内容命中安全策略，未发送: %s', hits)
            return delivery.make('rejected', reason='safety_blocked', retcode=403)
        result = delivery.send(self.ctx, payload, text)
        if result.get('delivery') == 'confirmed':
            self.logger.info('自动评审已私聊推送给主人（%d 字）', len(text))
        return result

    def _push(self, text):
        return self._push_result(text).get('delivery') == 'confirmed'

    @staticmethod
    def _fmt(ts, fmt):
        return time.strftime(fmt, time.localtime(ts))


PLUGIN = AutoReviewPlugin
