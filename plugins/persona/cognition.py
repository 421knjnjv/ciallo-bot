"""Bounded, session-local conversational state. No model calls or persisted guesses."""
import re
import time
import threading
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .social import ACK, addressed_elsewhere, other_thread

# Local discourse cues. These are evidence classes, not semantic probabilities.
CONNECTOR = re.compile(r'^(?:所以|可是|但是|然后|还有)[，,\s]*')
SHIFT = re.compile(r'^(?:对了|话说|换个话题|另外(?!一个|一种|一项)|顺便问|说起来|新问题)')
END = r'[？?。！!，,\s]*$'
REVISE = re.compile(r'^(?:(?:那[么，, ]*)?(?:能不能|可不可以|可以|麻烦|请|能|再)?\s*(?:再\s*)?(?:举(?:个|一[个些])?(?:例子|实例)|举例|换(?:个|一种|种)(?:说法|方式|角度|思路)|重新(?:说|讲|解释)(?:一下|一遍)?|说(?:得)?(?:清楚|具体|简单|详细)(?:点|一点|一些)?|展开(?:说|讲)?|详细(?:说|讲|解释)|简化一下|用(?:更)?简单的话)(?:[，, ]*(?:我没懂|没看懂|我不懂|我没听懂|我没明白|没明白))?(?:呢|吗|行吗|可以吗)?|(?:再|更)(?:便宜|贵|快|慢|简单|复杂|短|长|多|少|清楚|具体|详细|安全|稳定|好|轻|重)(?:一点|点|一些)?(?:呢|吗|行吗|可以吗)?)' + END)
# A demonstrative followed by an explicit predicate is stronger than "这个周末".
POINTER = re.compile(r'^(?:那[么，, ]*)?(?:(?:这|那)(?:样|么做|一步)(?!的)|(?:这|那)(?:个|种|些)(?=$|[，,？?。！!]|(?:能|会|是|要|还|也|可|有|怎|为|需|行|呢|吗|对|不|跟|和|比|值|贵|便宜))|另(?:外)?一(?:个|种|项|条|步)(?=$|[，,？?。！!]|(?:有|能|会|是|要|还|也|可|怎|为|呢|吗|更|比))|前者|后者|它(?:们)?(?=$|[，,？?。！!]|(?:能|会|是|要|还|也|可|有|怎|为|需|呢|吗|不))|(?:上面|刚才|前面)(?:说的|提到的|那个|这个|那种))')
CONDITIONAL_REF = re.compile(r'^(?:那|如果).{0,18}(?:也|还|仍然)(?:要|能|会|可以|需要|得|是).{0,12}(?:这样|那样|这么做|那样做|一样|同样)(?:吗|么|呢)?' + END)
SHORT_REF = re.compile(r'^(?:(?:那[么，, ]*)?(?:为啥|为什么|怎么|具体|然后|接下来|下一步|还有|那|继续|不对|不是|比如)(?:呢|啊|呀|吗|说说|要多久|要多少|怎么办|做什么|呢么|说下)?|再(?:说|讲|解释)(?:一下|一遍|点)?|那(?:如果|还|怎么|为什么|为啥)(?:.{0,25})?)' + END)
CORRECTION = re.compile(r'^(?:不对|不是)[啦啊呀，, ]*(?:我说的是|我指的是|应该是)')
STOP = {'为什么', '怎么', '这个', '那个', '什么', '可以', '不是', '然后', '所以', '你们', '我们', '还是', '就是', '一下', '如何', '问题', '有没', '有没有', '能不', '不能', '可不', '帮我', '需要', '觉得', '影响', '了吗', '的吗', '怎么做', '今天', '明天', '一下', '有什', '什么', '能不能', '可不可以'}


def keywords(text):
    words = set(re.findall(r'[a-z0-9_+.-]{3,}', text.lower()))
    for part in re.findall(r'[\u4e00-\u9fff]+', text):
        words.update(part[i:i+2] for i in range(len(part)-1) if part[i:i+2] not in STOP)
    return words - STOP


def reference_reason(text):
    if not text or len(text) > 100 or SHIFT.match(text):
        return ''
    connector = CONNECTOR.match(text)
    tail = text[connector.end():].strip() if connector else text
    if REVISE.fullmatch(tail):
        return 'revision'
    if POINTER.match(tail) or CONDITIONAL_REF.fullmatch(tail):
        return 'reference'
    if SHORT_REF.fullmatch(tail) or CORRECTION.match(tail):
        return 'ellipsis'
    return ''


def reference(text):
    return bool(reference_reason(text))


def body(p):
    return str(p.get('text') or '').strip()[:480]


@dataclass(frozen=True)
class Observation:
    uid: str
    text: str
    at: float
    order: float
    elsewhere: bool
    other_bot: bool = False
    message_id: str = ""
    name: str = ""


@dataclass(frozen=True)
class Correction:
    original: str
    corrected: str
    subject: str
    source_uid: str
    source_name: str
    at: float
    order: float
    source_message_id: str = ""
    reply_message_id: str = ""
    thread_id: int = 0
    reply_uid: str = ""
    raw_text: str = ""
    topic: str = ""


@dataclass(frozen=True)
class Reply:
    uid: str
    topic: str
    answer: str
    at: float
    order: float
    thread_id: int = 0
    message_id: str = ""


@dataclass
class Session:
    rows: deque = field(default_factory=lambda: deque(maxlen=32))
    replies: deque = field(default_factory=lambda: deque(maxlen=24))
    outcomes: dict = field(default_factory=dict)
    tracks: OrderedDict = field(default_factory=OrderedDict)
    corrections: deque = field(default_factory=lambda: deque(maxlen=16))


# ---------------------------------------------------------------- 明确纠错
# 只识别高置信度的直接纠错句式，保留「原事实—纠正事实—主体—来源」。
CORR_WHO = re.compile(r'那个\s*([^，,。！!？?]{1,16}?)\s*是\s*([^，,。！!？?]{1,12}?)\s*发的[，,]?\s*(?:不是我|不是他|不是她)')
CORR_NOT = re.compile(r'^(?:不对|不是)[，, ]*(?:我说的是|我指的是|应该是|是)\s*(.{1,40})$')
CORR_ACT = re.compile(r'^(.{1,20}?)(?:不是|才不是)(.{1,20}?)[，,。！!]?\s*(?:是|而是)(.{1,20})$')
CORR_SELF = re.compile(r'(?:纠正|改)我的是\s*([^，,。！!？?\s]{1,16})')
# 疑问词、态度/情绪性表达不作为可确认的事实主体或纠错内容。
CORR_QUESTION = re.compile(r'^(?:谁|啥|什么|哪个|哪一位|哪位|哪里|哪|几点|多少|怎么|为什么|为啥)')
CORR_ATTITUDE = re.compile(
    r'(故意|手滑|不小心|不行|太慢|太快|太笨|笨|懒|饿|困|累|忙|可以|愿意|想|要|能|会|觉得|喜欢|讨厌|'
    r'开玩笑|逗你|随便|其实|真的|故意|不是故意)')
CORR_EXPLICIT = re.compile(r'(不对|错了|说错|弄错|搞错|纠正|更正|应该是|其实是)')


# 纠错匹配用的停用二元词：时间/指示/代词等高频泛词，避免无关句子碰撞。
CORR_STOP = STOP | {
    '昨天', '今天', '明天', '前天', '后天', '刚才', '刚刚', '现在', '以前', '之前',
    '以后', '之后', '时候', '时间', '那个', '这个', '这些', '那些', '这里', '那里',
    '这样', '那样', '上面', '下面', '前面', '后面', '什么', '怎么', '哪个', '哪里',
    '哪儿', '到底', '我们', '你们', '他们', '她们', '它们', '自己', '一个', '一下',
    '不是', '就是', '还是', '可以', '没有', '这个', '那个',
}
# 明确回指短语（不含 这/那/什么/哪/谁/到底/它 等单字泛词触发）。
EXPLICIT_REF = re.compile(
    r'(?:上面|刚才|前面)(?:说的|提到的|那个|这个|那种)|'
    r'(?:到底)?是谁(?:发|说|讲|弄|改)的|哪个(?:发|说|讲|弄|改)的|'
    r'谁(?:发|说|讲|弄|改)的')


def _corr_terms(c):
    """只使用结构化字段（original/corrected/subject），不并入 raw_text 全文。"""
    return ((keywords(c.original) | keywords(c.corrected) | keywords(c.subject))
            - CORR_STOP)


def _topic_terms(c):
    return keywords(getattr(c, 'topic', '') or '') - CORR_STOP


def detect_correction(text, source_uid='', source_name=''):
    """从一句话里识别明确的纠错，返回 dict 或 None。

    要求明确纠错标记或可确认的事实主体；疑问句、日常「不是…是…」
    （我不是故意的，是手滑了 / 这也不是不行，是太慢了）不判为纠错。
    """
    body = str(text or '').strip()
    if not body or len(body) > 120:
        return None
    is_question = body.endswith(('?', '？'))
    match = CORR_WHO.search(body)
    if match:
        original, corrected = match.group(1).strip(), match.group(2).strip()
        if (original and corrected and not is_question
                and not CORR_QUESTION.match(original) and not CORR_QUESTION.match(corrected)
                and not CORR_ATTITUDE.search(original) and not CORR_ATTITUDE.search(corrected)):
            return {'original': original, 'corrected': corrected,
                    'subject': corrected, 'source_uid': str(source_uid or ''),
                    'source_name': str(source_name or '')}
    match = CORR_SELF.search(body)
    if match:
        corrected = match.group(1).strip()
        if (corrected and not is_question and not CORR_QUESTION.match(corrected)
                and not CORR_ATTITUDE.search(corrected)):
            return {'original': '', 'corrected': corrected, 'subject': corrected,
                    'source_uid': str(source_uid or ''), 'source_name': str(source_name or '')}
    match = CORR_NOT.match(body)
    if match and not is_question:
        corrected = match.group(1).strip('，,。 ')
        if corrected and not CORR_QUESTION.match(corrected) and not CORR_ATTITUDE.search(corrected):
            return {'original': '', 'corrected': corrected, 'subject': '',
                    'source_uid': str(source_uid or ''), 'source_name': str(source_name or '')}
    match = CORR_ACT.match(body)
    if match and not is_question:
        original, corrected = match.group(2).strip(), match.group(3).strip()
        # 需要明确纠错标记，或可确认的指示主体；同时排除态度性/口语化表达。
        explicit = bool(CORR_EXPLICIT.search(body))
        referential = bool(re.match(r'^(?:那个|这个|它|这|那)', body))
        if (original and corrected and (explicit or referential)
                and not CORR_QUESTION.match(corrected) and not CORR_QUESTION.match(original)
                and not CORR_ATTITUDE.search(original) and not CORR_ATTITUDE.search(corrected)):
            return {'original': original, 'corrected': corrected,
                    'subject': '', 'source_uid': str(source_uid or ''),
                    'source_name': str(source_name or '')}
    return None


class Cognition:
    def __init__(self, max_sessions=256, ttl=600, clock=time.time):
        self.max_sessions = max(1, int(max_sessions))
        self.ttl = max(1, float(ttl))
        self.clock = clock
        self._sessions = OrderedDict()
        self._lock = threading.RLock()
        self._next_thread = 1

    def _session(self, key):
        state = self._sessions.setdefault(key, Session())
        self._sessions.move_to_end(key)
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)
        return state

    def observe(self, key, payload):
        now = self.clock()
        order = float(payload.get('_memory_ts') or now)
        uid = str(payload.get('user_id') or '')
        name = str(payload.get('nickname') or '')
        row = Observation(uid, body(payload), now, order,
                          addressed_elsewhere(payload) or bool(payload.get("_named_other")),
                          bool(payload.get('_other_bot')),
                          str(payload.get('message_id') or ''), name)
        with self._lock:
            state = self._session(key)
            state.rows.append(row)
            # 旁观者/对别人说/其他机器人消息中的「不对，是…」不当作对本机器人的纠错。
            correction = (None if (row.elsewhere or row.other_bot)
                          else detect_correction(body(payload), uid, name))
            if correction:
                src_mid = str(payload.get('message_id') or '')
                quoted = str(payload.get('reply_message_id') or '')
                bound = None
                if quoted:
                    bound = next((r for r in reversed(state.replies)
                                  if getattr(r, 'message_id', '') == quoted), None)
                if bound is None:
                    # 未显式引用时，只有与原回答话题/回答内容存在实词重叠才绑定；
                    # 不再无条件绑定到最近一条已送达回答。
                    terms = (keywords(correction['original'])
                             | keywords(correction['corrected'])
                             | keywords(correction['subject'])) - CORR_STOP
                    if terms:
                        bound = next((r for r in reversed(state.replies)
                                      if r.order <= order and r.answer
                                      and ((keywords(r.topic) | keywords(r.answer)) & terms)), None)
                state.corrections.append(Correction(
                    correction['original'], correction['corrected'], correction['subject'],
                    correction['source_uid'], correction['source_name'], now, order,
                    source_message_id=src_mid,
                    reply_message_id=quoted or (getattr(bound, 'message_id', '') if bound else ''),
                    thread_id=getattr(bound, 'thread_id', 0) if bound else 0,
                    reply_uid=getattr(bound, 'uid', '') if bound else '',
                    raw_text=body(payload),
                    topic=getattr(bound, 'topic', '') if bound else ''))

    def snapshot(self, key, payload, window=45):
        now = self.clock()
        uid, text = str(payload.get('user_id') or ''), body(payload)
        cutoff = float(payload.get('_memory_ts') or now)
        with self._lock:
            state = self._sessions.get(key)
            rows = tuple(state.rows) if state else ()
            replies = tuple(state.replies) if state else ()
            tracks = tuple(state.tracks.values()) if state else ()
            corrections = tuple(state.corrections) if state else ()
        rows = sorted((r for r in rows if r.order < cutoff and 0 <= now-r.at <= self.ttl), key=lambda r:r.order)
        replies = [r for r in replies if r.order <= cutoff and 0 <= now-r.at <= self.ttl]
        all_corrections = [c for c in corrections
                           if c.order < cutoff and 0 <= now-c.at <= min(self.ttl, 300.0)]
        # Only the latest delivered turn of each thread is a routing candidate.
        # A proactive/fallback message is a barrier for vague implicit references,
        # not a deletion of all previously established topics.
        latest = replies[-1] if replies else None
        own = []
        seen = set()
        routing_turns = sorted(set(replies) | {r for r in tracks if r.order <= cutoff and 0 <= now-r.at <= self.ttl}, key=lambda r:r.order, reverse=True)
        for r in routing_turns:
            if r.uid != uid or not r.thread_id or r.thread_id in seen:
                continue
            seen.add(r.thread_id)
            if now-r.at <= window:
                own.append(r)
        own = own[:4]
        evidence = reference_reason(text)
        terms = keywords(text)
        eligible = bool(text and not addressed_elsewhere(payload) and not SHIFT.match(text) and not ACK.fullmatch(text))
        thread = other_thread([(r.uid, r.order) for r in rows] + [(uid, cutoff)], cutoff)
        last_row = rows[-1] if rows else None
        other_bot_answer = bool(last_row and last_row.other_bot and last_row.uid != uid
                                and not ACK.fullmatch(last_row.text))
        bystander = bool(not payload.get('at_me') and (
            addressed_elsewhere(payload) or payload.get('_named_other')
            or payload.get('_audience_elsewhere')))
        quoted = str(payload.get('reply_message_id') or '')
        # 纠错绑定原消息/原回答/线程；只把与当前话题或当前被纠正对象相关的纠错送入上下文。
        own_terms = terms | keywords(text)
        # 只在明确回指（evidence/显式回指短语）或与原话题/纠错主体实词重叠时带入纠错。
        refers_back = bool(evidence) or bool(EXPLICIT_REF.search(text))
        relevant_corrections = []
        for c in all_corrections:
            bound_ids = {c.reply_message_id, c.source_message_id} - {''}
            if quoted and quoted in bound_ids:
                relevant_corrections.append(c)
                continue
            corr_terms = _corr_terms(c)
            topic_terms = _topic_terms(c)
            if (corr_terms | topic_terms) and own_terms & (corr_terms | topic_terms):
                relevant_corrections.append(c)
                continue
            if (c.thread_id and any(r.thread_id == c.thread_id for r in own)
                    and refers_back and now - c.at <= window):
                relevant_corrections.append(c)
                continue
            if (not SHIFT.match(text) and not bystander and not quoted
                    and c.reply_uid and c.reply_uid == uid
                    and refers_back and now - c.at <= window):
                relevant_corrections.append(c)
                continue
            # 尚未绑定到具体回答的纠错：同会话明确回指且在窗口内才带入。
            if (not SHIFT.match(text) and not bystander and not quoted
                    and not c.thread_id and not c.reply_uid
                    and refers_back and now - c.at <= window):
                relevant_corrections.append(c)
        result = {'continuing': False, 'query': text[:240], 'topic': text[:240], 'other_thread': thread,
                  'relation': 'new_or_uncertain', 'evidence': 'none',
                  'corrections': [{'original': c.original, 'corrected': c.corrected,
                                   'subject': c.subject, 'source_uid': c.source_uid,
                                   'source_name': c.source_name, 'at': c.at,
                                   'reply_message_id': c.reply_message_id,
                                   'thread_id': c.thread_id} for c in relevant_corrections],
                  'bystander': bystander, 'other_bot_answer': other_bot_answer,
                  'topic_shift': bool(SHIFT.match(text))}
        # 明确纠错优先于旧回答：当前这句本身在纠错时，不做旧话题延续。
        own_correction = detect_correction(text, uid, str(payload.get('nickname') or ''))
        if own_correction:
            result.update(relation='correction', topic=own_correction['corrected'][:240],
                          query=(own_correction['original'] + ' ' + own_correction['corrected']
                                 + ' ' + text)[:240],
                          corrections=result['corrections'] + [{
                              'original': own_correction['original'],
                              'corrected': own_correction['corrected'],
                              'subject': own_correction['subject'],
                              'source_uid': uid,
                              'source_name': str(payload.get('nickname') or ''),
                              'at': now}])
            return result
        # Exact quote anchors override temporal ambiguity, including a different
        # speaker quoting an actual bot reply. Never trust a supplied arbitrary ID.
        # 放在旁观早退之前：精确引用机器人消息的追问保留引用上下文。
        quoted_reply_obj = None
        if eligible and quoted and payload.get('at_me'):
            exact = next((r for r in reversed(replies) if r.message_id == quoted and r.thread_id), None)
            if exact:
                quoted_reply_obj = exact
        # 如果近期有相关纠错记录且当前话题命中纠正内容，旧回答降权。
        corrected_terms = set()
        corrected_reply_ids = set()
        corrected_threads = set()
        for c in relevant_corrections:
            corrected_terms |= _corr_terms(c) | _topic_terms(c)
            if c.reply_message_id:
                corrected_reply_ids.add(c.reply_message_id)
            if c.thread_id:
                corrected_threads.add(c.thread_id)
        hit_correction = bool(corrected_terms and own_terms & corrected_terms)
        if hit_correction:
            result['evidence'] = 'correction_context'
        # 精确引用机器人旧回答：保留引用上下文（供解释），但被纠正过的旧回答必须标记已纠正；
        # 不被旁观早退挡住。
        if quoted_reply_obj is not None:
            linked = self.link(result, quoted_reply_obj, text, 'quoted_reply')
            if (quoted_reply_obj.message_id in corrected_reply_ids
                    or quoted_reply_obj.thread_id in corrected_threads):
                linked['prior_answer_corrected'] = True
                linked['evidence'] = 'correction_context'
            return linked
        if bystander and not payload.get('at_me'):
            result['relation'] = 'bystander'
            result['corrections'] = []
            return result
        if eligible and own:
            prev = own[0]
            intervening = [r for r in rows if r.order > prev.order]
            prior_terms = keywords(prev.topic) | keywords(prev.answer)
            own_break = any(r.uid == uid and (r.elsewhere or SHIFT.match(r.text)
                            or (r.text and not ACK.fullmatch(r.text) and not reference(r.text)
                                and not (keywords(r.text) & prior_terms))) for r in intervening)
            # Other bot-served threads are expected to interleave. Unrelated
            # human-only exchanges remain an ambiguity for a vague follow-up.
            parallel = any(r.uid and r.uid != uid and r.order > prev.order for r in routing_turns)
            crowd_break = len({r.uid for r in intervening if r.uid != uid}) >= 2 and not parallel
            barrier = latest is not None and not latest.uid
            # Distinct older topics from this speaker can be resumed by strong,
            # unambiguous topic evidence, but never by recency alone.
            ranked = sorted(((len(terms & keywords(r.topic)), r) for r in own), key=lambda x: x[0], reverse=True)
            explicitly_elsewhere = any(r.uid == uid and r.elsewhere for r in intervening)
            unique_topic = ranked[0][0] >= 2 and (len(ranked) == 1 or ranked[0][0] > ranked[1][0])
            def _corrected(reply):
                return bool((reply.message_id and reply.message_id in corrected_reply_ids)
                            or (reply.thread_id and reply.thread_id in corrected_threads
                                and (hit_correction or any(
                                    c.thread_id == reply.thread_id and (c.reply_uid == reply.uid or hit_correction)
                                    for c in relevant_corrections))))
            if unique_topic and (ranked[0][1] != prev or parallel) and not barrier and not explicitly_elsewhere:
                linked = self.link(result, ranked[0][1], text, 'topic_resume')
                if _corrected(ranked[0][1]):
                    linked['prior_answer_corrected'] = True
                    linked['evidence'] = 'correction_context'
                return linked
            if not own_break and not crowd_break and not barrier:
                # When multiple own topics compete, vague references are not
                # enough to select one. A unique topic match or ordinary one-
                # thread continuation still stays on the fast local path.
                if (evidence or (terms & prior_terms)) and (len(own) == 1 or unique_topic):
                    linked = self.link(result, prev, text, evidence or 'topic_overlap')
                    if _corrected(prev):
                        linked['prior_answer_corrected'] = True
                        linked['evidence'] = 'correction_context'
                    return linked
                # This is the only uncertain path eligible for bounded semantic routing.
                result['_candidates'] = own
                result['_recent'] = [(r.uid == uid, r.text[:160]) for r in intervening[-4:]]
        if evidence and eligible:
            prior = rows[-1] if rows else None
            if prior and prior.uid == uid and not prior.elsewhere and not reference(prior.text) and now-prior.at <= window:
                result['topic'] = prior.text[:240]
                result['query'] = (prior.text[:160] + ' ' + text)[:240]
        return result

    @staticmethod
    def link(snapshot, reply, text, evidence):
        result = {k:v for k,v in snapshot.items() if not k.startswith('_')}
        # 保留纠错上下文优先级，不被后续 link() 的 topic_overlap 等覆盖。
        final_evidence = ('correction_context'
                          if snapshot.get('evidence') == 'correction_context'
                          else evidence)
        result.update(continuing=True, relation='continuation', evidence=final_evidence,
                      thread_id=reply.thread_id, topic=reply.topic[:240],
                      query=(reply.topic[:160] + ' ' + text)[:240],
                      prior_answer=reply.answer[:480],
                      prior_message_id=getattr(reply, 'message_id', ''),
                      prior_speaker_uid=getattr(reply, 'uid', ''))
        return result

    def finish(self, key, payload, snapshot, outcome, answer=''):
        now = self.clock()
        with self._lock:
            state = self._session(key)
            state.outcomes[outcome] = state.outcomes.get(outcome, 0) + 1
            if outcome == 'sent':
                thread_id = snapshot.get('thread_id')
                if not thread_id or not any(r.thread_id == thread_id for r in state.tracks.values()) and not any(r.thread_id == thread_id for r in state.replies):
                    thread_id = self._next_thread
                    self._next_thread += 1
                reply = Reply(str(payload.get('user_id') or ''), snapshot.get('topic') or body(payload),
                              str(answer)[:480], now, now, thread_id, str(payload.get('_delivered_message_id') or ''))
                state.replies.append(reply)
                track_key = (thread_id, reply.uid)
                state.tracks[track_key] = reply
                state.tracks.move_to_end(track_key)
                while len(state.tracks) > 12:
                    state.tracks.popitem(last=False)
            elif outcome in ('proactive', 'fallback_sent'):
                state.replies.append(Reply('', '', str(answer)[:480], now, now))

    def stats(self, key):
        with self._lock:
            state = self._sessions.get(key)
            return dict(state.outcomes) if state else {}
