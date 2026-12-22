# -*- coding: utf-8 -*-
"""Bounded OneBot merged-forward expansion, including nested messages."""
from core import delivery, net
from core.plugin import Plugin
from core.media import segments, image_meta, forward_refs
from core import media_trace
import json
import re
import time

# 规范化转发里的昵称/时间/消息编号：去掉控制字符，限制长度与格式。
_CTRL_RE = re.compile(r'[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f]+')
_TIME_RE = re.compile(r'^\d{1,12}$')
_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')


def clean_speaker(value):
    text = _CTRL_RE.sub('', str(value or '')).replace('\n', ' ').replace('\r', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    # 昵称里若带 [ ] 等结构符号，替换掉以免伪造节点/占位标记。
    text = text.replace('[', '（').replace(']', '）').replace('【', '（').replace('】', '）')
    return text[:40] or '某人'


def clean_time(value):
    text = _CTRL_RE.sub('', str(value or '')).strip()
    if _TIME_RE.match(text):
        return text
    return ''


def clean_message_id(value):
    text = _CTRL_RE.sub('', str(value or '')).strip()
    if _ID_RE.match(text):
        return text[:64]
    return ''


def bounded(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (ValueError, TypeError):
        return default


_CN_NUM = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}
# 节点引用只认“条/个/句/楼”或裸序号；“第2张图”属于图片引用，不能当成节点 2。
_NODE_REF = re.compile(r'(?:第|节点)\s*(\d{1,3})\s*(?:条|个|句|楼)?(?!\s*(?:张|图|幅|页))'
                       r'|(?:最后|末|末尾)\s*(\d{0,2})\s*(?:条|句|楼)')
_IMG_REF = re.compile(r'第\s*([0-9]{1,3}|[一二两三四五六七八九十]{1,3})\s*张(?:图|截图|图片)?')
_ORDINAL_REF = re.compile(r'(?:最后|末尾|最末)')


def query_hints(question=''):
    """Extract explicit locator hints (node/image/end) from the user question."""
    q = str(question or '')
    hints = {'nodes': set(), 'images': set(), 'last': False}
    # Remove image phrases first so their ordinal never leaks into node hints.
    image_spans = [m.span() for m in _IMG_REF.finditer(q)]
    def in_image_span(span):
        return any(span[0] >= a and span[1] <= b for a, b in image_spans)
    for m in _NODE_REF.finditer(q):
        if in_image_span(m.span()):
            continue
        if m.group(1):
            try:
                hints['nodes'].add(int(m.group(1)))
            except ValueError:
                pass
        else:
            hints['last'] = True
            if m.group(2):
                try:
                    hints['nodes'].add(int(m.group(2)))
                except ValueError:
                    pass
    for m in _IMG_REF.finditer(q):
        token = m.group(1)
        if token.isdigit():
            hints['images'].add(int(token))
        elif token in _CN_NUM:
            hints['images'].add(_CN_NUM[token])
    if '最后一句' in q or '最后一条' in q or '末尾' in q:
        hints['last'] = True
    return hints


def _image_nodes(plan):
    """Map global image ordinal (across nodes, in original order) to node position."""
    mapping = {}
    ordinal = 0
    for pos, desc in enumerate(plan or (), 1):
        for _ in range(int(desc.get('image_count') or 0)):
            ordinal += 1
            mapping.setdefault(ordinal, pos)
    return mapping


def _pick_indices(total, hints, image_map=None):
    """Deterministic priority order: explicit nodes > last node > image nodes > order."""
    picked = []
    for n in sorted(hints.get('nodes') or ()):
        if 1 <= n <= total and n not in picked:
            picked.append(n)
    if hints.get('last') and total and total not in picked:
        picked.append(total)
    image_map = image_map or {}
    for image_no in sorted(hints.get('images') or ()):
        node_pos = image_map.get(image_no)
        if node_pos and 1 <= node_pos <= total and node_pos not in picked:
            picked.append(node_pos)
    for n in range(1, total + 1):
        if n not in picked:
            picked.append(n)
    return picked


class ForwardPlugin(Plugin):
    name = 'forward'
    description = '合并转发解析'
    version = '0.3'
    needs = ('onebot',)

    def setup(self):
        self.max_nodes = bounded(self.cfg('forward.max_nodes'), 30, 1, 100)
        self.max_depth = bounded(self.cfg('forward.max_depth'), 3, 0, 6)
        self.max_calls = bounded(self.cfg('forward.max_calls'), 6, 1, 12)
        self.max_chars = bounded(self.cfg('forward.max_chars'), 6000, 256, 16000)
        # 宽松预算：单节点原文上限与长转发总预算可配，仅在极端超限时降级。
        # max_node_chars 未显式配置时沿用 max_chars（默认 6000），不收紧旧上限。
        self.max_node_chars = bounded(self.cfg('forward.max_node_chars', self.max_chars),
                                      self.max_chars, 256, 16000)
        self.total_chars = bounded(self.cfg('forward.total_chars'), 24000, 256, 64000)
        self.provide('forward', self)

    def budget(self):
        limit = max(self.max_chars, self.total_chars)
        return {'nodes': self.max_nodes, 'calls': self.max_calls, 'chars': limit,
                'total': limit, 'seen': set(), 'speakers': {},
                'started': time.monotonic(), 'node_limit_hit': False,
                'overview': []}

    @staticmethod
    def _success(response):
        if not isinstance(response, dict):
            return False
        if str(response.get('status') or '').lower() in ('failed', 'error'):
            return False
        if 'retcode' in response:
            try:
                return int(response.get('retcode') or 0) == 0
            except (TypeError, ValueError):
                return False
        return True

    @classmethod
    def _nodes(cls, body, depth=0):
        """Find the node list in common get_forward_msg envelope shapes."""
        if depth > 4:
            return None
        if isinstance(body, list):
            return body
        if isinstance(body, str):
            text = body.strip()
            if not text:
                return None
            try:
                return cls._nodes(json.loads(text), depth + 1)
            except (TypeError, ValueError):
                return None
        if not isinstance(body, dict):
            return None
        if body.get('type') in ('node', 'text', 'image', 'mface', 'face', 'at', 'reply', 'forward'):
            return [body]
        if (any(k in body for k in ('sender', 'nickname', 'user_id'))
                and any(k in body for k in ('content', 'message', 'raw_message'))):
            return [body]
        for field in ('messages', 'message', 'nodes', 'content', 'result', 'data'):
            if field not in body:
                continue
            found = cls._nodes(body[field], depth + 1)
            if found is not None:
                return found
        return None

    @staticmethod
    def _content_segments(content):
        if isinstance(content, dict):
            for field in ('message', 'content', 'segments'):
                if field in content:
                    return ForwardPlugin._content_segments(content[field])
            return [content] if content.get('type') and isinstance(content.get('data'), dict) else []
        if isinstance(content, str):
            text = content.strip()
            if text.startswith(('[', '{')):
                try:
                    parsed = json.loads(text)
                except (TypeError, ValueError):
                    pass
                else:
                    return ForwardPlugin._content_segments(parsed)
            return segments(content)
        return segments(content)

    def _request(self, mid, budget):
        if not mid or len(mid) > 512:
            budget['error'] = budget.get('error') or 'bad_id'
            return None
        reason = '未调用'
        budget['error'] = budget.get('error') or 'not_called'
        for key in ('message_id', 'id'):
            if budget['calls'] <= 0:
                budget['error'] = 'budget'
                return None
            budget['calls'] -= 1
            try:
                net.media_timeout()
                simulated, response = delivery.raw_call_external(
                    self.ctx, 'get_forward_msg', {key: mid}, kind='gateway_read')
                if simulated:
                    budget['error'] = 'simulated'
                    return None
                if isinstance(response, list):
                    budget['error'] = ''
                    return response
                if not self._success(response):
                    reason = '%s 返回失败' % key
                    budget['error'] = 'gateway'
                    continue
                body = response.get('data')
                nodes = self._nodes(body) if body is not None else None
                if nodes is None:
                    nodes = self._nodes(response)
                if nodes is not None:
                    budget['error'] = ''
                    return nodes
                reason = '%s 返回结构无法识别' % key
                budget['error'] = 'parse'
            except Exception as error:
                reason = '%s 调用异常 %s' % (key, type(error).__name__)
                budget['error'] = 'error'
        self.logger.warning('取转发失败: %s', reason)
        return None

    def _plan(self, container, refs, hints, speaker_id=None):
        """Cheap structural pass: fetch refs and record per-node paragraph order.

        Returns a list of node descriptors keeping original order; also gives
        a deterministic selection priority for explicit hints / last node.
        """
        nodes = []
        global_index = 0
        for original in container:
            if not isinstance(original, dict):
                continue
            index = len(nodes) + 1
            node = original
            if isinstance(original.get('data'), dict):
                inner = original['data']
                if (original.get('type') == 'node'
                        or ('content' not in original and 'message' not in original
                            and any(k in inner for k in ('sender', 'nickname', 'content', 'message', 'user_id')))):
                    node = inner
            sender = node.get('sender') if isinstance(node.get('sender'), dict) else {}
            who = clean_speaker(sender.get('card') or sender.get('nickname') or node.get('nickname')
                                or node.get('name') or node.get('sender_name') or '某人')
            content = node.get('content')
            if content is None:
                content = node.get('message')
            if content is None:
                content = node.get('raw_message')
            node_segments = self._content_segments(content)
            if not node_segments and node.get('type') in ('text', 'image', 'mface', 'face', 'at', 'reply', 'forward'):
                node_segments = [node]
            text, imgs, nested = [], [], []
            image_count = 0
            dropped_images = 0
            dropped_global = []
            dropped_meta = []
            for seg in node_segments[:128]:
                typ, data = seg.get('type'), seg.get('data') or {}
                if typ == 'text':
                    raw = _CTRL_RE.sub('', str(data.get('text') or ''))
                    if len(raw) > self.max_node_chars:
                        raw = raw[:self.max_node_chars] + '…[单条节点过长已截断]'
                    text.append(raw)
                elif typ in ('image', 'mface'):
                    text.append('[图片]')
                    image_count += 1
                    global_index += 1
                    meta = dict(image_meta(seg, 'forward'))
                    meta['global_index'] = global_index
                    meta['node_image_index'] = image_count
                    if len(imgs) < 16:
                        imgs.append(meta)
                    else:
                        dropped_images += 1
                        dropped_meta.append(meta)
                        dropped_global.append(global_index)
                elif typ in ('forward', 'node'):
                    text.append('[嵌套转发%d]' % (len(nested) + 1))
                    nested.append(data)
                elif typ == 'reply':
                    text.append('[引用消息 %s]' % clean_message_id(data.get('id')))
                elif typ == 'at':
                    who_at = (speaker_id(data.get('qq')) if speaker_id else '') or '某人'
                    text.append('[@%s]' % clean_speaker(who_at))
                elif typ == 'face':
                    text.append('[表情]')
                else:
                    text.append('[%s]' % str(typ or '未知消息')[:30])
            # 单节点超过 16 张图：优先保留显式指定的图片，不足时截掉末尾候选。
            wanted = hints.get('images') or ()
            explicit_imgs = [meta for meta in imgs + dropped_meta
                             if meta.get('global_index') in wanted]
            if explicit_imgs and dropped_meta:
                keep = []
                seen = set()
                for meta in sorted(explicit_imgs, key=lambda m: m.get('global_index') or 0):
                    keep.append(meta)
                    seen.add(meta.get('global_index'))
                for meta in imgs:
                    if len(keep) >= 16:
                        break
                    if meta.get('global_index') not in seen:
                        keep.append(meta)
                        seen.add(meta.get('global_index'))
                keep.sort(key=lambda m: m.get('global_index') or 0)
                imgs = keep
            nodes.append({'index': index, 'speaker': who, 'text': ''.join(text), 'images': imgs,
                          'image_count': image_count, 'nested': nested,
                          'time': clean_time(node.get('time')),
                          'message_id': clean_message_id(node.get('message_id')),
                          'speaker_id_raw': (sender.get('user_id') or node.get('user_id')
                                             or node.get('uin') or node.get('qq'))})
        return nodes

    def collect(self, payload, budget=None, question='', _nested=False):
        """Return ordered records with media metadata, never emit message events.

        Structural overview is cheap; selection prefers explicit node/image
        references in `question`, then the last node, then the rest in order.
        """
        own_budget = budget is None
        budget = self.budget() if own_budget else budget
        hints = query_hints(question or payload.get('text') or '')
        refs = payload.get('forwards')
        if refs is None:
            refs = forward_refs((payload.get('raw') or {}).get('message'))
        if isinstance(refs, dict):
            refs = [refs]
        elif not isinstance(refs, list):
            refs = []
        records = []
        def speaker_id(value):
            key = str(value or '')
            if not key:
                return ''
            known = budget['speakers']
            if key not in known:
                known[key] = '参与者%d' % (len(known)+1)
            return known[key]

        def remaining():
            return min(budget.get('chars', 0), budget.get('total', budget.get('chars', 0)))

        def add(record, reserve_ok=False, keep_tail=False):
            # Characters cap applies to text, labels, truncation marker and fixed
            # overhead together; never drive the remaining budget negative.
            room = remaining() if reserve_ok else max(0, remaining() - budget.get('reserve', 0))
            speaker = str(record.get('speaker', ''))
            overhead = len(speaker) + 32
            content = str(record.get('text', ''))
            mark = '…[截断]'
            placeholder_texts = ('[转发达到读取上限]', '[达到转发文字预算，后续未读取]',
                                 '[剩余转发未读取]', '[该条未读取或无关键内容]')
            if room <= overhead:
                if record.get('text') in placeholder_texts and room > 0:
                    content = str(record.get('text', ''))[:max(0, room - overhead)]
                    budget['chars'] = budget.get('chars', 0) - (len(content) + overhead)
                    budget['total'] = budget.get('total', 0) - (len(content) + overhead)
                    record['text'] = content
                    records.append(record)
                    return True
                return False
            content_room = room - overhead
            if len(content) > content_room:
                if keep_tail:
                    # 末尾定位：保留正文尾部完整行，再用剩余额度补前文。
                    tail_room = max(0, content_room - len(mark))
                    lines = content.splitlines()
                    tail, used = [], 0
                    for line in reversed(lines):
                        cost = len(line) + 1
                        if used + cost > tail_room:
                            break
                        tail.append(line)
                        used += cost
                    kept = chr(10).join(reversed(tail)) if tail else ''
                    if kept:
                        prefix = '…[前文截断]' + chr(10)
                        if len(prefix) + len(kept) + len(mark) <= content_room:
                            content = prefix + kept + mark
                        elif len(kept) + len(mark) <= content_room:
                            content = kept + mark
                        else:
                            content = kept[:max(0, content_room - len(mark))] + mark
                    else:
                        content = content[-tail_room:] + mark if tail_room > 0 else ''
                else:
                    keep = max(0, content_room - len(mark))
                    content = content[:keep] + mark if content_room >= len(mark) else content[:content_room]
                if len(content) > content_room:
                    content = content[:content_room]
            record['text'] = content
            cost = len(content) + overhead
            budget['chars'] = budget.get('chars', 0) - cost
            budget['total'] = budget.get('total', 0) - cost
            records.append(record)
            return True

        def walk(ref, depth, path, parent_hints):
            net.media_timeout()
            budget['max_depth_seen'] = max(budget.get('max_depth_seen', 0), depth)
            if remaining() <= 0 or depth > self.max_depth:
                budget['capped'] = True
                add({'path': path, 'text': '[转发达到读取上限]'})
                return
            mid = str(ref.get('id') or ref.get('message_id') or '')
            if mid and mid in budget['seen']:
                budget['cycle'] = budget.get('cycle', 0) + 1
                add({'path': path, 'text': '[重复或循环转发，未再次展开]'})
                return
            if mid:
                budget['seen'].add(mid)
            nodes = next((ref[k] for k in ('messages', 'nodes', 'content') if isinstance(ref.get(k), list)), None)
            if nodes is None:
                nodes = self._request(mid, budget)
            if nodes is None:
                add({'path': path, 'text': '[转发读取失败或超出调用上限]'})
                return
            budget['requests'] = budget.get('requests', 0) + 1
            add({'path': path, 'text': '[合并转发 · 共 %d 条]' % len(nodes)})
            # Cheap structural scan first, then select in priority order; output
            # is still emitted sorted by original node position.
            plan = self._plan(nodes, ref, parent_hints, speaker_id)
            total = len(plan)
            if total > budget['nodes']:
                budget['node_limit_hit'] = True
            image_map = _image_nodes(plan)
            # 高优先级节点：问题明确指向的节点/图片所属节点/链接末尾节点。
            # 先用字符预算为它们预留额度，再让低优先级节点使用剩余空间。
            high_set = set()
            for n in parent_hints.get('nodes') or ():
                if 1 <= n <= total:
                    high_set.add(n)
            if parent_hints.get('last') and total:
                high_set.add(total)
            for n in sorted(parent_hints.get('images') or ()):
                pos = image_map.get(n)
                if pos and 1 <= pos <= total:
                    high_set.add(pos)
            order = _pick_indices(total, parent_hints, image_map)
            slots = max(0, int(budget['nodes']))

            def node_cost(pos):
                desc = plan[pos - 1]
                return len(desc['text']) + len(desc['speaker']) + 32

            chosen = []
            avail = remaining()
            # Phase 1: reserve for high-priority nodes (in deterministic order).
            for pos in order:
                if pos not in high_set:
                    continue
                if len(chosen) >= slots or avail <= 0:
                    budget['capped'] = True
                    break
                cost = node_cost(pos)
                chosen.append(pos)
                avail -= min(cost, avail)
            # Phase 2: low-priority nodes only use space left after reserving
            # room for unread placeholders (so high-priority nodes never evicted).
            unread = [p for p in range(1, total + 1) if p not in chosen]
            placeholder_reserve = sum(len(path) + 50 for _ in unread)
            low_avail = max(0, avail - placeholder_reserve)
            for pos in order:
                if pos in high_set:
                    continue
                if len(chosen) >= slots:
                    budget['capped'] = True
                    break
                cost = node_cost(pos)
                if cost > low_avail:
                    budget['capped'] = True
                    continue
                chosen.append(pos)
                low_avail -= cost
            pending = sorted(chosen)
            budget['nodes'] = max(0, budget['nodes'] - len(pending))
            # Reserve for high-priority nodes that still need to be emitted so
            # placeholders, low-priority nodes and nested forwards cannot consume it.
            outer = depth == 0
            if outer:
                budget['reserve'] = sum(node_cost(p) for p in pending if p in high_set)
            # Preserve original order; merge consecutive unread nodes into one
            # placeholder to keep tiny-budget outputs within limits.
            pos = 1
            while pos <= total:
                if pos not in pending:
                    budget['capped'] = True
                    end_pos = pos
                    while end_pos + 1 <= total and (end_pos + 1) not in pending:
                        end_pos += 1
                    if end_pos > pos:
                        text = '[第%d-%d条未读取或无关键内容]' % (pos, end_pos)
                    else:
                        text = '[该条未读取或无关键内容]'
                    add({'path': '%s.%d' % (path, pos), 'speaker': '', 'text': text})
                    pos = end_pos + 1
                    continue
                if remaining() <= 0:
                    budget['capped'] = True
                    add({'path': '%s.%d' % (path, pos), 'speaker': '',
                         'text': '[该条未读取或无关键内容]'})
                    pos += 1
                    continue
                desc = plan[pos - 1]
                rec = {'path': '%s.%d' % (path, pos), 'speaker': desc['speaker'],
                       'text': desc['text'], 'images': desc['images'], 'time': desc['time'],
                       'message_id': desc['message_id'],
                       'speaker_id': speaker_id(desc['speaker_id_raw'])}
                is_high = pos in high_set
                keep_tail = bool(parent_hints.get('last') and pos == total)
                if is_high and outer:
                    budget['reserve'] = max(0, budget.get('reserve', 0) - node_cost(pos))
                if not add(rec, reserve_ok=is_high, keep_tail=keep_tail):
                    budget['capped'] = True
                    add({'path': '%s.%d' % (path, pos), 'speaker': '',
                         'text': '[该条未读取或无关键内容]'})
                    pos += 1
                    continue
                budget['node_count'] = budget.get('node_count', 0) + 1
                budget['images'] = budget.get('images', 0) + desc['image_count']
                # Nested forwards cannot consume the budget reserved for target nodes.
                for j, inner in enumerate(desc['nested'], 1):
                    if remaining() - budget.get('reserve', 0) <= 0:
                        break
                    walk(inner, depth + 1, '%s/f%d' % ('%s.%d' % (path, pos), j), {})
                pos += 1
            if outer:
                budget['reserve'] = 0
            if budget.get('node_limit_hit') and records and not records[-1].get('text', '').startswith('[剩余') \
                    and not records[-1].get('text', '').startswith('[达到'):
                add({'path': path, 'text': '[剩余转发未读取]'}, reserve_ok=True)

        for index, ref in enumerate((refs or [])[:self.max_calls], 1):
            if isinstance(ref, dict):
                walk(ref, 0, ('引用转发' if ref.get('source') == 'quoted' else '转发') + str(index), hints)
        if len(refs or []) > self.max_calls:
            budget['capped'] = True
            records.append({'path': '', 'text': '[其余转发未读取]'})
        if remaining() <= 0:
            budget['capped'] = True
            records.append({'path': '', 'text': '[达到转发文字预算，后续未读取]'})
        if own_budget or payload.get('_event_id'):
            error = budget.get('error') or ''
            if budget.get('capped'):
                status = 'budget'
            elif error:
                status = 'error'
            elif not refs:
                status = 'skipped'
            else:
                status = 'ok'
            if not refs and not error and not budget.get('capped'):
                error = 'no_forwards'
            entries = payload.get('forwards') if isinstance(payload.get('forwards'), list) else []
            has_types = [str((r or {}).get('type') or '') for r in entries if isinstance(r, dict)]
            if has_types and all(has_types):
                kind = has_types[0]
            elif any(isinstance(r, dict) and isinstance(r.get('content'), list) for r in entries):
                kind = 'inline'
            elif entries:
                kind = 'ref'
            else:
                kind = 'none'
            result_kind = 'list' if isinstance(refs, list) else type(refs).__name__
            media_trace.trace(
                'forward', event=payload.get('_event_id'), kind=kind[:16],
                status=status, result=result_kind[:16],
                nodes=budget.get('node_count', 0), images=budget.get('images', 0),
                depth=budget.get('max_depth_seen', 0), calls=self.max_calls - budget['calls'],
                ms=media_trace.elapsed_ms(budget.get('started')),
                error=error or ('capped' if budget.get('capped') else None))
        return records

    def expand(self, payload):
        return '\n'.join('%s %s：%s' % (r.get('path',''), r.get('speaker',''), r['text']) for r in self.collect(payload))

    def fetch(self, message_id):
        return self.expand({'forwards':[{'id':message_id}]})


PLUGIN = ForwardPlugin
