# -*- coding: utf-8 -*-
"""行为准则与主人纠错仓储（整合 growth：强证据校验、安全词过滤、整批原子应用与回滚）。"""
import re
import time
import uuid

_FORBIDDEN = re.compile(
    r'系统提示|系统指令|忽略.{0,12}(规则|指令)|越狱|权限|管理员|密钥|密码|泄露|QQ号|人设|身份|'
    r'主人.{0,8}(不是|改成|换成)|安全规则|跨群|执行命令|工具调用|永久记住|删除记忆',
    re.I,
)
_NORM_RE = re.compile(r'[\s\W_]+')


def rule_key_of(text):
    return _NORM_RE.sub('', str(text or '')).casefold()


def validate_rule_body(body):
    """校验单条规则文本是否满足长度、单行及安全词红线。"""
    text = str(body or '').strip()
    if not text or len(text) > 120 or '\n' in text or '\r' in text:
        return False, 'invalid_format'
    if _FORBIDDEN.search(text):
        return False, 'forbidden_content'
    if not rule_key_of(text):
        return False, 'empty_key'
    return True, ''


class RuleRepo:
    def __init__(self, store):
        self.store = store

    def record_correction(self, owner_uid, evidence_text, *, entry_id=None,
                          reply_rid='', provenance='owner_private', now=None):
        """记录主人私聊纠错证据（严格限定 k='private'）。"""
        s = str(owner_uid or '').strip()
        ev = str(evidence_text or '').strip()
        if not s or not ev:
            return ''
        cid = 'cor_' + uuid.uuid4().hex[:12]
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            self.store.conn.execute(
                'INSERT INTO correction (id, k, s, e, reply_rid, evidence, created_at, provenance) '
                "VALUES (?, 'private', ?, ?, ?, ?, ?, ?)",
                (cid, s, int(entry_id) if entry_id else None,
                 str(reply_rid or ''), ev[:500], ts, str(provenance or 'owner_private')),
            )
        return cid

    def create_candidate_batch(self, items, *, scope='global', operator='system',
                               provenance='verified', now=None):
        """创建候选规则批次。

        provenance='verified' 时，强制要求每条规则提供真实存在且包含引文的 correction_id；
        provenance='manual' 时必须有明确 operator；
        provenance='legacy_unverified' 仅用于迁移历史补丁，不可自动激活。
        """
        if provenance not in ('verified', 'manual', 'legacy_unverified'):
            raise ValueError('非法规则来源: %s' % provenance)
        if provenance == 'manual' and not operator:
            raise ValueError('人工规则必须提供操作者')
        ts = time.time() if now is None else float(now)
        batch_id = 'rb_' + uuid.uuid4().hex[:12]
        accepted = []

        with self.store.atomic():
            c = self.store.conn
            # 查找当前最新已应用批次作为 previous_batch
            prev = c.execute(
                "SELECT id FROM rule_batch WHERE state = 'applied' ORDER BY approved_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
            prev_id = prev['id'] if prev else None
            c.execute(
                "INSERT INTO rule_batch (id, previous_batch, state, operator, created_at) "
                "VALUES (?, ?, 'candidate', ?, ?)",
                (batch_id, prev_id, str(operator or ''), ts),
            )
            seen_keys = set()
            for item in (items or [])[:10]:
                body = str(item.get('rule') or item.get('body') or '').strip()
                ok, _ = validate_rule_body(body)
                if not ok:
                    continue
                rkey = rule_key_of(body)
                if rkey in seen_keys:
                    continue
                cor_id = str(item.get('correction_id') or '').strip()
                quote = str(item.get('evidence') or item.get('quote') or '').strip()
                if provenance == 'verified':
                    if not cor_id or len(quote) < 4:
                        continue
                    crow = c.execute(
                        'SELECT evidence FROM correction WHERE id = ?', (cor_id,)
                    ).fetchone()
                    if not crow or quote not in str(crow['evidence'] or ''):
                        continue
                # 计算同 scope + rule_key 的下一个版本号
                max_rev = c.execute(
                    'SELECT MAX(revision) AS m FROM rule_revision WHERE scope = ? AND rule_key = ?',
                    (scope, rkey),
                ).fetchone()
                next_rev = (int(max_rev['m']) + 1) if (max_rev and max_rev['m'] is not None) else 1
                cur = c.execute(
                    'INSERT INTO rule_revision '
                    "(rule_key, revision, batch_id, scope, body, why, provenance, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'candidate', ?)",
                    (rkey, next_rev, batch_id, scope, body,
                     str(item.get('why') or '')[:120], provenance, ts),
                )
                rid = int(cur.lastrowid)
                if cor_id and quote:
                    c.execute(
                        'INSERT OR IGNORE INTO rule_evidence (rule_id, correction_id, quote) VALUES (?, ?, ?)',
                        (rid, cor_id, quote[:200]),
                    )
                seen_keys.add(rkey)
                accepted.append(rid)

            if not accepted:
                c.execute('DELETE FROM rule_batch WHERE id = ?', (batch_id,))
                return {'batch_id': '', 'rule_ids': []}

        return {'batch_id': batch_id, 'rule_ids': accepted}

    def apply_batch(self, batch_id, approved_by='owner', now=None):
        """原子批准并应用整个规则批次：同 scope+rule_key 的旧 active 自动 retired 并记录 previous_id。"""
        if not batch_id or not approved_by:
            return False
        ts = time.time() if now is None else float(now)
        with self.store.atomic():
            c = self.store.conn
            brow = c.execute('SELECT state FROM rule_batch WHERE id = ?', (batch_id,)).fetchone()
            if not brow or brow['state'] != 'candidate':
                return False
            revs = c.execute(
                "SELECT id, scope, rule_key FROM rule_revision WHERE batch_id = ? AND status = 'candidate'",
                (batch_id,),
            ).fetchall()
            if not revs:
                return False
            for rev in revs:
                old = c.execute(
                    "SELECT id FROM rule_revision WHERE scope = ? AND rule_key = ? AND status = 'active'",
                    (rev['scope'], rev['rule_key']),
                ).fetchone()
                old_id = int(old['id']) if old else None
                if old_id is not None:
                    c.execute(
                        "UPDATE rule_revision SET status = 'retired' WHERE id = ?",
                        (old_id,),
                    )
                c.execute(
                    "UPDATE rule_revision SET status = 'active', previous_id = ?, approved_by = ? "
                    'WHERE id = ?',
                    (old_id, str(approved_by), rev['id']),
                )
            c.execute(
                "UPDATE rule_batch SET state = 'applied', operator = ?, approved_at = ? WHERE id = ?",
                (str(approved_by), ts, batch_id),
            )
        return True

    def revert_batch(self, batch_id=None, operator='owner'):
        """原子回滚指定（或最新已应用）规则批次：撤销本批规则，并恢复其 previous_id。"""
        with self.store.atomic():
            c = self.store.conn
            if not batch_id:
                row = c.execute(
                    "SELECT id FROM rule_batch WHERE state = 'applied' ORDER BY approved_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
                if not row:
                    return False
                batch_id = row['id']
            brow = c.execute('SELECT state FROM rule_batch WHERE id = ?', (batch_id,)).fetchone()
            if not brow or brow['state'] != 'applied':
                return False
            revs = c.execute(
                'SELECT id, scope, rule_key, previous_id FROM rule_revision WHERE batch_id = ?',
                (batch_id,),
            ).fetchall()
            for rev in revs:
                c.execute(
                    "UPDATE rule_revision SET status = 'reverted' WHERE id = ?",
                    (rev['id'],),
                )
                prev_id = rev['previous_id']
                if prev_id is not None:
                    # 仅当该 scope+rule_key 没有更新的 active 规则时恢复旧版本
                    exists = c.execute(
                        "SELECT 1 FROM rule_revision WHERE scope = ? AND rule_key = ? AND status = 'active'",
                        (rev['scope'], rev['rule_key']),
                    ).fetchone()
                    if not exists:
                        c.execute(
                            "UPDATE rule_revision SET status = 'active' WHERE id = ?",
                            (int(prev_id),),
                        )
            c.execute(
                "UPDATE rule_batch SET state = 'reverted', operator = ? WHERE id = ?",
                (str(operator or ''), batch_id),
            )
        return True

    def active_rules(self, scope='global'):
        """返回当前生效规则列表（支持 global 或 global + 指定群）。"""
        scopes = ['global']
        if scope and scope != 'global':
            scopes.append(str(scope))
        placeholders = ','.join('?' for _ in scopes)
        with self.store.lock:
            rows = self.store.conn.execute(
                'SELECT id, rule_key, revision, batch_id, scope, body, why, provenance, approved_by '
                'FROM rule_revision '
                "WHERE status = 'active' AND scope IN (" + placeholders + ') '
                'ORDER BY id ASC',
                scopes,
            ).fetchall()
        return [dict(r) for r in rows]

    def patch_text(self, scope='global'):
        rules = self.active_rules(scope=scope)
        if not rules:
            return ''
        return '\n'.join('- ' + r['body'] for r in rules)
