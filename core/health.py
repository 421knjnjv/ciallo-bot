# -*- coding: utf-8 -*-
"""就绪/降级评估与诊断统计：区分必需入口与可选能力，损坏配置或关键入口失败不得报告完全就绪。

diagnostics() 只返回枚举、计数、耗时与脱敏后的原因，绝不包含配置值、密钥、
群号/QQ、消息正文或模型原文；它不改变 assess() 的就绪判定。
"""
import threading
import time

from . import delivery
from .redact import redact

_DIAG_STATE = threading.local()

# 关键入口插件：配置启用（或全量模式）时属于必需能力。
ESSENTIAL_PLUGINS = ('onebot', 'console')


def _plugin_view(instance):
    report = {'ready': True, 'degraded': False, 'reasons': []}
    fn = getattr(instance, 'readiness', None)
    if callable(fn):
        try:
            got = fn() or {}
            if isinstance(got, dict):
                report.update({
                    'ready': bool(got.get('ready', True)),
                    'degraded': bool(got.get('degraded', False)),
                    'reasons': [str(x) for x in (got.get('reasons') or []) if str(x)],
                })
                for key in ('listening', 'closed', 'enabled'):
                    if key in got:
                        report[key] = bool(got[key])
        except Exception as error:
            report['ready'] = False
            report['degraded'] = True
            report['reasons'] = ['状态检查失败（%s）' % type(error).__name__]
    return report


def _required_names(ctx):
    """依据配置判断哪些关键入口插件本应处于启用状态。"""
    enabled = []
    disabled = set()
    config = getattr(ctx, 'config', None)
    if config is not None and hasattr(config, 'get'):
        enabled = config.get('plugins.enabled') or []
        disabled = set(config.get('plugins.disabled') or [])
    if not isinstance(enabled, list):
        enabled = []
    required = set()
    for name in ESSENTIAL_PLUGINS:
        if name in disabled:
            continue
        if not enabled or name in enabled:
            required.add(name)
    return required


def assess(ctx, config_status=None, config_errors=None):
    """返回结构化就绪信息，不含任何配置值/密钥。"""
    reasons = []
    essential = {}
    optional = {}
    config = getattr(ctx, 'config', None)
    if config_status is None:
        config_status = getattr(config, 'status', 'ok') or 'ok'
    if config_errors is None:
        config_errors = getattr(config, 'errors', ()) or ()
    config_errors = tuple(config_errors)
    config_ok = config_status in ('ok', 'missing', 'unloaded')
    if not config_ok:
        reasons.extend(str(x) for x in (config_errors or ()) if str(x))
        if not reasons:
            reasons.append('配置加载异常（%s）' % config_status)

    required = _required_names(ctx)
    plugins = getattr(ctx, 'plugins', {}) or {}
    failures = getattr(ctx, 'load_failures', {}) or {}

    for name, instance in sorted(plugins.items()):
        view = _plugin_view(instance)
        if getattr(instance, 'essential', False) or name in ESSENTIAL_PLUGINS:
            essential[name] = view
        else:
            optional[name] = view

    for name in sorted(required):
        if name not in essential:
            reason = failures.get(name) or '未加载'
            essential[name] = {'ready': False, 'degraded': True,
                               'reasons': ['关键入口 %s 不可用（%s）' % (name, reason)]}

    degraded = False
    for name in sorted(required):
        view = essential.get(name)
        if view is None:
            essential[name] = {'ready': False, 'degraded': True,
                               'reasons': ['关键入口 %s 不可用（未加载）' % name]}
        elif not view['ready']:
            degraded = True
            reasons.extend(view['reasons'] or ['关键入口 %s 未就绪' % name])
        elif view['degraded']:
            degraded = True
            reasons.extend(view['reasons'] or ['关键入口 %s 降级' % name])

    for name, view in sorted(optional.items()):
        if not view['ready'] or view['degraded']:
            degraded = True
            for reason in view['reasons'] or []:
                reasons.append('%s: %s' % (name, reason))
    for name in sorted(failures):
        if name in essential or name in plugins:
            continue
        if name in required:
            continue
        degraded = True
        reasons.append('插件 %s 加载失败（%s）' % (name, failures[name]))

    app = ctx.get('app')
    service = ctx.get('persona_card')
    persona_error = getattr(app, 'persona_error', None)
    if persona_error:
        reasons.append(persona_error)
    essential_ok = config_ok and not persona_error and all(v['ready'] for v in essential.values())
    state = 'READY' if (essential_ok and not degraded and config_ok) else 'DEGRADED'
    return {
        'state': state,
        'ready': bool(essential_ok),
        'fully_ready': bool(state == 'READY'),
        'degraded': state == 'DEGRADED',
        'reasons': reasons,
        'persona': service.card.status() if service else
                   {'status': 'rejected' if persona_error else 'unloaded', 'error': persona_error},
        'essential': essential,
        'optional': optional,
        'config': {'status': config_status, 'ok': config_ok, 'errors': list(config_errors or [])},
    }


def summary(ctx, config_status=None, config_errors=None):
    """控制台/健康接口使用的精简摘要（仅状态与原因）。"""
    info = assess(ctx, config_status=config_status, config_errors=config_errors)
    return {
        'state': info['state'],
        'ready': info['ready'],
        'fully_ready': info['fully_ready'],
        'degraded': info['degraded'],
        'reasons': info['reasons'],
        'persona': {key: value for key, value in info['persona'].items() if key != 'name'},
    }


# ---------------------------------------------------------------- 诊断统计
def _issue(issues, component, level, reason):
    text = redact(str(reason or ''))[:200]
    if text:
        issues.append({'component': component, 'level': level, 'reason': text})


def _status(issues, component):
    levels = [item['level'] for item in issues if item['component'] == component]
    if 'error' in levels:
        return 'error'
    if 'warn' in levels:
        return 'warn'
    return 'ok'


def _entry_diag(ctx, issues):
    from . import loader as loader_mod
    plugins = getattr(ctx, 'plugins', {}) or {}
    failures = dict(getattr(ctx, 'load_failures', {}) or {})
    app = ctx.get('app') if hasattr(ctx, 'get') else None
    config = getattr(ctx, 'config', None)
    enabled = []
    disabled = []
    if config is not None and hasattr(config, 'get'):
        enabled = [str(x) for x in (config.get('plugins.enabled') or [])]
        disabled = [str(x) for x in (config.get('plugins.disabled') or [])]
    root = None
    if app is not None and hasattr(app, 'plugins_root'):
        try:
            root = app.plugins_root()
        except Exception:
            root = None
    discovered = []
    if root:
        try:
            discovered = list(loader_mod.discover(root))
        except Exception:
            discovered = []
    required = sorted(_required_names(ctx))
    loaded = sorted(plugins)
    failed = sorted(failures)
    entry = {
        'lifecycle': getattr(app, 'state', '') or '',
        'ready': bool(getattr(app, 'ready', False)) if app is not None else None,
        'plugins': {
            'discovered': len(discovered),
            'loaded': loaded,
            'loaded_count': len(loaded),
            'disabled': sorted(disabled),
            'failed': {name: redact(str(reason))[:120] for name, reason in sorted(failures.items())},
            'required': required,
            'missing_required': [name for name in required if name not in plugins],
        },
        'onebot': None,
        'console': None,
    }
    for name in ('onebot', 'console'):
        instance = plugins.get(name)
        if instance is None:
            continue
        view = _plugin_view(instance)
        view['reasons'] = [redact(str(x))[:120] for x in view['reasons']]
        # 仅 OneBot 有非聚合的 diagnostics()；控制台的 diagnostics() 本身调用本聚合器，
        # 这里绝不回调它，避免自递归（enabled/listening 已由 readiness() 提供）。
        if name == 'onebot' and hasattr(instance, 'diagnostics'):
            try:
                extra = instance.diagnostics() or {}
                if isinstance(extra, dict):
                    view['diagnostics'] = {
                        'listening': bool(extra.get('listening', view.get('listening', False))),
                        'enabled': bool(extra.get('receive_enabled', view.get('enabled', True))),
                    }
                    if isinstance(extra.get('stats'), dict):
                        view['stats'] = {str(k): int(v) for k, v in extra['stats'].items()
                                         if isinstance(v, (int, float))}
            except Exception as error:
                view['diagnostics_error'] = type(error).__name__
        entry[name] = view
        if name in required and (not view.get('ready') or view.get('degraded')):
            for reason in view.get('reasons') or ['关键入口 %s 未就绪' % name]:
                _issue(issues, 'entry', 'error', '%s: %s' % (name, reason))
    for name in required:
        if name not in plugins:
            reason = failures.get(name) or '未加载'
            entry['plugins'].setdefault('missing_reasons', {})[name] = redact(str(reason))[:120]
            _issue(issues, 'entry', 'error', '关键入口 %s 不可用（%s）' % (name, reason))
    for name, reason in sorted(failures.items()):
        if name in required:
            continue
        _issue(issues, 'entry', 'warn', '插件 %s 加载失败（%s）' % (name, reason))
    return entry


def _queue_diag(ctx, issues):
    out = {'lanes': {}, 'gates': {}, 'timers': {}, 'persona': None}
    tasks = getattr(ctx, 'tasks', None)
    if tasks is not None and hasattr(tasks, 'snapshot'):
        try:
            snap = tasks.snapshot() or {}
        except Exception as error:
            _issue(issues, 'queue', 'error', '任务队列状态读取失败（%s）' % type(error).__name__)
            snap = {}
        for name in ('short', 'model', 'io'):
            info = snap.get(name)
            if not isinstance(info, dict):
                continue
            lane = {
                'active': int(info.get('active', 0) or 0),
                'queued': int(info.get('queued', 0) or 0),
                'max_queue': int(info.get('max_queue', 0) or 0),
                'workers': int(info.get('workers', 0) or 0),
                'submitted': int(info.get('submitted', 0) or 0),
                'completed': int(info.get('completed', 0) or 0),
                'failed': int(info.get('failed', 0) or 0),
                'dropped': int(info.get('dropped', 0) or 0),
                'rejected_full': int(info.get('rejected_full', 0) or 0),
                'active_peak': int(info.get('active_peak', 0) or 0),
            }
            out['lanes'][name] = lane
            dropped = lane['dropped'] + lane['rejected_full']
            if dropped > 0:
                _issue(issues, 'queue', 'warn',
                       '队列 %s 丢弃/拒绝 %d 次（满=%d）' % (name, dropped, lane['rejected_full']))
            if lane['failed'] > 0:
                _issue(issues, 'queue', 'warn', '队列 %s 执行失败 %d 次' % (name, lane['failed']))
            if lane['max_queue'] and lane['queued'] >= max(1, int(lane['max_queue'] * 0.8)):
                _issue(issues, 'queue', 'warn',
                       '队列 %s 积压 %d/%d' % (name, lane['queued'], lane['max_queue']))
        for key in ('model_gate', 'io_gate', 'short_gate'):
            gate = snap.get(key)
            if not isinstance(gate, dict):
                continue
            view = {
                'active': int(gate.get('active', 0) or 0),
                'limit': int(gate.get('limit', 0) or 0),
                'background_active': int(gate.get('background_active', 0) or 0),
                'background_limit': int(gate.get('background_limit', 0) or 0),
                'acquired': int(gate.get('acquired', 0) or 0),
                'released': int(gate.get('released', 0) or 0),
                'rejected': int(gate.get('rejected', 0) or 0),
                'background_rejected': int(gate.get('background_rejected', 0) or 0),
                'active_peak': int(gate.get('active_peak', 0) or 0),
            }
            out['gates'][key] = view
            if view['rejected'] > 0:
                _issue(issues, 'queue', 'warn',
                       '模型/IO 并发闸门 %s 忙拒 %d 次' % (key, view['rejected']))
        timers = snap.get('timers')
        if isinstance(timers, dict):
            out['timers'] = {
                'pending': int(timers.get('pending', 0) or 0),
                'max': int(timers.get('max', 0) or 0),
                'active': int(timers.get('active', 0) or 0),
                'fired': int(timers.get('fired', 0) or 0),
                'dropped': int(timers.get('dropped', 0) or 0),
                'retry_rejected': int(timers.get('retry_rejected', 0) or 0),
                'dispatch_rejected': int(timers.get('dispatch_rejected', 0) or 0),
            }
            if out['timers']['dropped'] or out['timers']['retry_rejected']:
                _issue(issues, 'queue', 'warn',
                       '延迟任务丢弃 %d 次，重试被拒 %d 次'
                       % (out['timers']['dropped'], out['timers']['retry_rejected']))
    persona = (getattr(ctx, 'plugins', {}) or {}).get('persona')
    if persona is not None and hasattr(persona, 'diagnostics'):
        try:
            info = persona.diagnostics() or {}
            stats = info.get('stats') if isinstance(info, dict) else {}
            out['persona'] = {
                'enabled': bool(info.get('enabled', False)),
                'active_sessions': int(info.get('active_sessions', 0) or 0),
                'pending_sessions': int(info.get('pending_sessions', 0) or 0),
                'pending_items': int(info.get('pending_items', 0) or 0),
                'stats': {
                    'received': int((stats or {}).get('received', 0) or 0),
                    'batched': int((stats or {}).get('batched', 0) or 0),
                    'replied': int((stats or {}).get('replied', 0) or 0),
                    'dropped': int((stats or {}).get('dropped', 0) or 0),
                    'reasons': dict((stats or {}).get('reasons') or {}),
                },
                'timers': dict(info.get('timers') or {}),
            }
            timers = out['persona']['timers']
            if int(timers.get('dropped', 0) or 0) or int(timers.get('deferred', 0) or 0):
                _issue(issues, 'queue', 'warn',
                       '延迟回复降级 %d 次（丢弃 %d，重试耗尽 %d）'
                       % (int(timers.get('deferred', 0) or 0),
                          int(timers.get('dropped', 0) or 0),
                          int(timers.get('retry_exhausted', 0) or 0)))
        except Exception as error:
            out['persona'] = {'error': type(error).__name__}
            _issue(issues, 'queue', 'warn', '人格消息队列状态读取失败（%s）' % type(error).__name__)
    return out


def _model_diag(ctx, issues):
    meter = getattr(ctx, 'meter', None)
    out = {'requests': 0, 'ok': 0, 'failed': 0, 'timeouts': 0, 'busy': 0,
           'degraded': 0, 'limited': 0, 'retries': 0, 'retry_rate': 0.0,
           'unknown_usage': 0, 'unknown_usage_ratio': 0.0,
           'prompt_tokens': 0, 'completion_tokens': 0, 'cached_tokens': 0,
           'latency_ms': {'p50': 0, 'p95': 0, 'avg': 0},
           'failure_rate': 0.0, 'by_kind': {}}
    if meter is None or not hasattr(meter, 'snapshot'):
        return out
    try:
        snap = meter.snapshot() or {}
    except Exception as error:
        _issue(issues, 'model', 'error', '模型计量状态读取失败（%s）' % type(error).__name__)
        return out
    requests = int(snap.get('requests', 0) or 0)
    failed = int(snap.get('failed', 0) or 0)
    timeouts = int(snap.get('timeouts', 0) or 0)
    busy = int(snap.get('busy', 0) or 0)
    ok = int(snap.get('ok', 0) or 0)
    unknown = int(snap.get('unknown_usage', 0) or 0)
    latency = snap.get('latency_ms') if isinstance(snap.get('latency_ms'), dict) else {}
    by_kind = {}
    for kind, bucket in sorted((snap.get('by_kind') or {}).items()):
        if not isinstance(bucket, dict):
            continue
        k_req = int(bucket.get('requests', 0) or 0)
        k_failed = int(bucket.get('failed', 0) or 0)
        k_timeouts = int(bucket.get('timeouts', 0) or 0)
        k_busy = int(bucket.get('busy', 0) or 0)
        k_lat = bucket.get('latency_ms') if isinstance(bucket.get('latency_ms'), dict) else {}
        by_kind[str(kind)] = {
            'requests': k_req,
            'ok': int(bucket.get('ok', 0) or 0),
            'failed': k_failed,
            'timeouts': k_timeouts,
            'busy': k_busy,
            'failure_rate': round((k_failed + k_timeouts + k_busy) / float(k_req), 4) if k_req else 0.0,
            'unknown_usage': int(bucket.get('unknown_usage', 0) or 0),
            'prompt_tokens': int(bucket.get('prompt_tokens', 0) or 0),
            'completion_tokens': int(bucket.get('completion_tokens', 0) or 0),
            'latency_ms': {'p50': k_lat.get('p50', 0), 'p95': k_lat.get('p95', 0),
                           'avg': k_lat.get('avg', 0)},
        }
        if k_failed or k_timeouts or k_busy:
            _issue(issues, 'model', 'warn',
                   '模型调用 %s 失败 %d / 超时 %d / 忙 %d（共 %d 次）'
                   % (kind, k_failed, k_timeouts, k_busy, k_req))
    out.update({
        'requests': requests,
        'ok': ok,
        'failed': failed,
        'timeouts': timeouts,
        'busy': busy,
        'degraded': int(snap.get('degraded', 0) or 0),
        'limited': int(snap.get('limited', 0) or 0),
        'retries': int(snap.get('retry_requests', 0) or 0),
        'retry_rate': float(snap.get('retry_rate', 0.0) or 0.0),
        'unknown_usage': unknown,
        'unknown_usage_ratio': round(unknown / float(requests), 4) if requests else 0.0,
        'prompt_tokens': int(snap.get('prompt_tokens', 0) or 0),
        'completion_tokens': int(snap.get('completion_tokens', 0) or 0),
        'cached_tokens': int(snap.get('cached_tokens', 0) or 0),
        'latency_ms': {'p50': latency.get('p50', 0), 'p95': latency.get('p95', 0),
                       'avg': latency.get('avg', 0)},
        'failure_rate': round((failed + timeouts + busy) / float(requests), 4) if requests else 0.0,
        'by_kind': by_kind,
    })
    if failed or timeouts or busy:
        _issue(issues, 'model', 'warn',
               '模型调用失败 %d / 超时 %d / 忙 %d（共 %d 次）'
               % (failed, timeouts, busy, requests))
    return out


def _storage_diag(ctx, issues):
    service = ctx.get('memory') if hasattr(ctx, 'get') else None
    out = {'backend': 'none', 'write_mode': '', 'writer': 'none', 'read_only': False,
           'total': 0, 'pending': 0, 'journal_pending': 0, 'digest_failed': {},
           'last_digest_error': '', 'last_digest_at': 0, 'last_digest_success_at': 0}
    if service is None:
        return out
    backend = str(getattr(service, 'backend', 'json'))
    read_only = bool(getattr(service, 'read_only', False))
    conf = getattr(service, 'cfg', None) or {}
    write_mode = str(conf.get('write_mode') or 'auto').lower() if isinstance(conf, dict) else 'auto'
    if write_mode not in ('auto', 'readonly', 'exclusive'):
        write_mode = 'auto'
    last_at = 0.0
    last_ok = 0.0
    for item in (getattr(service, 'last_digest', None) or {}).values():
        if not isinstance(item, dict):
            continue
        at = float(item.get('at') or 0)
        last_at = max(last_at, at)
        if item.get('ok'):
            last_ok = max(last_ok, at)
    out.update({
        'backend': backend,
        'write_mode': write_mode,
        'writer': 'readonly' if read_only else 'writer',
        'read_only': read_only,
        'last_digest_at': int(last_at),
        'last_digest_success_at': int(last_ok),
    })
    store = getattr(service, 'store', None)
    if backend == 'sqlite' and store is not None:
        try:
            counts = store.counts()
            out['total'] = int(sum(int(v.get('n', 0) or 0) for v in (counts or {}).values()))
        except Exception as error:
            _issue(issues, 'storage', 'error', '记忆库读取失败（%s）' % type(error).__name__)
        try:
            pending = store.pending_batches(min_batch=1)
            out['pending'] = len(pending or [])
        except Exception as error:
            _issue(issues, 'storage', 'error', '待整理统计读取失败（%s）' % type(error).__name__)
        try:
            out['journal_pending'] = len(store.pending_journals() or [])
        except Exception as error:
            _issue(issues, 'storage', 'warn', '归档补偿队列读取失败（%s）' % type(error).__name__)
        try:
            failures = store.digest_failures() or {}
            out['digest_failed'] = {str(k): int(v) for k, v in failures.items()}
        except Exception as error:
            _issue(issues, 'storage', 'warn', '整理失败统计读取失败（%s）' % type(error).__name__)
        try:
            error_text = store._meta('last_digest_error') or ''
        except Exception:
            error_text = ''
        if error_text:
            out['last_digest_error'] = redact(str(error_text))[:120]
    elif backend != 'sqlite':
        try:
            data = getattr(service, 'data', {}) or {}
            out['total'] = sum(len(v or {}) for bucket in ('private', 'groups')
                               for v in (data.get(bucket) or {}).values())
        except Exception:
            out['total'] = 0
    if out['journal_pending']:
        _issue(issues, 'storage', 'warn', '归档待补偿 %d 条' % out['journal_pending'])
    if out['digest_failed']:
        parts = ['%s %d 条' % (k, v) for k, v in sorted(out['digest_failed'].items())]
        _issue(issues, 'storage', 'warn', '记忆整理失败待重试：' + '，'.join(parts))
    if out['last_digest_error']:
        _issue(issues, 'storage', 'warn', '最近一次记忆整理失败：%s' % out['last_digest_error'])
    return out


def _send_diag(ctx, issues):
    raw = delivery.stats(ctx)
    counts = raw.get('counts') if isinstance(raw.get('counts'), dict) else {}
    normalized = {status: int(counts.get(status, 0) or 0)
                  for status in delivery.STATUSES}
    total = int(raw.get('total', 0) or 0)
    out = {
        'total': total,
        'counts': normalized,
        'success_rate': round(normalized['confirmed'] / float(total), 4) if total else 0.0,
        'last_failure': raw.get('last_failure'),
        'last_success_at': int(raw.get('last_success_at', 0) or 0),
        'sender_available': False,
        'onebot': None,
    }
    try:
        out['sender_available'] = ctx.get('sender') is not None
    except Exception:
        out['sender_available'] = False
    plugins = getattr(ctx, 'plugins', {}) or {}
    onebot = plugins.get('onebot')
    if onebot is not None and hasattr(onebot, 'diagnostics'):
        try:
            info = onebot.diagnostics() or {}
            out['onebot'] = {
                'listening': bool(info.get('listening', False)),
                'receive_enabled': bool(info.get('receive_enabled', False)),
                'stats': {str(k): int(v) for k, v in (info.get('stats') or {}).items()
                          if isinstance(v, (int, float))},
            }
        except Exception as error:
            _issue(issues, 'send', 'warn', 'OneBot 发送状态读取失败（%s）' % type(error).__name__)
    if 'onebot' in plugins and not out['sender_available']:
        _issue(issues, 'send', 'error', 'OneBot 已加载但缺少 sender 服务')
    failed = normalized['rejected'] + normalized['unknown'] + normalized['queued']
    if failed > 0:
        last = out.get('last_failure') or {}
        detail = ''
        if isinstance(last, dict) and last.get('reason'):
            detail = '，最近原因=%s（%s）' % (str(last.get('reason'))[:60],
                                         str(last.get('action') or last.get('channel') or '')[:40])
        if normalized['confirmed'] == 0 and failed >= 3:
            _issue(issues, 'send', 'error', '发送持续失败：拒绝 %d / 未知 %d / 排队 %d%s'
                   % (normalized['rejected'], normalized['unknown'], normalized['queued'], detail))
        else:
            _issue(issues, 'send', 'warn', '发送未确认：拒绝 %d / 未知 %d / 排队 %d%s'
                   % (normalized['rejected'], normalized['unknown'], normalized['queued'], detail))
    return out


def _admin_diag(ctx, issues, config_status, config_errors):
    config = getattr(ctx, 'config', None)
    status = config_status or getattr(config, 'status', 'ok') or 'ok'
    errors = tuple(config_errors if config_errors is not None
                   else (getattr(config, 'errors', ()) or ()))
    out = {
        'config_status': status,
        'config_ok': status in ('ok', 'missing', 'unloaded'),
        'config_errors': [redact(str(x))[:160] for x in errors if str(x)],
        'config_version': int(getattr(config, 'version', 0) or 0),
        'recent_config_changes': [],
        'recent_denials': [],
    }
    console = (getattr(ctx, 'plugins', {}) or {}).get('console')
    if console is not None:
        changes = getattr(console, 'recent_config_changes', None)
        if changes is not None:
            try:
                out['recent_config_changes'] = list(changes)[-10:]
            except Exception:
                pass
        denials = getattr(console, 'recent_denials', None)
        if denials is not None:
            try:
                out['recent_denials'] = list(denials)[-10:]
            except Exception:
                pass
    if not out['config_ok']:
        _issue(issues, 'admin', 'error',
               '配置异常（%s）：%s' % (status, '; '.join(out['config_errors']) or '未知'))
    return out


def _usage_diag(ctx, issues):
    """用量统计状态：只读计数/保留策略/最近任务时间，不扫描全量记录、不含配置值。"""
    out = {'available': False, 'retention_days': 0, 'rows': 0, 'days': 0,
           'cached': False, 'last_prune_at': 0, 'last_daily_at': 0,
           'prune_failed': 0, 'daily_failed': 0, 'record_failed': 0}
    service = ctx.get('usage') if hasattr(ctx, 'get') else None
    if service is None:
        return out
    try:
        info = service.diagnostics() if hasattr(service, 'diagnostics') else {}
        if not isinstance(info, dict):
            info = {}
    except Exception as error:
        _issue(issues, 'usage', 'warn', '用量统计状态读取失败（%s）' % type(error).__name__)
        return out
    out.update({
        'available': True,
        'retention_days': int(info.get('retention_days', 0) or 0),
        'rows': int(info.get('rows', 0) or 0),
        'days': int(info.get('days', 0) or 0),
        'cached': bool(info.get('cached', False)),
        'last_prune_at': int(info.get('last_prune_at', 0) or 0),
        'last_daily_at': int(info.get('last_daily_at', 0) or 0),
        'prune_failed': int(info.get('prune_failed', 0) or 0),
        'daily_failed': int(info.get('daily_failed', 0) or 0),
        'record_failed': int(info.get('record_failed', 0) or 0),
    })
    failed = out['prune_failed'] + out['daily_failed'] + out['record_failed']
    if failed:
        _issue(issues, 'usage', 'warn',
               '用量统计写入/清理失败：记账 %d / 清理 %d / 日聚合 %d'
               % (out['record_failed'], out['prune_failed'], out['daily_failed']))
    return out


def diagnostics(ctx, config_status=None, config_errors=None):
    """统一诊断统计：入口、队列、模型、存储、发送、管理六类组件。"""
    if getattr(_DIAG_STATE, 'active', False):
        # 防重入保护：聚合期间再次进入（例如插件 diagnostics 回调）直接返回占位，
        # 不递归、不静默吞掉。
        return {
            'healthy': False,
            'generated_at': int(time.time()),
            'issues': [{'component': 'entry', 'level': 'error',
                        'reason': '诊断聚合重入被拒绝'}],
            'components': {},
            'component_status': {},
            'usage': {},
            'reentrant': True,
        }
    _DIAG_STATE.active = True
    try:
        return _diagnostics(ctx, config_status, config_errors)
    finally:
        _DIAG_STATE.active = False


def _diagnostics(ctx, config_status=None, config_errors=None):
    issues = []
    components = {}
    for name, builder in (
            ('entry', lambda: _entry_diag(ctx, issues)),
            ('queue', lambda: _queue_diag(ctx, issues)),
            ('model', lambda: _model_diag(ctx, issues)),
            ('storage', lambda: _storage_diag(ctx, issues)),
            ('send', lambda: _send_diag(ctx, issues)),
            ('admin', lambda: _admin_diag(ctx, issues, config_status, config_errors))):
        try:
            view = builder()
        except Exception as error:
            _issue(issues, name, 'error', '诊断采集失败（%s）' % type(error).__name__)
            view = {}
        view['status'] = _status(issues, name)
        components[name] = view
    usage = _usage_diag(ctx, issues)
    usage['status'] = _status(issues, 'usage')
    healthy = not any(item['level'] == 'error' for item in issues)
    return {
        'healthy': healthy,
        'generated_at': int(time.time()),
        'issues': issues,
        'components': components,
        'component_status': {name: view['status'] for name, view in components.items()},
        'usage': usage,
    }
