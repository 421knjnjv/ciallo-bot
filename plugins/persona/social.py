"""Conservative, local social routing; no extra model request."""
import re

FOLLOW = re.compile(r'^(?:那|所以|然后|可是|但是|为啥|为什么|怎么|还有|你|不对|不是|确实|原来|继续|举个|比如|能不能)')
ACK = re.compile(r'^(?:[\s嗯哦啊哈嘿好对是行谢了收到明白.!！。~～]+|(?:多谢|谢谢|感谢|收到|好的|好嘞|了解|明白|知道了|懂了|辛苦了)(?:你|您)?[啦呀啊哈哦喔呢了~～！!。\s]*)$')
# Direct address is different from merely mentioning the bot in a sentence.
CALL_TAIL = re.compile(r'^(?:你|您|在[吗么不]|帮|能|可|请|快|来|说|讲|看|给|问|解释|回答|早[啊安]|晚安|好[啊呀]|救|觉得|怎么|如何|为什么|为啥|有没有|要不要)')
SPACE = re.compile(r'^(?:请|先|麻烦)?(?:别(?:再)?(?:理|回复|回|打扰|烦)我(?:了|啦|啊|吧)?|不用(?:再)?(?:回复我?|回我)(?:了|啦|吧)?|让我(?:自己|一个人)(?:待|呆|静一静|冷静))(?=$|[，,。.!！；;\s]|了|啦)')


def direct_name(text, names):
    body = str(text or '').strip()
    body = re.sub(r'^(?:喂|嘿|嗨|哈喽|你好|早上好)[，,！!\s]*', '', body)
    for name in sorted((str(n) for n in names if n), key=len, reverse=True):
        if body == name or body == '@' + name:
            return True
        if body.startswith('@' + name):
            tail = body[len(name)+1:]
        elif body.startswith(name):
            tail = body[len(name):]
        else:
            # Postposed vocative: only after a clear call, not arbitrary name mentions.
            if re.fullmatch(r'(?:在吗|在不在|早安|晚安|你好|谢谢)[，,\s]*' + re.escape(name) + r'[！!？?。~～\s]*', body):
                return True
            continue
        if tail and (tail[0] in '，,：:！!？?。~～ ' or CALL_TAIL.match(tail)):
            # Punctuation followed by a third-person comment is still a mention.
            rest = tail.lstrip('，,：:！!？?。~～ ')
            if not re.match(r'^(?:这个机器人|这机器人|这家伙|是(?:个|一[个只]|不是)|的(?:作者|开发者|功能|名字))', rest):
                return True
    return False


def requests_space(text, names=()):
    body = str(text or '').strip()
    for name in sorted((str(n) for n in names if n), key=len, reverse=True):
        for prefix in ('@' + name, name):
            if body.startswith(prefix):
                body = body[len(prefix):].lstrip('，,：:！!？?。~～ ')
                break
    return bool(SPACE.match(body))


def current_distress(payload):
    obs = payload.get('_emotion_observation') or {}
    if not obs.get('distress') or obs.get('failed') or obs.get('out_of_order') or addressed_elsewhere(payload):
        return False
    # A current first-person signal can merit care even without bot-directed attribution.
    # Avoid reported speech, quoted examples and requests to be left alone.
    from plugins.emotion.emotion.appraisal.distress import strip_quotes, detect_distress, is_reported
    text = strip_quotes(str(payload.get('text') or ''))
    return bool(not requests_space(text) and not is_reported(text)
                and not re.search(r'我(?:的)?(?:朋友|同事|同学|家人|室友|队友|对象|孩子|爸|妈|哥|姐|弟|妹).{0,20}(?:说|想|很|撑|崩溃)', text)
                and re.search(r'^(?:唉[，,\s]*)?(?:我|俺|本人)', text) and detect_distress(text))


def followup(payload, previous, now, window=45):
    if not previous or not 0 <= now - previous[1] <= window:
        return False
    if str(payload.get('user_id') or '') != previous[0]:
        return False
    if payload.get('at_other') or payload.get('reply_user_id') and not payload.get('at_me'):
        return False
    body = str(payload.get('text') or '').strip()
    return bool(body and not ACK.fullmatch(body) and (FOLLOW.search(body) or body.endswith(('?', '？'))))


def other_thread(rows, now, window=25):
    uids = [uid for uid, ts in rows if uid and 0 <= now-ts <= window][-3:]
    return len(uids) == 3 and uids[0] == uids[2] and uids[0] != uids[1]


def addressed_elsewhere(payload):
    return bool(not payload.get('at_me') and (payload.get('at_other') or payload.get('reply_user_id')))


# ---------------------------------------------------------------- 受话人继承
# 同一发言者连续发消息时，继承上一条明确指向的受话人（@对象 / 引用对象 / 点名）。
# 明确换题、点名新对象或超时后解除。受话人只用于判断「这条是不是在对别人说」，
# 不改变事实主体和说话人。
ADDR_TTL = 90.0
TOPIC_SHIFT = re.compile(r'^(?:对了|话说|换个话题|另外(?!一个|一种|一项)|顺便问|说起来|新问题|问个别的|不聊这个)')
# 其他机器人身份只从配置（persona.other_names / other_bot_uids）读取，不做硬编码推断。
OTHER_BOT_NAMES = ()


def explicit_audience(payload, self_id='', names=(), other_names=()):
    """一条消息明确指向的受话人：('me' | 'other:<uid>' | 'named:<name>' | '')。"""
    if payload.get('at_me') or direct_name(payload.get('text'), names or ()):
        return 'me'
    reply_uid = payload.get('reply_user_id')
    if reply_uid:
        if self_id and str(reply_uid) == str(self_id):
            return 'me'
        return 'other:%s' % str(reply_uid)
    if payload.get('at_other'):
        mentions = [str(x) for x in (payload.get('mentions') or []) if str(x)]
        return 'other:%s' % (mentions[0] if mentions else 'unknown')
    text = str(payload.get('text') or '')
    for name in other_names or ():
        if name and (text.startswith(name) or text.startswith('@' + name)):
            return 'named:%s' % name
    return ''


def audience_key(payload, self_id='', names=(), other_names=()):
    """计算本条消息的有效受话人（不读写状态，纯函数）。

    继承规则：
      · 同一发言者在 ADDR_TTL 内连续发言，且本条没有新的明确对象、也没有换题，
        继承上一条的受话人；
      · 换题（对了/换个话题…）或点名新对象/超时 -> 解除继承。
    返回 (有效受话人, 是否继承)。
    """
    explicit = explicit_audience(payload, self_id, names, other_names)
    if explicit:
        return explicit, False
    text = str(payload.get('text') or '').strip()
    if TOPIC_SHIFT.match(text):
        return '', False
    last = payload.get('_last_audience') or {}
    if not isinstance(last, dict):
        return '', False
    uid = str(payload.get('user_id') or '')
    if str(last.get('uid') or '') != uid:
        return '', False
    ts = payload.get('_chat_ts')
    try:
        age = float(payload.get('_audience_now') or 0) - float(last.get('ts') or 0)
    except (TypeError, ValueError):
        age = 0.0
    if age < 0 or age > ADDR_TTL:
        return '', False
    target = str(last.get('target') or '')
    return target, bool(target)


def record_audience(store, key, payload, now=None, self_id='', names=(), other_names=()):
    """根据一条已观察消息更新会话的「最近明确受话人」。store 是普通 dict。

    key 必须与调用方读取时使用的键类型一致（生产路径是 _conv_key() 返回的元组），
    这里不做任何 str() 转换。换题只清掉当前发言者自己的状态，避免误清其他人。
    """
    import time as _time
    now = _time.time() if now is None else float(now)
    uid = str(payload.get('user_id') or '')
    explicit = explicit_audience(payload, self_id, names, other_names)
    text = str(payload.get('text') or '').strip()
    if explicit:
        store[key] = {'uid': uid, 'target': explicit, 'ts': now}
        return explicit
    if TOPIC_SHIFT.match(text):
        prev = store.get(key)
        if isinstance(prev, dict) and str(prev.get('uid') or '') == uid:
            store.pop(key, None)
        return ''
    return ''


def inherited_elsewhere(payload, self_id='', names=(), other_names=()):
    """本条是否继承了「正在对别人说话」的受话人（且不是对我）。"""
    if payload.get('at_me'):
        return False
    target, inherited = audience_key(payload, self_id, names, other_names)
    return bool(inherited and target and target != 'me')


def is_other_bot_name(name, other_names=()):
    name = str(name or '')
    if not name:
        return False
    return name in OTHER_BOT_NAMES or any(n and name.startswith(str(n)) for n in (other_names or ()))


def is_other_bot_uid(uid, other_bot_uids=()):
    uid = str(uid or '')
    return bool(uid and uid in {str(x) for x in (other_bot_uids or ()) if str(x)})


def other_bot_target(payload, self_id='', names=(), other_names=(), other_bot_uids=()):
    """有效受话人是否是另一个机器人（不是普通群友）。优先可信 UID/配置。"""
    target, _inherited = audience_key(payload, self_id, names, other_names)
    if not target or target == 'me':
        return False
    if target.startswith('other:'):
        return is_other_bot_uid(target.split(':', 1)[1], other_bot_uids)
    if target.startswith('named:'):
        return target.split(':', 1)[1] in OTHER_BOT_NAMES
    return False


# ---------------------------------------------------------------- 接话评分拆分
PURE_TONE = re.compile(r'^[\s\?？!！。.~～哈哈嘿嗯哦喔噢额呃唉诶草6啊]+$')


def worth_replying(payload, score):
    """「值得回复」：内容本身是否包含可回应的信息/问题/情绪。与是否和我有关分开。"""
    text = str(payload.get('text') or '').strip()
    if not text:
        return False
    if ACK.fullmatch(text) or PURE_TONE.fullmatch(text):
        return False
    return True


def related_to_me(payload, *, direct=False, continuing=False, audience='', distress=False, self_id=''):
    """「与我有关」：点名、延续我的话题、受话人是我、或明确求助/情绪指向我。"""
    if direct or continuing or distress:
        return True
    if payload.get('at_me'):
        return True
    reply_uid = payload.get('reply_user_id')
    if reply_uid and self_id and str(reply_uid) == str(self_id):
        return True
    return audience == 'me'


def emotional_score(payload, score):
    obs = payload.get('_emotion_observation') or {}
    if current_distress(payload):
        return max(score, 0.65)
    if obs.get('failed') or obs.get('out_of_order') or obs.get('attributed_to') != 'self':
        return score
    if obs.get('aversion') or obs.get('current_offense'):
        return min(score, 0.08)
    if obs.get('help_request') or obs.get('distress') or obs.get('repair'):
        return max(score, 0.65)
    return score
