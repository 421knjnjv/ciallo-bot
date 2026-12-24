# -*- coding: utf-8 -*-
"""学习资格与授权范围：宿主颁发的不可变权限契约（默认拒绝）。

权限位：
  1  ARCHIVE    允许保存原文或批准的脱敏表示
  2  RECALL     允许在授权会话内检索
  4  FACT       允许摘要和事实提取
  8  LEX        允许黑话、表达、称呼候选观察
  16 CORRECTION 允许成为主人纠错证据
"""
from dataclasses import dataclass
import re
import uuid

from core.policy import (
    is_blocked, is_handled, is_injection, is_sensitive, sensitive_text,
)

PERM_NONE = 0
PERM_ARCHIVE = 1
PERM_RECALL = 2
PERM_FACT = 4
PERM_LEX = 8
PERM_CORRECTION = 16
PERM_ALL = PERM_ARCHIVE | PERM_RECALL | PERM_FACT | PERM_LEX | PERM_CORRECTION

# 安全状态标志位（记录已通过或触发的检查状态）
FLAG_SAFETY_CHECKED = 1
FLAG_GUARD_CHECKED = 2
FLAG_HAS_MEDIA = 4
FLAG_MEDIA_INJECTION = 8
FLAG_LEGACY_UNKNOWN = 16
FLAG_BLOCKED = 32
FLAG_INJECTION = 64
FLAG_SENSITIVE = 128

POLICY_VERSION = 1

_UID_RE = re.compile(r'^[1-9][0-9]*$')


def normalize_uid(uid):
    """规范化十进制正整数 UID；不合法返回空串。"""
    if isinstance(uid, bool) or uid is None:
        return ''
    text = str(uid).strip()
    return text if _UID_RE.match(text) else ''


def normalize_scope(kind, key):
    """规范化会话范围 (k, s)；不合法返回 ('', '')。"""
    k = str(kind or '').strip().lower()
    if k not in ('group', 'private'):
        return '', ''
    s = str(key if key is not None else '').strip()
    if not s:
        return '', ''
    return k, s


@dataclass(frozen=True)
class SourcePermit:
    event_key: str
    session_kind: str
    session_key: str
    actor_uid: str
    source_type: str
    policy_version: int
    safety_flags: int
    mask: int

    def allows(self, bit):
        return bool(self.mask & int(bit))


@dataclass(frozen=True)
class ReadScope:
    kind: str
    key: str
    actor_uid: str = ''
    purpose: str = 'chat'
    acl_revision: int = 0

    def valid(self):
        k, s = normalize_scope(self.kind, self.key)
        return bool(k and s)


def _has_media(payload):
    if not isinstance(payload, dict):
        return False
    if payload.get('images') or payload.get('forwards') or payload.get('media'):
        return True
    if payload.get('_media_injection') or payload.get('_has_media'):
        return True
    raw = payload.get('raw_message') or ''
    if isinstance(raw, str) and ('[CQ:image' in raw or '[CQ:forward' in raw or '[CQ:mface' in raw):
        return True
    return False


def evaluate_permit(payload, *, role='user', owner_uid='', require_checks=False,
                    policy_version=POLICY_VERSION):
    """根据入站消息 payload 生成不可变 SourcePermit（默认拒绝策略）。

    require_checks=True 时，要求 payload 显式标记前置 safety/guard 检查完成；
    缺省（False）兼容单测与历史入口，但一旦命中 blocked/handled/sensitive/injection/媒体，
    一律拒绝学习权限。
    """
    payload = payload if isinstance(payload, dict) else {}
    k, s = normalize_scope(
        payload.get('kind'),
        payload.get('group_id') if payload.get('kind') == 'group' else payload.get('user_id'),
    )
    uid = normalize_uid(payload.get('user_id'))
    owner = normalize_uid(owner_uid)
    raw_msg_id = payload.get('message_id')
    if raw_msg_id is not None and str(raw_msg_id).strip():
        event_key = 'ob:%s:%s:%s' % (k or 'x', s or 'x', str(raw_msg_id).strip())
    else:
        event_key = 'ev:%s' % uuid.uuid4().hex[:16]

    text = str(payload.get('text') or '')
    flags = 0
    if payload.get('_safety_checked'):
        flags |= FLAG_SAFETY_CHECKED
    if payload.get('_guard_checked'):
        flags |= FLAG_GUARD_CHECKED

    has_media = _has_media(payload)
    if has_media:
        flags |= FLAG_HAS_MEDIA
    if payload.get('_media_injection'):
        flags |= FLAG_MEDIA_INJECTION

    blocked = is_blocked(payload) or is_handled(payload)
    inj = is_injection(payload) or bool(payload.get('_media_injection'))
    sens = is_sensitive(payload) or sensitive_text(text)

    if blocked:
        flags |= FLAG_BLOCKED
    if inj:
        flags |= FLAG_INJECTION
    if sens:
        flags |= FLAG_SENSITIVE

    # 1. 明确阻断 / 敏感 / 注入 / 管理命令：全权限拒绝
    if blocked or inj or sens or not k or not s:
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='denied', policy_version=policy_version,
            safety_flags=flags, mask=PERM_NONE,
        )

    # 2. 强制要求前置检查完成时，未检查一律拒绝学习
    if require_checks and not ((flags & FLAG_SAFETY_CHECKED) and (flags & FLAG_GUARD_CHECKED)):
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='unchecked', policy_version=policy_version,
            safety_flags=flags, mask=PERM_NONE,
        )

    # 3. 机器人自身回复：仅归档与历史上下文，绝不参与自动学习
    if role == 'assistant':
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='assistant', policy_version=policy_version,
            safety_flags=flags, mask=PERM_ARCHIVE | PERM_RECALL,
        )

    # 4. 含图片/合并转发/外部资料：首版保守，仅允许归档占位和当前历史，禁止长期自动学习
    if has_media:
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='media', policy_version=policy_version,
            safety_flags=flags, mask=PERM_ARCHIVE | PERM_RECALL,
        )

    # 5. 合格群聊普通用户文本
    if k == 'group':
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='group_user', policy_version=policy_version,
            safety_flags=flags, mask=PERM_ARCHIVE | PERM_RECALL | PERM_FACT | PERM_LEX,
        )

    # 6. 合格主人私聊文本
    if k == 'private' and owner and uid == owner:
        return SourcePermit(
            event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
            source_type='owner_private', policy_version=policy_version,
            safety_flags=flags, mask=PERM_ARCHIVE | PERM_RECALL | PERM_FACT | PERM_CORRECTION,
        )

    # 7. 非主人私聊：默认只归档与同会话检索，不自动学习
    return SourcePermit(
        event_key=event_key, session_kind=k, session_key=s, actor_uid=uid,
        source_type='private_user', policy_version=policy_version,
        safety_flags=flags, mask=PERM_ARCHIVE | PERM_RECALL,
    )


def legacy_unknown_permit(kind, key, entry_id, actor_uid=''):
    """历史存量原文的默认资格：未知来源，默认禁学禁检（需经离线安全扫描后再放开 RECALL）。"""
    k, s = normalize_scope(kind, key)
    return SourcePermit(
        event_key='legacy:%s:%s:%s' % (k or 'x', s or 'x', entry_id),
        session_kind=k,
        session_key=s,
        actor_uid=normalize_uid(actor_uid),
        source_type='legacy_unknown',
        policy_version=POLICY_VERSION,
        safety_flags=FLAG_LEGACY_UNKNOWN,
        mask=PERM_ARCHIVE,
    )
