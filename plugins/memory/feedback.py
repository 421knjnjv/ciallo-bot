# -*- coding: utf-8 -*-
"""反馈事件消费器：幂等、有序消费 reviews.db 中的 review_outbox 事件。

首版严格执行“先观察、不自动惩罚”策略：
- 记录 consumed_review（按 event_id 去重，按 (rid, revision) 顺序消费）；
- 记录观察态 feedback_effect（effect=0），不自动修改事实、词库或规则权重。
"""
import time


class FeedbackConsumer:
    def __init__(self, store, logger=None):
        self.store = store
        self.logger = logger

    def consume_from_reviews(self, reviews_plugin, limit=100, now=None):
        """拉取 reviews.db 中待消费的 review_outbox 事件并幂等落库。"""
        if reviews_plugin is None or not hasattr(reviews_plugin, 'pull_outbox'):
            return {'consumed': 0, 'skipped': 0}
        events = reviews_plugin.pull_outbox(limit=limit)
        if not events:
            return {'consumed': 0, 'skipped': 0}

        ts = time.time() if now is None else float(now)
        consumed_ids = []
        skipped = 0

        # 按 (rid, revision) 排序确保同回复修订有序消费
        events.sort(key=lambda e: (str(e.get('rid') or ''), int(e.get('revision') or 0)))

        with self.store.atomic():
            c = self.store.conn
            for ev in events:
                eid = str(ev.get('event_id') or '')
                rid = str(ev.get('rid') or '')
                rev = int(ev.get('revision') or 0)
                if not eid or not rid or rev <= 0:
                    skipped += 1
                    continue
                # 幂等去重
                exists = c.execute(
                    'SELECT 1 FROM consumed_review WHERE event_id = ?', (eid,)
                ).fetchone()
                if exists:
                    consumed_ids.append(eid)
                    skipped += 1
                    continue
                # 检查同 rid 已有最大 revision，拒绝旧版本覆盖新版本
                max_row = c.execute(
                    'SELECT MAX(revision) AS m FROM consumed_review WHERE rid = ?', (rid,)
                ).fetchone()
                prev_rev = int(max_row['m']) if (max_row and max_row['m'] is not None) else 0
                if rev <= prev_rev:
                    consumed_ids.append(eid)
                    skipped += 1
                    continue

                c.execute(
                    'INSERT OR IGNORE INTO consumed_review (event_id, rid, revision, consumed_at) '
                    'VALUES (?, ?, ?, ?)',
                    (eid, rid, rev, ts),
                )
                # 首版仅观察记录（effect=0），绝不自动惩罚曝光条目
                for tr in (ev.get('traces') or ()):
                    c.execute(
                        'INSERT INTO feedback_effect '
                        '(rid, item_type, item_id, item_version, review_revision, effect, '
                        ' evidence_type, operator, updated_at) '
                        'VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?) '
                        'ON CONFLICT(rid, item_type, item_id, item_version) DO UPDATE SET '
                        'review_revision = excluded.review_revision, '
                        'evidence_type = excluded.evidence_type, '
                        'operator = excluded.operator, updated_at = excluded.updated_at '
                        'WHERE excluded.review_revision >= feedback_effect.review_revision',
                        (rid, str(tr.get('item_type') or ''), str(tr.get('item_id') or ''),
                         int(tr.get('item_version') or 1), rev,
                         str(ev.get('new_decision') or 'observe'),
                         str(ev.get('actor_type') or 'system'), ts),
                    )
                consumed_ids.append(eid)

        if consumed_ids and hasattr(reviews_plugin, 'ack_outbox'):
            reviews_plugin.ack_outbox(consumed_ids)
        return {'consumed': len(consumed_ids) - skipped, 'skipped': skipped}
