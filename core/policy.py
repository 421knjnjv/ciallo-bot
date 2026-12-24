# -*- coding: utf-8 -*-
"""入站消息状态契约：所有消费方统一通过这里判断是否处理。

payload 字段约定（保持向后兼容，只新增可选字段）：
  blocked:     True 表示被黑名单/内容安全/注入拦截，不得回复、学习、归档或调模型/工具。
  blocked_by:  拦截来源（blacklist / safety / observer），仅用于审计，可缺省。
  handled:     True 表示已被命令或表情等插件消费，不再走普通回复/学习/归档。
  injection:   True 表示命中弱注入特征（未必拦截，persona 会按提示忽略指令）。
"""
import logging

logger = logging.getLogger('ciallo.policy')


def is_blocked(payload):
    return isinstance(payload, dict) and bool(payload.get('blocked'))


def is_handled(payload):
    return isinstance(payload, dict) and bool(payload.get('handled'))


def is_consumed(payload):
    return is_blocked(payload) or is_handled(payload)


def is_injection(payload):
    return isinstance(payload, dict) and bool(payload.get('injection'))


def is_sensitive(payload):
    return isinstance(payload, dict) and bool(payload.get('sensitive'))


MANAGEMENT_COMMANDS = (
    '/令牌', '/dsh', '/agent', '/拉黑', '/解黑', '/群聊', '/成长', '/人设', '/撤销人设',
)


def sensitive_text(text):
    """管理/授权命令：无论插件是否已加载，都不进归档/学习/日志正文。"""
    body = str(text or '').strip()
    if not body.startswith('/'):
        return False
    trigger = body.split(None, 1)[0]
    return trigger in MANAGEMENT_COMMANDS


def ineligible_for_learning(payload):
    """被拦截、已被消费、标记敏感或命中注入特征的消息不参与学习/观察。"""
    return is_consumed(payload) or is_sensitive(payload) or is_injection(payload)


def mark_blocked(payload, reason=''):
    if not isinstance(payload, dict):
        return payload
    payload['blocked'] = True
    if reason and not payload.get('blocked_by'):
        payload['blocked_by'] = reason
    return payload


def mark_handled(payload):
    if isinstance(payload, dict):
        payload['handled'] = True
    return payload


def mark_sensitive(payload):
    """管理命令/授权参数在解析入口标记敏感：不进归档、不学习、不写日志正文。"""
    if isinstance(payload, dict):
        payload['sensitive'] = True
    return payload


def owner_id(ctx):
    try:
        value = ctx.config.get('commands.owner') or ctx.config.get('persona.owner') or 0
        return int(value)
    except (AttributeError, TypeError, ValueError):
        return 0


def trusted_actor(ctx, payload):
    """高权限操作的可信主体：主人私聊、明确身份、无外部引用资料。

    身份缺失、群消息、被拦截/注入标记、带转发/引用素材的消息一律返回 None。
    """
    payload = payload if isinstance(payload, dict) else {}
    if is_blocked(payload) or is_injection(payload):
        return None
    if payload.get('kind') != 'private':
        return None
    owner = owner_id(ctx)
    if not owner:
        return None
    try:
        uid = int(payload.get('user_id') or 0)
    except (TypeError, ValueError):
        return None
    if uid != owner:
        return None
    # 外部引用资料（转发、图片/附件、被回复消息、外部素材）不能触发管理操作。
    if payload.get('forwards') or payload.get('forward') or payload.get('reply_to') \
            or payload.get('images') or payload.get('image_meta') \
            or payload.get('attachments') or payload.get('_has_media_material') \
            or payload.get('external_material') or payload.get('reply_message_id'):
        return None
    return {'trusted': True, 'kind': 'private', 'user_id': owner,
            'source': str(payload.get('source') or 'command')}


def is_trusted_actor(ctx, actor):
    if not isinstance(actor, dict) or not actor.get('trusted'):
        return False
    if actor.get('kind') != 'private':
        return False
    owner = owner_id(ctx)
    try:
        uid = int(actor.get('user_id') or 0)
    except (TypeError, ValueError):
        return False
    return bool(owner) and uid == owner


def outbound_check(ctx, payload, text):
    """发送前统一安全检查。返回 (是否允许发送, 命中词)。

    safety 服务不存在（未启用/未加载）时放行；命中时由 safety 记录拦截审计，
    调用方必须在调用底层 sender 之前检查本结果，命中则不得发送。
    """
    safety = ctx.get('safety') if hasattr(ctx, 'get') else None
    if safety is None:
        return True, []
    try:
        ok, hits = safety.check_out(text)
    except Exception as error:
        logger.error('出站安全检查异常，拒绝发送: %s', type(error).__name__)
        return False, []
    if not ok:
        reporter = getattr(safety, 'report_blocked_out', None)
        if reporter is not None:
            try:
                reporter(payload if isinstance(payload, dict) else {}, text, hits)
            except Exception:
                logger.debug('记录出站拦截审计失败', exc_info=True)
    return ok, hits


def group_mode_allows(ctl, gid, mention=False):
    """统一解释群控模式：返回 (是否放行, 模式)。observe=off，mention 仅点名放行。"""
    if ctl is None:
        return True, 'normal'
    fn = getattr(ctl, 'mode_allows', None)
    if callable(fn):
        try:
            return fn(gid, mention=mention)
        except TypeError:
            return fn(gid, mention)
    mode = ctl.mode(gid)
    if mode == 'off':
        return False, mode
    if mode == 'mention':
        return bool(mention), mode
    return True, mode


def quality_check(ctx, key, text):
    """质量守卫只读检查：返回 (是否放行, 原因)，不提交近期回复状态。"""
    quality = ctx.get('quality') if hasattr(ctx, 'get') else None
    if quality is None:
        return True, 'ok'
    return quality.guard(key, text)


def quality_commit(ctx, key, text):
    """仅在发送确认送达后提交质量近期状态（兼容无 commit 的测试替身）。"""
    quality = ctx.get('quality') if hasattr(ctx, 'get') else None
    commit = getattr(quality, 'commit', None)
    if callable(commit):
        try:
            commit(key, text)
        except Exception:
            logger.warning('质量状态提交失败', exc_info=True)
