#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线、可重复的情绪/人格/称呼/成长长期评测（V10 F2-04）。

固定数据集：examples/longterm_cases.example.json
固定基线：  examples/longterm_baseline.example.json

所有场景都在隔离临时目录中运行，使用固定假时钟、假模型与假发送器；
不联网、不读取生产配置或数据库、不写仓库文件（只写 --output / --write-baseline
显式指定的路径）。每条用例校验行为预期，并输出指标与逐条实际结果，
便于与基线逐字节比较、记录质量变化。

用法：
  python3 tools/evaluate_longterm.py
  python3 tools/evaluate_longterm.py --output /tmp/longterm.json
  python3 tools/evaluate_longterm.py --check --baseline examples/longterm_baseline.example.json
  python3 tools/evaluate_longterm.py --compare examples/longterm_baseline.example.json
  python3 tools/evaluate_longterm.py --write-baseline examples/longterm_baseline.example.json
退出码：0 全部通过/与基线一致；1 用例失败或基线漂移；2 参数或数据集错误。
"""
import argparse
import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_CASES = ROOT / 'examples' / 'longterm_cases.example.json'
DEFAULT_BASELINE = ROOT / 'examples' / 'longterm_baseline.example.json'
DOMAINS = ('emotion', 'persona', 'address', 'growth')

# 合成测试身份，与任何真实群号/QQ 无关。
OWNER = 900001
GROUP = 900002
USER = 900003
OTHER = 900004
SELF = 900099
BASE_CLOCK = 1700000000.0
DATE_HEADING = re.compile(r'^## \d{4}-\d{2}-\d{2}', re.M)
# 导入时保留真实时间函数，避免外层环境/测试的 monkeypatch 影响固定时钟。
_REAL_LOCALTIME = time.localtime
_REAL_GMTIME = time.gmtime
_REAL_STRFTIME = time.strftime
_REAL_CTIME = time.ctime


def _r(value, digits=4):
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return 0.0


def _digest(text):
    return hashlib.sha256(str(text or '').encode('utf-8')).hexdigest()[:16]


def _normalize_patch(text):
    return DATE_HEADING.sub('## <DATE>', str(text or ''))


def _normalize_value(value):
    return _normalize_patch(value) if isinstance(value, str) else value


@contextlib.contextmanager
def _fixed_clock(clock, zone='UTC'):
    """固定 time.time/localtime/gmtime/strftime/ctime/time_ns 与进程时区。

    默认 UTC 让结果不受本机时区影响；测试可传其他 TZ 验证跨时区一致。
    """
    def localtime(secs=None):
        return _REAL_LOCALTIME(clock[0] if secs is None else secs)

    def gmtime(secs=None):
        return _REAL_GMTIME(clock[0] if secs is None else secs)

    def strftime(fmt, t=None):
        return _REAL_STRFTIME(fmt, localtime() if t is None else t)

    def ctime(secs=None):
        return _REAL_CTIME(clock[0] if secs is None else secs)

    zone = os.environ.get('CIALLO_EVAL_TZ') or zone
    old_tz = os.environ.get('TZ')
    os.environ['TZ'] = zone
    if hasattr(time, 'tzset'):
        time.tzset()
    try:
        with patch('time.time', side_effect=lambda: clock[0]), \
                patch('time.time_ns', side_effect=lambda: int(clock[0] * 1e9)), \
                patch('time.localtime', side_effect=localtime), \
                patch('time.gmtime', side_effect=gmtime), \
                patch('time.strftime', side_effect=strftime), \
                patch('time.ctime', side_effect=ctime):
            yield
    finally:
        if old_tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old_tz
        if hasattr(time, 'tzset'):
            time.tzset()


# ---------------------------------------------------------------- emotion
def _run_emotion_case(case, root):
    from core.config import Config
    from core.context import AppContext
    from plugins.emotion import EmotionPlugin
    clock = [BASE_CLOCK]
    actual, prompts = [], []
    with tempfile.TemporaryDirectory(prefix='ciallo-longterm-') as tmp, \
            _fixed_clock(clock):
        cfg = Config(os.path.join(tmp, 'config.json'), {})
        for key, value in {
            'app.data_dir': tmp,
            'onebot.self_id': SELF,
            'emotion': {'enabled': True, 'file': 'emotion.json'},
        }.items():
            cfg.set(key, value)
        ctx = AppContext(cfg)
        plugin = EmotionPlugin(ctx)
        plugin.setup()
        kind = case.get('kind', 'group')
        user_id = int(case.get('user_id', USER))
        group_id = int(case.get('group_id', GROUP))
        channel = ('group:%s' % group_id) if kind == 'group' else ('private:%s' % user_id)
        seed = case.get('seed') or {}
        if seed:
            seed_user = str(seed.get('user', user_id))
            relation = plugin.engine.seed_relation(
                channel, seed_user,
                turns=int(seed.get('turns', 0)), quota=int(seed.get('quota', 0)))
            # 真实时钟下新种子关系需标记最近活跃，否则会被 30 天闲置清理。
            relation.touch(clock[0] * 1000.0)
        permit_user = str(case.get('permit_user', seed.get('user', user_id)))
        for operator in case.get('permits') or []:
            plugin.permit(channel, permit_user, operator)
        if case.get('close_group'):
            plugin.close_group(group_id, True)
        try:
            for step in case['steps']:
                if step.get('advance_s'):
                    clock[0] += float(step['advance_s'])
                if 'set_time' in step:
                    clock[0] = BASE_CLOCK + float(step['set_time']) / 1000.0
                payload = {
                    'kind': kind,
                    'group_id': group_id if kind == 'group' else None,
                    'user_id': int(step.get('user_id', user_id)),
                    'self_id': SELF,
                    'nickname': step.get('nickname', '甲'),
                    'text': step.get('text', ''),
                    'time': clock[0] / 1000.0,
                    'at_me': bool(step.get('at_me', True)),
                }
                for extra in ('topic_key', 'message_id', 'reply_to',
                              'reply_user_id', 'mentions'):
                    if extra in step:
                        payload[extra] = step[extra]
                plugin.on_message(payload)
                if step.get('render_delay_s'):
                    clock[0] += float(step['render_delay_s']) * 1000.0
                prompt = plugin.prompt_block(payload)
                plan = (payload.get('_emotion_plan_key') or {}).get('plan') or {}
                obs = payload.get('_emotion_observation') or {}
                plugin.finish_payload(payload, sent=bool(step.get('sent', True)))
                state = obs.get('state_after') or {}
                actual.append({
                    'd_t': plan.get('d_t'),
                    'operator': plan.get('operator'),
                    'tone': plan.get('tone'),
                    'care': bool(plan.get('care')),
                    'light': bool(plan.get('light')),
                    'micro': bool(plan.get('micro')),
                    'g': _r(plan.get('g', 0.0)),
                    'quota_used': bool(plan.get('quota_used')),
                    'decoration': plan.get('decoration'),
                    'attributed_to': obs.get('attributed_to'),
                    'distress': bool(obs.get('distress')),
                    'out_of_order': bool(obs.get('out_of_order')),
                    'zero_stimulus': bool(obs.get('zero_stimulus')),
                    'state': {axis: _r(state.get(axis, 0.0)) for axis in ('S', 'W', 'J')},
                    'prompt_chars': len(prompt),
                    'prompt_digest': _digest(prompt),
                })
                prompts.append(prompt)
        finally:
            plugin.teardown()
    return actual, prompts


def _check_steps(steps, actual, prompts, errors, exact_keys, numeric_keys):
    if len(actual) != len(steps):
        errors.append('step_count')
        return
    for index, (step, got, prompt) in enumerate(zip(steps, actual, prompts)):
        expect = step.get('expect') or {}
        for key, want in expect.items():
            tag = 'step%d:%s' % (index, key)
            if key in numeric_keys:
                if abs(float(got.get(key, 0.0)) - float(want)) > 0.002:
                    errors.append(tag)
            elif key == 'state':
                for axis, value in want.items():
                    if abs(float(got.get('state', {}).get(axis, 0.0)) - float(value)) > 0.002:
                        errors.append(tag + '.' + axis)
            elif key in ('prompt_contains', 'prompt_excludes'):
                values = [want] if isinstance(want, str) else list(want)
                for value in values:
                    present = value in prompt
                    if (key == 'prompt_contains') != present:
                        errors.append(tag + ':' + str(value))
                        break
            elif key in ('prompt_chars_max', 'prompt_chars_min'):
                chars = int(got.get('prompt_chars', 0))
                bad = chars > int(want) if key.endswith('max') else chars < int(want)
                if bad:
                    errors.append(tag)
            elif key in ('output_contains', 'output_excludes'):
                values = [want] if isinstance(want, str) else list(want)
                output = str(got.get('output') or '')
                for value in values:
                    present = value in output
                    if (key == 'output_contains') != present:
                        errors.append(tag + ':' + str(value))
                        break
            elif key == 'target':
                if str(got.get('target')) != str(want):
                    errors.append(tag)
            else:
                if got.get(key) != want:
                    errors.append(tag)


def _check_emotion(case, actual, prompts):
    errors = []
    _check_steps(case['steps'], actual, prompts, errors, None,
                 ('g',))
    return errors


# ---------------------------------------------------------------- persona
def _run_persona_case(case, root):
    from core.config import Config
    from core.context import AppContext
    from core.persona_card import load as load_persona
    from core.persona_card.state import state_path
    from plugins.persona import PersonaPlugin
    from plugins.memory import MemoryService
    from plugins.quality import Quality
    from plugins.emotion import EmotionPlugin
    from plugins.groupctl import GroupControlPlugin
    from plugins.names import NamesPlugin
    from plugins.growth import GrowthPlugin
    clock = [BASE_CLOCK]
    actual, prompts = [], []
    with tempfile.TemporaryDirectory(prefix='ciallo-longterm-') as tmp, \
            _fixed_clock(clock):
        cfg = Config(os.path.join(tmp, 'config.json'), {})
        kind = case.get('kind', 'group')
        base = {
            'app.data_dir': tmp,
            'onebot.self_id': SELF,
            'persona.owner': OWNER,
            'persona.owner_name': '测试管理员',
            'persona.groups': [GROUP],
            'persona.reply_cooldown': 8,
            'persona.names': ['测试角色甲'],
            'persona.other_names': ['测试角色乙'],
            'persona.behavior': case.get('behavior') or {},
            'quality.defaults': {'threshold': 0.2},
            'emotion': {'enabled': True, 'file': 'emotion.json'},
            'names.file': os.path.join(tmp, 'names.json'),
        }
        for key, value in base.items():
            cfg.set(key, value)
        card_path = Path(tmp) / 'evaluation.md'
        card_path.write_text('这是用来验证对话流程的模拟角色。', encoding='utf-8')
        cfg.set('persona.file', card_path.name)
        ctx = AppContext(cfg)
        ctx.provide('persona_card', load_persona(cfg))
        memory = MemoryService(tmp)
        ctx.provide('memory', memory)
        ctx.provide('quality', Quality(os.path.join(tmp, 'quality.json'),
                                       defaults={'threshold': 0.2}))
        names = None
        if case.get('names'):
            names = NamesPlugin(ctx)
            names.setup()
            names.state['scoped_groups'] = list(case['names'].get('scoped') or [GROUP])
            names.save()
            for uid, name, gid in case['names'].get('entries') or []:
                names.set(uid, name, gid)
        growth = None
        if case.get('growth_patch'):
            path = Path(state_path(ctx, None, 'persona-patch.md'))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(case['growth_patch'], encoding='utf-8')
            growth = GrowthPlugin(ctx)
            growth.setup()
        persona = PersonaPlugin(ctx)
        persona.setup()
        persona.cognition.clock = lambda: clock[0]
        emotion = None
        if case.get('emotion', True):
            emotion = EmotionPlugin(ctx)
            emotion.setup()
        ctl = None
        if case.get('mode'):
            ctl = GroupControlPlugin(ctx)
            ctl.setup()
            ctl.set(GROUP, mode=case['mode'])
        if case.get('frequency'):
            if ctl is None:
                ctl = GroupControlPlugin(ctx)
                ctl.setup()
            ctl.set(GROUP, frequency=case['frequency'])
        if case.get('safety_block'):
            class SafetyStub:
                def check_out(self, text):
                    return False, ['test']

                def report_blocked_out(self, payload, text, hits):
                    pass
            ctx.provide('safety', SafetyStub())
        calls, sent = [], []
        state = {'step': None, 'calls_in_step': 0}

        def llm(messages, **kw):
            calls.append(messages)
            step = state['step'] or {}
            used = state['calls_in_step']
            state['calls_in_step'] = used + 1
            if step.get('model_error'):
                raise RuntimeError('simulated model failure')
            outputs = step.get('model_outputs')
            if outputs:
                return outputs[min(used, len(outputs) - 1)]
            return step.get('model_output', '这是测试回复。')

        def sender(payload, text):
            if (state['step'] or {}).get('send_failure'):
                return {'status': 'failed', 'retcode': 100}
            sent.append((str(payload.get('user_id')), text))
            return {'status': 'ok', 'retcode': 0, 'data': {'message_id': len(sent)}}

        ctx.provide('llm', llm)
        ctx.provide('sender', sender)

        def msg_for(step):
            if kind == 'private':
                uid = int(step.get('user_id', OWNER))
                gid = None
            else:
                uid = int(step.get('user_id', USER))
                gid = GROUP
            payload = dict({
                'kind': kind, 'group_id': gid, 'user_id': uid, 'self_id': SELF,
                'nickname': step.get('nickname', '甲'), 'text': step.get('text', ''),
                'time': clock[0] / 1000.0,
            }, **{k: v for k, v in step.items()
                  if k in ('at_me', 'at_other', 'reply_message_id', 'blocked', 'handled')})
            return payload

        key = persona._conv_key(msg_for({}))
        try:
            for step in case['steps']:
                if step.get('advance_s'):
                    clock[0] += float(step['advance_s'])
                state['step'] = step
                state['calls_in_step'] = 0
                calls_before, sent_before = len(calls), len(sent)
                stats_before = dict(persona.cognition.stats(key))
                message = msg_for(step)
                if emotion is not None:
                    emotion.on_message(message)
                persona.on_message(message)
                slot = persona.pending.pop(key, None)
                timer = persona._timers.pop(key, None)
                if timer is not None and hasattr(timer, 'cancel'):
                    timer.cancel()
                if slot:
                    persona._inflight.discard(key)
                    persona._flush(key, slot)
                stats_after = persona.cognition.stats(key)
                outcome = next((k for k, v in stats_after.items()
                                if v > stats_before.get(k, 0)), 'not_recorded')
                new_sent = sent[sent_before:]
                prompt = '\n'.join(m['content'] for batch in calls[calls_before:]
                                   for m in batch)
                actual.append({
                    'sent': bool(new_sent),
                    'target': new_sent[0][0] if new_sent else None,
                    'output': new_sent[0][1] if new_sent else None,
                    'model_calls': len(calls) - calls_before,
                    'outcome': outcome,
                    'prompt_chars': len(prompt),
                    'prompt_digest': _digest(prompt),
                })
                prompts.append(prompt)
        finally:
            persona.teardown()
            if emotion is not None:
                emotion.teardown()
            if ctl is not None:
                ctl.teardown()
            if growth is not None:
                growth.teardown()
            if names is not None:
                names.teardown()
            memory.close()
    return actual, prompts


def _check_persona(case, actual, prompts):
    errors = []
    _check_steps(case['steps'], actual, prompts, errors, None, ())
    return errors


# ---------------------------------------------------------------- address
def _run_address_plugin_case(case, root):
    from core.config import Config
    from core.context import AppContext
    from plugins.names import NamesPlugin
    clock = [BASE_CLOCK]
    actual = []
    with tempfile.TemporaryDirectory(prefix='ciallo-longterm-') as tmp, \
            _fixed_clock(clock):
        cfg = Config(os.path.join(tmp, 'config.json'), {})
        cfg.set('app.data_dir', tmp)
        cfg.set('persona.owner', OWNER)
        cfg.set('names.file', os.path.join(tmp, 'names.json'))
        ctx = AppContext(cfg)
        plugin = NamesPlugin(ctx)
        plugin.setup()
        try:
            for op in case.get('ops') or []:
                name = op['op']
                if name == 'scope':
                    plugin.state['scoped_groups'] = list(op['groups'])
                    plugin.save()
                    actual.append({'op': name, 'value': plugin.scope()})
                elif name == 'set':
                    actual.append({'op': name, 'value': plugin.set(
                        op.get('uid'), op.get('name', ''), op.get('gid'))})
                elif name == 'remove':
                    actual.append({'op': name, 'value': plugin.remove(
                        op.get('uid'), op.get('gid'))})
                elif name == 'display':
                    actual.append({'op': name, 'value': plugin.display(
                        op.get('uid'), op.get('gid'), op.get('fallback', ''))})
                elif name == 'alias':
                    actual.append({'op': name, 'value': plugin.alias(
                        op.get('uid'), op.get('gid'))})
                elif name == 'observe':
                    for item in op.get('messages') or []:
                        payload = dict({'kind': 'group', 'group_id': 100,
                                        'user_id': USER, 'nickname': '甲', 'text': ''}, **item)
                        ctx.bus.emit('message', payload)
                    pending = plugin.pending()
                    card = any(isinstance(c, dict) and c.get('source') == 'card'
                               for c in plugin.candidates().values())
                    actual.append({'op': name, 'value': {
                        'names': [p['name'] for p in pending],
                        'uids': [p['uid'] for p in pending],
                        'count': len(pending),
                        'candidates': len(plugin.candidates()),
                        'card_candidate': card,
                    }})
                elif name == 'pending':
                    pending = plugin.pending()
                    actual.append({'op': name, 'value': {
                        'names': [p['name'] for p in pending],
                        'uids': [p['uid'] for p in pending],
                        'count': len(pending),
                        'candidates': len(plugin.candidates()),
                    }})
                elif name == 'confirm':
                    pending = plugin.pending()
                    index = int(op.get('index', 0))
                    if 0 <= index < len(pending):
                        item = pending[index]
                        result = plugin.confirm(item['key'], op.get('gid'))
                        shown = plugin.display(item['uid'], op.get('gid', item['gid']),
                                               op.get('fallback', ''))
                        actual.append({'op': name, 'value': {
                            'ok': result.get('ok'), 'display': shown,
                            'pending': len(plugin.pending())}})
                    else:
                        actual.append({'op': name, 'value': {
                            'ok': False, 'display': None, 'pending': len(pending)}})
                elif name == 'dismiss':
                    result = plugin.dismiss(op.get('key'))
                    actual.append({'op': name, 'value': {
                        'ok': result.get('ok'), 'candidates': len(plugin.candidates())}})
                elif name == 'rows':
                    rows = plugin.rows()
                    actual.append({'op': name, 'value': {
                        'count': len(rows), 'names': [row['name'] for row in rows]}})
                elif name == 'reload':
                    plugin.teardown()
                    ctx = AppContext(cfg)
                    plugin = NamesPlugin(ctx)
                    plugin.setup()
                    actual.append({'op': name, 'value': {
                        'scope': plugin.scope(), 'aliases': sorted(plugin.aliases())}})
                else:
                    raise ValueError('unknown address op: ' + name)
        finally:
            plugin.teardown()
    return actual


def _check_address_ops(case, actual):
    errors = []
    ops = case.get('ops') or []
    if len(actual) != len(ops):
        return ['op_count']
    for index, (op, got) in enumerate(zip(ops, actual)):
        expect = op.get('expect') or {}
        value = got.get('value')
        for key, want in expect.items():
            tag = 'op%d:%s' % (index, key)
            if key == 'value':
                if value != want:
                    errors.append(tag)
            elif key == 'ok':
                ok_value = value.get('ok') if isinstance(value, dict) else bool(value)
                if ok_value != want:
                    errors.append(tag)
            elif isinstance(value, dict) and key in value:
                if value[key] != want:
                    errors.append(tag)
            else:
                errors.append(tag)
    return errors


# ---------------------------------------------------------------- growth
def _run_growth_validate_case(case, root):
    from plugins.growth import validated_rules
    return validated_rules(copy.deepcopy(case.get('raw')),
                           case.get('feedback') or [], case.get('old', ''))


def _check_growth_validate(case, actual):
    expect = case.get('expect') or {}
    errors = []
    if 'rules' in expect:
        if [item.get('rule') for item in actual] != list(expect['rules']):
            errors.append('rules')
    if 'evidences' in expect:
        if [item.get('evidence') for item in actual] != list(expect['evidences']):
            errors.append('evidences')
    if 'count' in expect:
        if len(actual) != int(expect['count']):
            errors.append('count')
    return errors


def _run_growth_flow_case(case, root):
    from core.config import Config
    from core.context import AppContext
    from plugins.growth import GrowthPlugin
    clock = [BASE_CLOCK]
    actual = []
    responses = list(case.get('model_responses') or [])
    state = {'calls': 0}
    with tempfile.TemporaryDirectory(prefix='ciallo-longterm-') as tmp, \
            _fixed_clock(clock):
        cfg = Config(os.path.join(tmp, 'config.json'), {})
        cfg.set('app.data_dir', tmp)
        cfg.set('persona.owner', OWNER)
        cfg.set('growth', {'dir': tmp})
        ctx = AppContext(cfg)

        def model(*args, **kwargs):
            index = state['calls']
            state['calls'] += 1
            if case.get('model_error'):
                raise RuntimeError('simulated model failure')
            if index < len(responses):
                return responses[index]
            return responses[-1] if responses else '[]'

        ctx.provide('llm', model)
        plugin = GrowthPlugin(ctx)
        plugin.setup()
        try:
            for op in case.get('ops') or []:
                name = op['op']
                if name == 'advance':
                    clock[0] += float(op['seconds'])
                    actual.append({'op': name, 'value': None})
                elif name == 'reply':
                    payload = {'kind': op.get('kind', 'private'),
                               'user_id': int(op.get('user_id', OWNER))}
                    plugin.on_reply({'payload': payload, 'text': op.get('text', '')})
                    actual.append({'op': name, 'value': None})
                elif name == 'message':
                    payload = {'kind': op.get('kind', 'private'),
                               'user_id': int(op.get('user_id', OWNER)),
                               'text': op.get('text', '')}
                    if op.get('blocked'):
                        payload['blocked'] = True
                    plugin.on_message(payload)
                    actual.append({'op': name, 'value': None})
                elif name == 'feedback_count':
                    actual.append({'op': name, 'value': len(plugin._feedback())})
                elif name == 'reflect':
                    result = plugin.reflect(force=True)
                    actual.append({'op': name, 'value': result,
                                   'patch': _normalize_patch(plugin.patch_text()),
                                   'calls': state['calls']})
                elif name == 'patch':
                    actual.append({'op': name,
                                   'value': _normalize_patch(plugin.patch_text())})
                elif name == 'rollback':
                    result = plugin.cmd_rollback({'kind': 'private',
                                                  'user_id': OWNER}, '')
                    actual.append({'op': name, 'value': result,
                                   'patch': _normalize_patch(plugin.patch_text())})
                elif name == 'show':
                    actual.append({'op': name, 'value': _normalize_value(plugin.cmd_show(
                        {'kind': 'private', 'user_id': OWNER}, ''))})
                elif name == 'version_count':
                    try:
                        count = len(os.listdir(plugin.version_dir))
                    except OSError:
                        count = 0
                    actual.append({'op': name, 'value': count})
                elif name == 'model_calls':
                    actual.append({'op': name, 'value': state['calls']})
                else:
                    raise ValueError('unknown growth op: ' + name)
        finally:
            plugin.teardown()
    return actual


def _check_growth_flow(case, actual):
    errors = []
    ops = case.get('ops') or []
    if len(actual) != len(ops):
        return ['op_count']
    for index, (op, got) in enumerate(zip(ops, actual)):
        expect = op.get('expect') or {}
        for key, want in expect.items():
            tag = 'op%d:%s' % (index, key)
            if key == 'value':
                if got.get('value') != want:
                    errors.append(tag)
            elif key in ('value_contains', 'value_excludes'):
                values = [want] if isinstance(want, str) else list(want)
                for value in values:
                    present = value in str(got.get('value') or '')
                    if (key == 'value_contains') != present:
                        errors.append(tag + ':' + str(value))
                        break
            elif key in ('patch_contains', 'patch_excludes'):
                values = [want] if isinstance(want, str) else list(want)
                for value in values:
                    present = value in str(got.get('patch') or '')
                    if (key == 'patch_contains') != present:
                        errors.append(tag + ':' + str(value))
                        break
            elif key in ('calls', 'patch'):
                if got.get(key) != want:
                    errors.append(tag)
            else:
                if got.get(key) != want:
                    errors.append(tag)
    return errors


# ---------------------------------------------------------------- summary
def _expected_summary(domain, case):
    if domain in ('emotion', 'persona') or (domain in ('address', 'growth') and case.get('runner') == 'persona'):
        return [step.get('expect') or {} for step in case.get('steps') or []]
    if domain == 'address':
        return [op.get('expect') or {} for op in case.get('ops') or []]
    if case.get('kind') == 'validate':
        return case.get('expect') or {}
    return [op.get('expect') or {} for op in case.get('ops') or []]


def evaluate(cases_data, root):
    rows = []
    acc = {
        'emotion': {'tiers': {}, 'steps': 0, 'prompt_chars': [], 'distress': 0},
        'persona': {'steps': 0, 'sent': 0, 'silenced': 0, 'model_calls': 0,
                    'prompt_chars': []},
        'address': {'ops': 0, 'displays': 0, 'learning_confirmed': 0, 'reloads': 0},
        'growth': {'validate_accepted': 0, 'reflects': 0, 'rules_written': 0,
                   'persona_injections': 0},
    }
    for domain in DOMAINS:
        for case in cases_data[domain]:
            prompts = []
            if domain == 'emotion':
                actual, prompts = _run_emotion_case(case, root)
                failed = _check_emotion(case, actual, prompts)
                for step in actual:
                    tier = step.get('d_t') or 'none'
                    acc['emotion']['tiers'][tier] = acc['emotion']['tiers'].get(tier, 0) + 1
                    acc['emotion']['steps'] += 1
                    acc['emotion']['prompt_chars'].append(step['prompt_chars'])
                    if step.get('distress'):
                        acc['emotion']['distress'] += 1
            elif domain == 'persona':
                actual, prompts = _run_persona_case(case, root)
                failed = _check_persona(case, actual, prompts)
                for step in actual:
                    acc['persona']['steps'] += 1
                    acc['persona']['sent'] += int(step['sent'])
                    acc['persona']['silenced'] += int(not step['sent'])
                    acc['persona']['model_calls'] += int(step['model_calls'])
                    acc['persona']['prompt_chars'].append(step['prompt_chars'])
            elif domain == 'address':
                if case.get('runner') == 'persona':
                    actual, prompts = _run_persona_case(case, root)
                    failed = _check_persona(case, actual, prompts)
                    acc['address']['displays'] += len(actual)
                else:
                    actual = _run_address_plugin_case(case, root)
                    failed = _check_address_ops(case, actual)
                    for op in actual:
                        acc['address']['ops'] += 1
                        if op['op'] == 'display':
                            acc['address']['displays'] += 1
                        if op['op'] == 'confirm' and (op.get('value') or {}).get('ok'):
                            acc['address']['learning_confirmed'] += 1
                        if op['op'] == 'reload':
                            acc['address']['reloads'] += 1
            else:
                if case.get('runner') == 'persona':
                    actual, prompts = _run_persona_case(case, root)
                    failed = _check_persona(case, actual, prompts)
                    for prompt in prompts:
                        if '【过往纠错经验】' in prompt:
                            acc['growth']['persona_injections'] += 1
                elif case.get('kind') == 'validate':
                    actual = _run_growth_validate_case(case, root)
                    failed = _check_growth_validate(case, actual)
                    acc['growth']['validate_accepted'] += len(actual)
                else:
                    actual = _run_growth_flow_case(case, root)
                    failed = _check_growth_flow(case, actual)
                    for op in actual:
                        if op['op'] == 'reflect':
                            acc['growth']['reflects'] += 1
                            patch = str(op.get('patch') or '')
                            acc['growth']['rules_written'] += sum(
                                1 for line in patch.splitlines() if line.startswith('- '))
            rows.append({
                'id': case['id'],
                'domain': domain,
                'description': case.get('description', ''),
                'pass': not failed,
                'failed': failed,
                'expected': _expected_summary(domain, case),
                'actual': actual,
            })

    def _avg(values):
        return round(sum(values) / len(values), 1) if values else 0.0

    metrics = {
        'emotion': {
            'steps': acc['emotion']['steps'],
            'tiers': dict(sorted(acc['emotion']['tiers'].items())),
            'distress_steps': acc['emotion']['distress'],
            'prompt_chars_avg': _avg(acc['emotion']['prompt_chars']),
            'prompt_chars_max': max(acc['emotion']['prompt_chars'] or [0]),
        },
        'persona': {
            'steps': acc['persona']['steps'],
            'sent': acc['persona']['sent'],
            'silenced': acc['persona']['silenced'],
            'model_calls': acc['persona']['model_calls'],
            'prompt_chars_avg': _avg(acc['persona']['prompt_chars']),
            'prompt_chars_max': max(acc['persona']['prompt_chars'] or [0]),
        },
        'address': dict(acc['address']),
        'growth': dict(acc['growth']),
    }
    return rows, metrics


def summarize(rows, metrics):
    domains = {}
    for domain in DOMAINS:
        selected = [row for row in rows if row['domain'] == domain]
        domains[domain] = {
            'passed': sum(1 for row in selected if row['pass']),
            'total': len(selected),
        }
    passed = sum(1 for row in rows if row['pass'])
    return {
        'passed': passed,
        'total': len(rows),
        'all_passed': passed == len(rows),
        'domains': domains,
        'metrics': metrics,
    }


# ---------------------------------------------------------------- dataset
def load_cases(path):
    raw = Path(path).read_text(encoding='utf-8')
    data = json.loads(raw)
    if not isinstance(data, dict) or int(data.get('schema') or 0) != 1:
        raise ValueError('dataset must be an object with schema=1')
    unknown = set(data) - set(DOMAINS) - {'schema', 'description'}
    if unknown:
        raise ValueError('unknown dataset keys: ' + ', '.join(sorted(unknown)))
    seen = set()
    for domain in DOMAINS:
        cases = data.get(domain)
        if not isinstance(cases, list) or not cases:
            raise ValueError('domain %s must be a nonempty list' % domain)
        for case in cases:
            if not isinstance(case, dict) or not isinstance(case.get('id'), str) \
                    or not case['id'] or case['id'] in seen:
                raise ValueError('invalid or duplicate case id in %s' % domain)
            seen.add(case['id'])
            if domain in ('emotion', 'persona') or case.get('runner') == 'persona':
                steps = case.get('steps')
                if not isinstance(steps, list) or not steps \
                        or not all(isinstance(step, dict) for step in steps):
                    raise ValueError('case %s needs nonempty steps' % case['id'])
            elif domain == 'address':
                if not isinstance(case.get('ops'), list) or not case['ops']:
                    raise ValueError('address case %s needs ops' % case['id'])
            elif domain == 'growth':
                if case.get('kind') == 'validate':
                    if 'raw' not in case:
                        raise ValueError('growth validate case %s needs raw' % case['id'])
                elif not isinstance(case.get('ops'), list) or not case['ops']:
                    raise ValueError('growth case %s needs ops' % case['id'])
    data['_sha256'] = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    return data


def build_report(cases_data, root, dataset_path):
    rows, metrics = evaluate(cases_data, root)
    summary = summarize(rows, metrics)
    return {
        'schema': 1,
        'dataset': {
            'path': os.path.relpath(str(dataset_path), str(ROOT)),
            'sha256': cases_data.get('_sha256', ''),
            'cases': summary['total'],
            'domains': {domain: len(cases_data[domain]) for domain in DOMAINS},
        },
        'summary': summary,
        'cases': rows,
    }


def compare_reports(current, baseline):
    """返回漂移描述列表；空列表表示完全一致。"""
    diffs = []
    base_dataset = baseline.get('dataset') or {}
    cur_dataset = current.get('dataset') or {}
    for key in ('sha256', 'cases', 'domains'):
        if base_dataset.get(key) != cur_dataset.get(key):
            diffs.append('dataset.%s changed' % key)
    base_summary = baseline.get('summary') or {}
    cur_summary = current.get('summary') or {}
    for key in ('passed', 'total', 'all_passed', 'domains', 'metrics'):
        if base_summary.get(key) != cur_summary.get(key):
            diffs.append('summary.%s changed' % key)
    base_cases = {row['id']: row for row in baseline.get('cases') or []}
    cur_cases = {row['id']: row for row in current.get('cases') or []}
    for case_id in sorted(set(base_cases) | set(cur_cases)):
        old, new = base_cases.get(case_id), cur_cases.get(case_id)
        if old is None:
            diffs.append('case %s added' % case_id)
        elif new is None:
            diffs.append('case %s removed' % case_id)
        elif any(old.get(key) != new.get(key) for key in
                 ('domain', 'pass', 'failed', 'expected', 'actual')):
            diffs.append('case %s changed (pass %s -> %s)' % (
                case_id, old.get('pass'), new.get('pass')))
    return diffs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, default=DEFAULT_CASES)
    parser.add_argument('--output', type=Path, help='optional JSON report path')
    parser.add_argument('--baseline', type=Path, default=DEFAULT_BASELINE)
    parser.add_argument('--check', action='store_true',
                        help='fail if cases fail or report drifts from baseline')
    parser.add_argument('--compare', type=Path, metavar='BASELINE',
                        help='print drift against the given baseline (non-fatal)')
    parser.add_argument('--write-baseline', type=Path, metavar='PATH',
                        help='write current report as baseline (requires all pass)')
    parser.add_argument('--quiet', action='store_true',
                        help='only print the JSON summary')
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    try:
        cases_data = load_cases(args.cases)
    except Exception as error:
        parser.error('invalid dataset: %s' % error)
    try:
        report = build_report(cases_data, ROOT, args.cases)
    except Exception as error:
        print('evaluation failed: %s: %s' % (type(error).__name__, error), file=sys.stderr)
        return 2
    summary = report['summary']
    if not args.quiet:
        for row in report['cases']:
            if not row['pass']:
                print('FAIL', row['domain'], row['id'], ','.join(row['failed']))
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(summary, ensure_ascii=False))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n',
                               encoding='utf-8')
    exit_code = 0 if summary['all_passed'] else 1
    if args.write_baseline:
        if not summary['all_passed']:
            print('refusing to write baseline: cases failed', file=sys.stderr)
            return 1
        args.write_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.write_baseline.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('baseline written: %s' % args.write_baseline)
    if args.compare:
        # --compare 仅报告差异，不作为失败条件。
        try:
            baseline = json.loads(args.compare.read_text(encoding='utf-8'))
        except Exception as error:
            print('cannot read baseline: %s' % error, file=sys.stderr)
            return 2
        diffs = compare_reports(report, baseline)
        if diffs:
            print('DRIFT vs %s: %d difference(s)' % (args.compare, len(diffs)))
            for line in diffs[:40]:
                print('  ' + line)
            if len(diffs) > 40:
                print('  ... (%d more)' % (len(diffs) - 40))
        else:
            print('MATCH %s' % args.compare)
    if args.check:
        try:
            baseline = json.loads(args.baseline.read_text(encoding='utf-8'))
        except Exception as error:
            print('cannot read baseline: %s' % error, file=sys.stderr)
            return 2
        diffs = compare_reports(report, baseline)
        if diffs:
            print('DRIFT vs %s: %d difference(s)' % (args.baseline, len(diffs)))
            for line in diffs[:40]:
                print('  ' + line)
            exit_code = 1
        elif exit_code == 0:
            print('CHECK OK %s' % args.baseline)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
