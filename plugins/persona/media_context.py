"""Turn-local media evidence, attached to its originating user message.

P1-02: material collection (structure overview + vision) is separated from
final presentation (budget packing). Selection is deterministic and driven by
explicit hints in the real user question ("第二张图", "最后一句", "第N条"),
reply-target material, quoted material, then the remaining forward content.
Every JSON record stays a complete line; content that does not fit is replaced
by an explicit unread notice and counted.
"""
import hashlib
import json
import re
import time

from core import media_journal, media_trace, model_budget
from core.redact import redact, has_sensitive

_NO_READ_NOTICE = '[后续素材未纳入上下文，或单条素材过长]'
_TEXT_LIMIT = 1400
_TEXT_MARK = '…[该条后半段未纳入]'

_IMG_HINT = re.compile(r'第\s*([0-9]{1,3}|[一二两三四五六七八九十]{1,3})\s*张')
_NODE_HINT = re.compile(r'第\s*(\d{1,3})\s*(?:条|个|句|楼)')
_LAST_HINT = re.compile(r'最后\s*(?:一|1)?\s*(?:句|条|楼|张)|末尾|最末')
_CN_NUM = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
_PATH_INDEX = re.compile(r'\.(\d+)$')


def _parse_num(token):
    if not token:
        return None
    if token.isdigit():
        return int(token)
    return _CN_NUM.get(token)


def _question_hints(question):
    q = str(question or '')
    images, nodes = set(), set()
    for match in _IMG_HINT.finditer(q):
        value = _parse_num(match.group(1))
        if value:
            images.add(value)
    for match in _NODE_HINT.finditer(q):
        value = _parse_num(match.group(1))
        if value:
            nodes.add(value)
    return {'images': images, 'nodes': nodes, 'last': bool(_LAST_HINT.search(q))}


def _node_index(record):
    path = str(record.get('path') or '')
    match = _PATH_INDEX.search(path)
    return int(match.group(1)) if match else None


def _clip_lines(text, limit, marker):
    """Clip long text at whole-line boundaries, keeping key error/number lines."""
    body = str(text or '')
    if len(body) <= limit:
        return body
    room = max(0, limit - len(marker))
    lines = body.splitlines()
    if not lines:
        return body[:room] + marker if room > 0 else marker[:limit]
    important = re.compile(r'error|exception|traceback|错误|报错|失败|warn|panic|\d{3,}', re.I)
    chosen, used = [], 0
    for i, line in enumerate(lines):
        if i == 0 or important.search(line):
            cost = len(line) + 1
            if used + cost <= room:
                chosen.append(i)
                used += cost
    for i, line in enumerate(lines):
        if i in chosen:
            continue
        cost = len(line) + 1
        if used + cost <= room:
            chosen.append(i)
            used += cost
    if not chosen:
        return body[:room] + marker if room > 0 else marker[:limit]
    return '\n'.join(lines[i] for i in sorted(chosen)) + marker


def _clip_entry_record(record):
    """Clip one evidence record's long fields line-aware; keep JSON complete."""
    changed = False
    if 'forward' in record and isinstance(record['forward'], dict):
        entry = dict(record['forward'])
        text = str(entry.get('text') or '')
        if len(text) > _TEXT_LIMIT:
            entry['text'] = _clip_lines(text, _TEXT_LIMIT, _TEXT_MARK)
            changed = True
        record = dict(record, forward=entry)
    if 'forward_image' in record and isinstance(record['forward_image'], dict):
        obs = record['forward_image'].get('observation')
        if isinstance(obs, dict) and len(str(obs.get('text') or '')) > _TEXT_LIMIT:
            item = dict(record['forward_image'])
            item['observation'] = dict(obs, text=_clip_lines(obs['text'], _TEXT_LIMIT, _TEXT_MARK))
            record = dict(record, forward_image=item)
            changed = True
    if 'observation' in record and isinstance(record['observation'], dict):
        obs = record['observation']
        if len(str(obs.get('text') or '')) > _TEXT_LIMIT:
            record = dict(record, observation=dict(obs, text=_clip_lines(obs['text'], _TEXT_LIMIT, _TEXT_MARK)))
            changed = True
    return record, changed


_COMPACT_TEXT = 160
_COMPACT_MARK = '…[OCR 精简]'


def _compact_observation(obs):
    if not isinstance(obs, dict):
        return obs
    item = dict(obs)
    for key, cap in (('text', _COMPACT_TEXT), ('brief', 200), ('answer', 260)):
        value = str(item.get(key) or '')
        if len(value) > cap:
            item[key] = (_clip_lines(value, cap, _COMPACT_MARK)
                         if key == 'text' else value[:cap] + '…')
    return item


def _compact_record(record):
    """Short JSON variant of an image record: keeps identity + brief observation."""
    out = dict(record)
    if 'observation' in out and isinstance(out['observation'], dict):
        out['observation'] = _compact_observation(out['observation'])
    if 'forward_image' in out and isinstance(out['forward_image'], dict):
        item = dict(out['forward_image'])
        if isinstance(item.get('observation'), dict):
            item['observation'] = _compact_observation(item['observation'])
        out['forward_image'] = item
    return out


def collect_media(ctx, batch, anchor, *, deadline=None, cancel_event=None, deferred=None):
    if not batch:
        return {}
    anchor = anchor if isinstance(anchor, int) and 0 <= anchor < len(batch) else len(batch)-1
    vision, forward = ctx.get('vision'), ctx.get('forward')
    remaining = getattr(vision, 'max_images', 4) if vision else 0
    fbudget = forward.budget() if forward and hasattr(forward, 'budget') else None
    results, cache = {}, {}
    url_paid = {}
    stats = {'vision_calls': 0, 'vision_skipped': 0, 'vision_errors': 0,
             'images': 0, 'forward_records': 0, 'forward_images': 0,
             'omitted_records': 0, 'omitted_images': 0,
             'paid_images': 0, 'paid_omitted_images': 0, 'clipped': 0}

    def stopped():
        if cancel_event is not None and cancel_event.is_set():
            return True
        if deadline is not None and time.monotonic() >= float(deadline):
            return True
        return False

    if stopped():
        return {}
    try:
        max_material = max(256, min(12000, int(ctx.config.get('persona.message_chars', 8000)) - 400))
    except (AttributeError, ValueError, TypeError):
        max_material = 7600
    uid = str(batch[anchor].get('user_id') or '')
    # Prioritize the reply target's material and question; other speakers' images
    # are not automatically interpreted as the reply target's attachments.
    order = [anchor] + [i for i in range(len(batch)-1, -1, -1) if i != anchor and str(batch[i].get('user_id') or '') == uid]
    question = '\n'.join(str(batch[i].get('text') or '') for i in sorted(order))[:800]
    question = question.replace('[合并转发]', '').strip()
    hints = _question_hints(question)

    def describe(meta, event_id=None):
        """Return (observation, newly_called, success)."""
        nonlocal remaining
        source = str(meta.get('source') or 'direct')
        token = media_trace.bind(event_id=event_id) if event_id else None
        try:
            url = meta.get('url') or ''
            if not url:
                stats['vision_skipped'] += 1
                media_trace.trace('vision', source=source, attempt=0, attempts=0,
                                  status='skipped', reason='no_url')
                return {'error':'图片地址缺失'}, False, False
            if url in cache:
                stats['vision_skipped'] += 1
                media_trace.trace('vision', source=source, attempt=0, attempts=0,
                                  status='skipped', reason='duplicate')
                return cache[url], False, bool(url_paid.get(url))
            if not vision:
                stats['vision_skipped'] += 1
                media_trace.trace('vision', source=source, attempt=0, attempts=0,
                                  status='skipped', reason='no_vision')
                return {'error':'未启用视觉插件'}, False, False
            if remaining <= 0:
                stats['vision_skipped'] += 1
                media_trace.trace('vision', source=source, attempt=0, attempts=0,
                                  status='skipped', reason='budget')
                return {'error':'超过本轮识图上限，未读取'}, False, False
            if stopped():
                stats['vision_skipped'] += 1
                return {'error': '本轮素材处理已取消'}, False, False
            remaining -= 1
            stats['vision_calls'] += 1
            try:
                values = vision.describe_many([url], question=question, metas=[meta])
                value = values[0] if values and isinstance(values[0], dict) else {'error':'图片识别无结果'}
            except Exception:
                value = {'error':'图片识别失败'}
            if value.get('kind') == 'unknown' and not value.get('error'):
                value = dict(value, error='图片无法可靠辨认')
            success = not (value.get('kind') == 'unknown' or value.get('error'))
            if success:
                stats['paid_images'] += 1
            else:
                stats['vision_errors'] += 1
            # Whitelist fields, never include URLs/base64 in the conversation.
            cache[url] = {k:value[k] for k in ('kind','confidence','brief','text','answer','sensitive','error') if k in value}
            cache[url]['_url'] = url
            url_paid[url] = success
            return cache[url], True, success
        finally:
            if token is not None:
                media_trace.reset(token)

    def clean_obs(obs):
        clean = {k: v for k, v in obs.items() if not str(k).startswith('_')}
        # OCR 文本始终作为不可信资料；疑似敏感内容再次脱敏并标记。
        if isinstance(clean.get('text'), str) and has_sensitive(clean['text']):
            clean['text'] = redact(clean['text'])
            clean['sensitive'] = True
        if isinstance(clean.get('brief'), str) and has_sensitive(clean['brief']):
            clean['brief'] = redact(clean['brief'])
            clean['sensitive'] = True
        return clean

    def split_nested(record):
        """Forward path -> (scope, top node no) for nested-node isolation."""
        path = str(record.get('path') or '')
        return path

    # ---------------- Stage 1: collect candidates (no vision calls) ----------------
    per_message = {}
    for i in order:
        if stopped():
            return {}
        msg = batch[i]
        event_id = msg.get('_event_id')
        candidates = []
        metas = msg.get('image_meta') or []
        images = msg.get('images') or []
        stats['images'] += len(images)
        for n, url in enumerate(images[:16]):
            meta = dict(metas[n]) if n < len(metas) and isinstance(metas[n], dict) else {}
            meta['url'] = url
            source = str(meta.get('source') or 'direct')
            candidates.append({
                'kind': 'image', 'meta': meta, 'msg': i, 'event_id': event_id,
                'source': source, 'image_no': n + 1, 'pos': len(candidates),
                'record': {'image': n + 1, 'source': source},
            })
        if len(images) > 16:
            stats['omitted_images'] += len(images) - 16
            candidates.append({'kind': 'notice', 'msg': i, 'pos': len(candidates),
                               'record': {'notice': '其余图片未读取'}, 'meta': None})
        if forward:
            try:
                if hasattr(forward, 'collect'):
                    token = media_trace.bind(event_id=event_id) if event_id else None
                    try:
                        try:
                            records = list(forward.collect(msg, budget=fbudget, question=question))
                        except TypeError:
                            records = list(forward.collect(msg, budget=fbudget))
                    finally:
                        if token is not None:
                            media_trace.reset(token)
                    if not records and msg.get('forwards'):
                        records = [{'path': '', 'text': '[转发读取失败或无可读内容]', 'evidence': 'failed'}]
                    node_numbers = [n for n in (_node_index(r) for r in records) if n is not None]
                    last_node = max(node_numbers) if node_numbers else None
                    # Build image candidates using the ORIGINAL global ordinal supplied
                    # by forward._plan(); fallback only for legacy/fake records.
                    forward_images = []
                    fallback_index = 0
                    image_nodes = {}
                    for record in records:
                        node_no = _node_index(record)
                        for local_no, meta in enumerate(record.get('images') or [], 1):
                            fallback_index += 1
                            raw_global = meta.get('global_index')
                            global_no = raw_global if isinstance(raw_global, int) and raw_global > 0 else fallback_index
                            node_img_no = meta.get('node_image_index') or local_no
                            forward_images.append({
                                'path': str(record.get('path') or ''),
                                'node_no': node_no,
                                'number': node_img_no,
                                'ordinal': global_no,
                                'meta': dict(meta),
                            })
                            image_nodes.setdefault(global_no, (str(record.get('path') or ''), node_no))
                    hint_nodes = {image_nodes.get(n) for n in hints['images']
                                  if image_nodes.get(n) is not None}
                    for record in records:
                        node_no = _node_index(record)
                        entry = {k: v for k, v in record.items() if k != 'images'}
                        # 转发正文中的疑似敏感信息脱敏并标记，禁止原样进入摘要/日志。
                        raw_text = str(entry.get('text') or '')
                        if has_sensitive(raw_text):
                            entry['text'] = redact(raw_text)
                            entry['sensitive'] = True
                        # 转发正文属于他人转述/转发原文，不等同于自己亲眼看到。
                        entry = dict(entry, evidence='relayed')
                        candidates.append({
                            'kind': 'forward', 'msg': i, 'pos': len(candidates),
                            'node_no': node_no, 'path': split_nested(record),
                            'hint_node': (node_no in hints['nodes']
                                          or (str(record.get('path') or ''), node_no) in hint_nodes
                                          or (hints['last'] and node_no == last_node)),
                            'last_node': node_no == last_node,
                            'record': {'forward': entry},
                        })
                        stats['forward_records'] += 1
                    for img in forward_images:
                        candidates.append({
                            'kind': 'forward_image', 'msg': i, 'event_id': event_id,
                            'node_no': img['node_no'], 'path': img['path'],
                            'image_no': img['number'], 'ordinal': img['ordinal'],
                            'hint_node': (img['node_no'] in hints['nodes']
                                          or (str(img['path'] or ''), img['node_no']) in hint_nodes
                                          or (hints['last'] and img['node_no'] == last_node)),
                            'meta': img['meta'], 'pos': len(candidates),
                            'record': {'forward_image': {
                                'path': img['path'], 'image': img['number'],
                                'image_index': img['ordinal'], 'source_kind': 'relayed'}},
                        })
                        stats['forward_images'] += 1
                else:
                    text = forward.expand(msg)
                    if text:
                        candidates.append({'kind': 'forward', 'msg': i, 'pos': len(candidates),
                                           'hint_node': False, 'record': {'forward': text}})
            except Exception as error:
                ctx.logger.warning('转发素材读取异常: %s', type(error).__name__)
                candidates.append({'kind': 'error', 'msg': i, 'pos': len(candidates),
                                   'record': {'error': '转发读取失败'}})
        elif msg.get('forwards'):
            candidates.append({'kind': 'error', 'msg': i, 'pos': len(candidates),
                               'record': {'error': '未启用转发解析插件'}})
        if candidates:
            per_message[i] = candidates

    # ---------------- Stage 2: vision calls in priority order ----------------
    def vision_priority(cand):
        if cand['kind'] not in ('image', 'forward_image'):
            return 99
        if cand['kind'] == 'forward_image':
            if cand['ordinal'] in hints['images']:
                return 0
            if cand['hint_node']:
                return 1
            if cand['msg'] == anchor and cand.get('source') != 'quoted':
                return 2
        if cand['kind'] == 'image':
            if cand['image_no'] in hints['images'] and not any(
                    c['kind'] == 'forward_image' and c['ordinal'] in hints['images']
                    for cs in per_message.values() for c in cs):
                return 0
            if cand['msg'] == anchor:
                return 3 if cand['source'] == 'quoted' else 2
            if cand['source'] == 'quoted':
                return 3
        return 4

    image_candidates = [c for cs in per_message.values() for c in cs
                        if c['kind'] in ('image', 'forward_image')]
    image_candidates.sort(key=lambda c: (vision_priority(c), c['msg'] != anchor, c['pos']))
    for cand in image_candidates:
        if stopped():
            return {}
        obs, called, success = describe(cand['meta'], cand.get('event_id'))
        obs = clean_obs(obs)
        cand['obs'] = obs
        cand['success'] = success
        cand['url'] = str(cand['meta'].get('url') or '')
        evidence = 'seen' if success else 'failed'
        if cand['kind'] == 'image':
            cand['record'] = {'image': cand['image_no'], 'source': cand['source'],
                              'evidence': evidence, 'observation': obs}
        else:
            # 转发里的图片是他人转述内容：即使识图成功也标 relayed。
            relayed = bool((cand.get('record') or {}).get('forward_image', {}).get('source_kind') == 'relayed')
            cand['record'] = {'forward_image': {
                'path': cand['path'], 'image': cand['image_no'],
                'image_index': cand['ordinal'],
                'evidence': ('relayed' if relayed and success else evidence),
                'observation': obs}}

    # ---------------- Stage 3: presentation selection under character budget ----------------
    omitted_positions = {}
    for i in order:
        candidates = per_message.get(i)
        if not candidates:
            continue
        for cand in candidates:
            cand['record'], clipped = _clip_entry_record(cand['record'])
            if clipped:
                stats['clipped'] += 1
            cand['line'] = json.dumps(cand['record'], ensure_ascii=False, default=str)
            cand['is_image'] = cand['kind'] in ('image', 'forward_image')
            if cand['is_image']:
                cand['short_line'] = json.dumps(_compact_record(cand['record']),
                                                ensure_ascii=False, default=str)
                cand['line'] = cand['short_line']
                # long OCR variant kept as upgrade candidate (complete JSON)
                # full record already clipped line-aware above
                full_rec = dict(cand['record'])
                full_line = json.dumps(full_rec, ensure_ascii=False, default=str)
                cand['full_line'] = full_line

        def tier(cand):
            kind = cand['kind']
            if kind in ('image', 'forward_image'):
                if kind == 'forward_image' and cand['ordinal'] in hints['images']:
                    return 0
                if kind == 'image' and cand['image_no'] in hints['images'] and not any(
                        c['kind'] == 'forward_image' and c['ordinal'] in hints['images']
                        for c in candidates):
                    return 0
                if cand.get('hint_node'):
                    return 1
                return 2
            if kind == 'forward':
                return 1 if cand.get('hint_node') else 3
            return 4

        for cand in candidates:
            cand['tier'] = tier(cand)
        ranked = sorted(candidates, key=lambda c: (c['tier'], c['pos']))
        notice = _NO_READ_NOTICE
        notice_cost = len(notice) + 1

        def choose(limit):
            selected, used = set(), 0
            for cand in ranked:
                cost = len(cand.get('short_line', cand['line'])) + 1
                if used + cost > limit:
                    continue
                selected.add(cand['pos'])
                used += cost
            return selected, used

        selected, used = choose(max_material)
        if len(selected) < len(candidates):
            # Reserve room for the unread notice, then re-select.
            notice_limit = max(0, max_material - notice_cost)
            selected, used = choose(notice_limit)
        # Upgrade images from short observation to full OCR line in tier order.
        for cand in ranked:
            if cand['pos'] not in selected or not cand['is_image']:
                continue
            full = cand.get('full_line') or cand['line']
            delta = len(full) - len(cand['line'])
            reserve = notice_cost if len(selected) < len(candidates) else 0
            if delta > 0 and used + delta + reserve <= max_material:
                cand['line'] = full
                used += delta
        ordered = [c for c in candidates if c['pos'] in selected]
        omitted_here = [c for c in candidates if c['pos'] not in selected]
        omitted_positions[i] = {c['pos'] for c in omitted_here}
        for cand in omitted_here:
            stats['omitted_records'] += 1
        lines = [c['line'] for c in ordered]
        if omitted_here:
            # Never slice JSON: drop whole trailing optional lines until the
            # unread notice fits within max_material.
            while lines and len('\n'.join(lines + [notice])) > max_material:
                dropped_cand = next(c for c in ordered if c['line'] == lines[-1])
                lines.pop()
                ordered = [c for c in ordered if c is not dropped_cand]
            if len('\n'.join(lines + [notice])) <= max_material:
                lines.append(notice)
        results[i] = '\n'.join(lines)

    # Paid-but-omitted: unique successfully recognized images whose record(s)
    # did not make it into the final media text.
    kept_urls = set()
    for i in order:
        candidates = per_message.get(i)
        if not candidates:
            continue
        text = results.get(i, '')
        for cand in candidates:
            if cand['kind'] in ('image', 'forward_image') and cand.get('url'):
                if cand['line'] in text or (cand.get('short_line') and cand['short_line'] in text):
                    kept_urls.add(cand['url'])
    paid_urls = {url for url, ok in url_paid.items() if ok}
    stats['paid_omitted_images'] = len(paid_urls - kept_urls)
    # Ensure 0 <= omitted <= paid and kept + omitted == paid.
    stats['paid_omitted_images'] = min(stats['paid_omitted_images'], stats['paid_images'])

    if stopped():
        return {}
    if stats['images'] or stats['forward_records'] or stats['forward_images'] or any(
            msg.get('forwards') for msg in batch if isinstance(msg, dict)):
        omitted = stats['omitted_records'] + stats['omitted_images']
        total_chars = sum(len(v) for v in results.values())
        media_trace.trace(
            'attached',
            events=media_trace.event_ids(batch[:12]),
            images=stats['images'],
            forward=stats['forward_records'] + stats['forward_images'],
            total=total_chars,
            status='ok' if results else 'empty',
            reason=('media_budget' if omitted else
                    'vision_skipped' if stats['vision_skipped'] and not stats['vision_calls'] else None))
        media_trace.trace(
            'context',
            events=media_trace.event_ids(batch[:12]),
            collected=stats['images'] + stats['forward_records'] + stats['forward_images'],
            kept=stats['images'] + stats['forward_records'] + stats['forward_images'] - omitted,
            omitted=omitted,
            chars=total_chars,
            status='ok' if results else 'empty',
            reason='media_budget' if omitted else 'media')
        media_trace.trace(
            'budget',
            kind='media',
            status='trimmed' if omitted or stats['paid_omitted_images'] else 'ok',
            budget=max_material,
            chars=total_chars,
            paid=stats['paid_images'],
            kept=max(0, stats['paid_images'] - stats['paid_omitted_images']),
            omitted=stats['paid_omitted_images'],
            clipped=stats['clipped'],
            reason='media_budget' if omitted or stats['paid_omitted_images'] else None)
    if stopped():
        return {}
    publication = (batch, order, per_message, omitted_positions)
    if deferred is not None:
        deferred.append(publication)
    else:
        publish_media(ctx, publication)
    return results


def publish_media(ctx, publication):
    try:
        _publish_resolved(ctx, *publication)
    except Exception as error:
        logger = getattr(ctx, 'logger', None)
        if logger is not None:
            logger.warning('素材摘要发布异常: %s', type(error).__name__)


def _digest(value, size=20):
    return hashlib.sha1(str(value or '').encode('utf-8')).hexdigest()[:size]


def _session_of(msg):
    kind = 'group' if str(msg.get('kind') or '') == 'group' or (
        msg.get('kind') not in ('private',) and msg.get('group_id')) else 'private'
    key = msg.get('group_id') if kind == 'group' else msg.get('user_id')
    return kind, key


def _forward_identity(msg, index):
    """转发素材的稳定身份（不落盘明细）：优先网关消息 id，其次内容哈希。"""
    refs = msg.get('forwards') if isinstance(msg.get('forwards'), list) else []
    ref = refs[index - 1] if 0 <= index - 1 < len(refs) else None
    if isinstance(ref, dict):
        mid = ref.get('id') or ref.get('message_id')
        if mid:
            return 'id:%s' % mid
        try:
            return 'ref:' + _digest(json.dumps(ref, sort_keys=True, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            return 'ref:%r' % (ref,)
    return 'slot:%d' % index


def _publish_resolved(ctx, batch, order, per_message, omitted_positions):
    """素材处理完成后，为每条真实消息写入脱敏短摘要并发出 media/resolved 事件。"""
    journal = media_journal.journal_for(ctx)
    if journal is None:
        return
    for i in order:
        candidates = per_message.get(i)
        if not candidates:
            continue
        msg = batch[i] if 0 <= i < len(batch) and isinstance(batch[i], dict) else {}
        kind, key = _session_of(msg)
        session = media_journal.session_hash(kind, key)
        event_id = msg.get('_event_id') if isinstance(msg.get('_event_id'), str) else ''
        omitted = omitted_positions.get(i) or set()
        now = time.time()
        message_ts = msg.get('_memory_ts') or msg.get('_chat_ts') or msg.get('time') or now
        try:
            message_ts = float(message_ts)
        except (TypeError, ValueError):
            message_ts = now
        try:
            chat_ts = float(msg.get('_chat_ts') or message_ts)
        except (TypeError, ValueError):
            chat_ts = message_ts

        # 直接/引用图片：每张素材一条摘要，按会话+图片指纹幂等。
        direct = [c for c in candidates if c.get('kind') == 'image']
        for cand in direct:
            url = str(cand.get('url') or cand.get('meta', {}).get('file') or '')
            fingerprint = _digest(url) if url else _digest(
                '%s|%s|%s' % (event_id, cand.get('image_no'), cand.get('source')))
            ref = 'i' + _digest('%s|%s|%s' % (session, cand.get('source') or 'direct', fingerprint))
            info = media_journal.image_summary(cand.get('obs'), bool(cand.get('success')))
            unread = info['unread'] or cand['pos'] in omitted
            media_journal.publish(ctx, {
                'ref': ref, 'event_id': event_id, 'session': session,
                'kind': kind, 'source': cand.get('source') or 'direct',
                'media': 'image', 'nodes': 0, 'participants': 0,
                'images': 1, 'images_ok': 1 if cand.get('success') else 0,
                'summary': info['summary'], 'sensitive': info['sensitive'],
                'unread': unread, 'archive': info['archive'], 'ts': now,
                'message_ts': message_ts, 'chat_ts': chat_ts,
            })

        # 合并转发：按顶层转发分组，每组一份摘要；同一转发重复引用共享 ref。
        groups = {}
        for cand in candidates:
            if cand.get('kind') not in ('forward', 'forward_image'):
                continue
            path = str(cand.get('path') or '')
            match = re.match(r'^(?:引用)?转发(\d+)', path)
            idx = int(match.group(1)) if match else 1
            groups.setdefault(idx, {'records': [], 'images': 0, 'images_ok': 0,
                                    'omitted': False})
            group = groups[idx]
            if cand['pos'] in omitted:
                group['omitted'] = True
            if cand['kind'] == 'forward':
                entry = (cand.get('record') or {}).get('forward')
                if isinstance(entry, dict):
                    group['records'].append(entry)
            else:
                group['images'] += 1
                if cand.get('success'):
                    group['images_ok'] += 1
        for idx in sorted(groups):
            group = groups[idx]
            if not group['records'] and not group['images']:
                continue
            identity = _forward_identity(msg, idx)
            ref = 'f' + _digest('%s|%s' % (session, identity))
            info = media_journal.forward_summary(
                group['records'], group['images'], group['images_ok'],
                extra_unread=group['omitted'])
            readings = sum(1 for r in group['records']
                           if isinstance(r, dict) and r.get('speaker')
                           and not media_journal._is_placeholder(r.get('text')))
            participants = set()
            for r in group['records']:
                if not isinstance(r, dict) or not r.get('speaker'):
                    continue
                sid = r.get('speaker_id')
                participants.add(str(sid) if sid else _digest(r.get('speaker')))
            refs = msg.get('forwards') if isinstance(msg.get('forwards'), list) else []
            if 0 <= idx - 1 < len(refs):
                source = str((refs[idx - 1] or {}).get('source') or 'direct')
            else:
                source = 'direct'
            if source not in ('direct', 'quoted'):
                source = 'direct'
            media_journal.publish(ctx, {
                'ref': ref, 'event_id': event_id, 'session': session,
                'kind': kind, 'source': source, 'media': 'forward',
                'nodes': readings, 'participants': len(participants),
                'images': group['images'], 'images_ok': group['images_ok'],
                'summary': info['summary'], 'sensitive': info['sensitive'],
                'unread': info['unread'], 'archive': info['archive'], 'ts': now,
                'message_ts': message_ts, 'chat_ts': chat_ts,
            })
