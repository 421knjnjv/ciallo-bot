# -*- coding: utf-8 -*-
"""情绪状态机：判定、漂移、切换、混合、渲染。

纯逻辑：不 import 框架、不读全局时钟（now 一律由调用方传），方便单测。
数据在 data.py，表现层（render）在这里，两边分开是为了"情绪怎么算"和"怎么说"能各自改。
"""
import json
import os
import random
import tempfile
import time

from .data import (BASELINES, INTIMATE, INTIMATE_GROUP, KEYWORDS, MOOD_IDS,
                   MOODS, GROUPS)

# ---------------------------------------------------------------- 参数
LIMITS = {
    'margin': 5.0,             # 候选要超出当前多少分才允许切换
    'msg_cap': 4.0,            # 单条消息对「正向总和 / 负向总和」各自的上限
    'min_hold_ms': 15 * 60 * 1000,
    'period_min_ms': 3 * 3600 * 1000,
    'period_max_ms': 6 * 3600 * 1000,
    'decay_ratio': 0.25,       # 每次周期判定向基线回落 25%
    'noise': 3.0,
    'history_max': 60,
    'blend_gap': 8.0,          # 与最高分差 < 8 → 算"掺着的味道"
    'blend_max': 3,
    'distress_window_ms': 30 * 60 * 1000,
    'active_messages': 8,      # 一个周期里攒够这么多条，才算"今天很热闹"
}

# 分寸：每次注入都带，位置固定，措辞不随心情变。
# 这是"情绪不能改变人格"的落点 —— 它排在提示词最后，但明确说自己是下位的。
BOUNDARY = (
    '【分寸】\n'
    '心情只改语气、长短、接不接话；身份、称呼、立场、事实判断都不变。\n'
    '不迁怒、不冷暴力、不阴阳怪气，也不借心情拒绝正常请求；别把心情说出来，也别解释为什么。'
)

DISTRESS_BLOCK = (
    '【先停一下】\n'
    '对方可能正在说真实的痛苦。这一轮不演心情、不撒娇、不开玩笑。\n'
    '正常、直接、认真地回应；该建议找信任的人或专业帮助，就直说。'
)


# ---------------------------------------------------------------- 小工具
def clamp(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return max(0.0, min(100.0, number))


def now_ms(now=None):
    return int((now if now is not None else time.time()) * 1000)


def rand_period(rng=random):
    return LIMITS['period_min_ms'] + rng.random() * (
        LIMITS['period_max_ms'] - LIMITS['period_min_ms'])


def argmax(values):
    best = MOOD_IDS[0]
    for mid in MOOD_IDS:
        if float(values.get(mid) or 0) > float(values.get(best) or 0):
            best = mid
    return best


# ---------------------------------------------------------------- 状态
def new_state(now=None):
    """新装：各自从 baseline 起步（不是全 0）。

    全 0 起步的话第一周永远停在「平静」，看不出装没装；从基线起步，
    第一次判定就能在一个合理的中性状态附近浮动。
    """
    stamp = now_ms(now)
    return {
        'version': 1,
        'current': 'calm',
        'values': dict((mid, float(base)) for mid, base in BASELINES.items()),
        'lastSwitchAt': 0,
        'lastPeriodicAt': stamp,
        'nextPeriodicMs': int(rand_period()),
        'messages': 0,
        'replies': 0,
        'distressAt': 0,
        'distressWord': '',
        'distressSnippet': '',
        'history': [],
        'updatedAt': stamp,
    }


def normalize(raw, now=None):
    """把读到的任意 dict 修成合法状态；坏数据一律退回初始状态，不抛异常。"""
    if not isinstance(raw, dict):
        return new_state(now)
    state = new_state(now)
    for key in ('current', 'lastSwitchAt', 'lastPeriodicAt', 'nextPeriodicMs',
                'messages', 'replies', 'distressAt', 'distressWord', 'distressSnippet',
                'history'):
        if key in raw:
            state[key] = raw[key]
    values = raw.get('values')
    if isinstance(values, dict):
        for mid in MOOD_IDS:
            if mid in values:
                state['values'][mid] = clamp(values[mid])
        # 缺的补基线，多的丢掉
    if state['current'] not in MOODS:
        state['current'] = argmax(state['values'])
    try:
        state['history'] = [h for h in (state['history'] or []) if isinstance(h, dict)]
        state['history'] = state['history'][-LIMITS['history_max']:]
    except Exception:
        state['history'] = []
    return state


def load(path, now=None):
    try:
        with open(path, encoding='utf-8') as handle:
            return normalize(json.load(handle), now)
    except FileNotFoundError:
        return new_state(now)
    except Exception:
        # 文件坏了：留一份 .bad 再退回初始状态 —— 不静默覆盖掉可能还能救的数据
        try:
            os.replace(path, path + '.bad')
        except OSError:
            pass
        return new_state(now)


def save(path, state):
    """原子写：tempfile + os.replace，写一半中断不会留下半个 JSON。"""
    state['updatedAt'] = now_ms()
    if len(state.get('history') or []) > LIMITS['history_max']:
        state['history'] = state['history'][-LIMITS['history_max']:]
    folder = os.path.dirname(path) or '.'
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.mood-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(state, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- 判定
_PUNCT = '，。！？；、：,.!?;: \n\t'


def hits(text, name):
    """数命中次数（一个词出现几次算几次）。表里没有的键返回 0。"""
    count = 0
    for word in KEYWORDS.get(name) or ():
        if word and word in text:
            count += text.count(word)
    return count


def _occurrences(text, word):
    """一个词在文本里出现的所有位置。"""
    out = []
    index = text.find(word)
    while index != -1:
        out.append(index)
        index = text.find(word, index + 1)
    return out


def _clause(text, start, end):
    """命中位置所在的分句：返回 (左边, 右边)，两边都在标点处截断。"""
    left_cut = -1
    for i in range(start - 1, -1, -1):
        if text[i] in _PUNCT:
            left_cut = i
            break
    right_cut = len(text)
    for i in range(end, len(text)):
        if text[i] in _PUNCT:
            right_cut = i
            break
    return text[left_cut + 1:start], text[end:right_cut]


def _covered(start, end, spans):
    """这个词是不是被某个例外短语整个包住了（「想死」⊂「想死我」）。"""
    return any(begin <= start and end <= begin + length for begin, length in spans)


def find_distress(text):
    """在一条消息里找"像真实痛苦"的信号。返回 (词, 附近原文)；没有就是 ('', '')。

    四条规则，每一条都对应一次真实误报/漏报：

      ① 例外词只豁免**它自己覆盖的那几个字**，不再整条消息一票否决。
         原来「我想死你了，但我真的不想活了」会因前半句被整条放过 —— 那是漏报。
      ② 词前同一分句里出现否定（「我不想死」「没想过自杀」）→ 不算。
      ③ 歧义词（自杀 / 跳下去 / 撑不住了 …）要有旁证：12 字内出现第一人称，
         或者这一句里另有明确信号 —— 否则「后来就自杀了的那个」也会报。
      ④ 就近出现「号 / 机器 / 进程 / 服务」→ 按机器、事情理解，不报。
    """
    t = str(text or '')
    if not t.strip():
        return '', ''

    excepts = KEYWORDS.get('DISTRESS_EXCEPT') or ()
    except_spans = [(index, len(phrase)) for phrase in excepts if phrase
                    for index in _occurrences(t, phrase)]
    soft = set(KEYWORDS.get('DISTRESS_SOFT') or ())
    negations = KEYWORDS.get('DISTRESS_NEGATION') or ()
    context_except = KEYWORDS.get('DISTRESS_CONTEXT_EXCEPT') or ()
    first_person = KEYWORDS.get('DISTRESS_FIRST_PERSON') or ()

    clear = []      # 明确信号
    ambiguous = []  # 要有旁证才成立
    for word in KEYWORDS.get('DISTRESS') or ():
        if not word:
            continue
        for start in _occurrences(t, word):
            end = start + len(word)
            if _covered(start, end, except_spans):
                continue
            left, _ = _clause(t, start, end)
            if any(mark and mark in left[-6:] for mark in negations):
                continue
            (ambiguous if word in soft else clear).append((start, word))

    picked = list(clear)
    for start, word in ambiguous:
        end = start + len(word)
        left, right = _clause(t, start, end)
        if any(word2 and word2 in (left[-8:] + right[:8]) for word2 in context_except):
            continue          # 机器义
        near = t[max(0, start - 12):end + 4]
        if clear or any(who and who in near for who in first_person):
            picked.append((start, word))

    if not picked:
        return '', ''
    start, word = min(picked)
    left, right = _clause(t, start, start + len(word))
    snippet = (left[-10:] + word + right[:10]).strip()
    return word, snippet[:40]


def judge(text):
    """一条消息 → ({心情 id: 变化量}, 命中的痛苦词)。

    判定逻辑保持与上游心情模型一致，只去掉宿主专有部分（工具报错、注入框）。
    """
    t = str(text or '')
    changes = {}

    def add(mid, value):
        changes[mid] = changes.get(mid, 0.0) + value

    if not t.strip():
        return {}, ''

    pos = hits(t, 'POSITIVE')
    neg = hits(t, 'NEGATIVE')
    fru = hits(t, 'FRUSTRATED')
    que = hits(t, 'QUESTION')
    exc = hits(t, 'EXCITED')
    slk = hits(t, 'SULK')
    hrt = hits(t, 'HURT')
    pra = hits(t, 'PRAISE')
    glo = hits(t, 'GLOOMY')
    anx = hits(t, 'ANXIOUS')
    nmb = hits(t, 'NUMB')
    flu = hits(t, 'FLUTTER')
    lov = hits(t, 'LOVE')
    jea = hits(t, 'JEALOUS')
    bno = hits(t, 'BURNOUT_WORDS')
    ckd = hits(t, 'CRACKED_WORDS')
    cko = hits(t, 'CHECKEDOUT_WORDS')
    hyp = hits(t, 'HYPER_WORDS')
    fer = hits(t, 'FEAR_WORDS')
    dsg = hits(t, 'DISGUST_WORDS')
    sup = hits(t, 'SURPRISE_WORDS')
    shm = hits(t, 'SHAME_WORDS')
    glt = hits(t, 'GUILT_WORDS')
    akw = hits(t, 'AWKWARD_WORDS')
    sym = hits(t, 'SYMPATHY_WORDS')
    dsp = hits(t, 'DISAPPOINTED_WORDS')
    nst = hits(t, 'NOSTALGIA_WORDS')
    cwy = hits(t, 'COY_WORDS')
    cft = hits(t, 'CONFLICT_WORDS')

    # 真实痛苦：不参与心情计算，只打标记（规则见 find_distress）
    distress_word, _ = find_distress(t)

    if fer:
        add('fear', min(6, fer * 3.4)); add('calm', -min(4, fer * 2.6))
        add('anxious', -min(1.5, fer * 0.8))
    if dsg:
        add('disgust', min(6, dsg * 3.4)); add('calm', -min(4, dsg * 2.6))
        add('annoyed', min(2, dsg * 1.0))
    if sup:
        add('surprise', min(5, sup * 2.8)); add('calm', -min(3, sup * 2.0))
        add('curious', -min(1.5, sup * 0.6))
    if shm:
        add('shame', min(6, shm * 3.4)); add('calm', -min(4, shm * 2.6))
        add('proud', -min(2, shm * 1.2))
    if glt:
        add('guilt', min(6, glt * 3.2)); add('calm', -min(4, glt * 2.4))
        add('hurt', -min(1.5, glt * 0.8))
    if akw:
        add('awkward', min(5, akw * 2.8)); add('calm', -min(3.5, akw * 2.2))
    if sym:
        add('sympathy', min(5, sym * 2.6)); add('calm', -min(3, sym * 1.8))
    if dsp:
        add('disappointed', min(6, dsp * 3.2)); add('down', min(2.5, dsp * 1.2))
        add('calm', -min(4, dsp * 2.4))
    if nst:
        add('nostalgia', min(5, nst * 2.6)); add('calm', -min(2.5, nst * 1.6))
    if cwy:
        add('coy', min(5, cwy * 2.8)); add('calm', -min(2.5, cwy * 1.6))
    if cft:
        add('conflict', min(6, cft * 3.2)); add('calm', -min(3.5, cft * 2.2))

    if pos:
        add('happy', min(3, pos * 1.5))
        add('annoyed', -min(2, pos * 0.8))
        add('down', -min(1.5, pos * 0.6))
        add('calm', -min(2.5, pos * 0.8))
    if neg:
        add('annoyed', min(3, neg * 1.2))
        add('happy', -min(2, neg * 0.8))
        add('down', min(1.5, neg * 0.5))
        add('calm', -min(3, neg * 1.0))
    if fru:
        add('annoyed', min(6, fru * 3.0))
        add('down', min(2.5, fru * 1.0))
        add('happy', -min(2, fru * 0.8))
        add('calm', -min(5, fru * 4.0))
    if que:
        add('curious', min(2, que * 0.7))
    if exc:
        add('excited', min(2, exc * 0.7))
        add('happy', min(1.2, exc * 0.4))

    if slk:
        add('sulk', min(5, slk * 2.2))
        add('happy', -min(2, slk * 1.0))
        add('annoyed', -min(1.5, slk * 0.6))
        add('calm', -min(3, slk * 1.4))
        add('tired', min(1.5, slk * 0.5))
    if hrt:
        add('hurt', min(6, hrt * 2.6))
        add('calm', -min(3, hrt * 1.2))
        add('happy', -min(2, hrt * 0.9))
        add('sulk', min(2.5, hrt * 1.0))
    if pra:
        add('proud', min(5, pra * 2.0))
        add('happy', min(2, pra * 0.8))
        add('sulk', -min(3, pra * 1.5))
        add('hurt', -min(3, pra * 1.5))

    if glo:
        add('gloomy', min(6, glo * 2.6))
        add('happy', -min(2.5, glo * 1.2))
        add('excited', -min(2, glo * 1.0))
        add('annoyed', -min(1.5, glo * 0.6))
        add('calm', -min(3, glo * 1.4))
    if anx:
        add('anxious', min(6, anx * 2.6))
        add('calm', -min(3.5, anx * 1.6))
        add('tired', min(2.5, anx * 1.0))
        add('happy', -min(1.5, anx * 0.7))
    if nmb:
        add('numb', min(6, nmb * 2.6))
        add('happy', -min(2, nmb * 1.0))
        add('annoyed', -min(2, nmb * 1.0))
        add('excited', -min(2, nmb * 1.0))
        add('gloomy', -min(1.5, nmb * 0.6))
        add('calm', -min(2, nmb * 0.8))
    if '好久没人' in t or '没人理' in t or '一个人' in t:
        add('lonely', 2.2)
        add('calm', -1.0)

    if flu:
        add('flutter', min(6, flu * 2.4))
        add('happy', min(2, flu * 0.8))
        add('calm', -min(2.5, flu * 1.2))
        add('tired', -min(1.5, flu * 0.8))
        add('sulk', -min(2, flu * 1.0))
    if lov:
        add('love', min(6, lov * 2.4))
        add('happy', min(2, lov * 0.8))
        add('lonely', -min(2, lov * 0.8))
        add('calm', -min(2, lov * 1.0))
    if jea:
        add('jealous', min(6, jea * 2.6))
        add('happy', -min(2, jea * 1.0))
        add('calm', -min(2.5, jea * 1.2))
        add('love', min(2, jea * 0.8))

    if bno:
        add('burnout', min(6, bno * 2.4))
        add('focused', -min(2, bno * 1.0))
        add('calm', -min(3, bno * 1.4))
        add('tired', min(2, bno * 0.8))
    if ckd:
        add('cracked', min(6, ckd * 2.6))
        add('annoyed', -min(2, ckd * 0.9))
        add('sulk', -min(1.5, ckd * 0.6))
        add('calm', -min(3, ckd * 1.4))
    if cko:
        add('checkedout', min(6, cko * 2.4))
        add('focused', -min(2.5, cko * 1.2))
        add('anxious', -min(2, cko * 1.0))
        add('tired', min(2, cko * 0.8))
    if hyp:
        add('hyper', min(6, hyp * 2.4))
        add('focused', min(2, hyp * 0.8))
        add('excited', min(2.5, hyp * 1.0))
        add('tired', -min(2, hyp * 0.9))

    # 长消息偏「认真说事」，很短的消息偏「没劲」
    length = len(t.strip())
    if length >= 80:
        add('focused', 1.2); add('tired', 0.3)
    elif length <= 6:
        add('tired', 0.4); add('focused', -0.2)
    if length <= 12 and exc and not que:
        add('excited', 0.6)

    return changes, distress_word


def cap_deltas(changes, cap=None):
    """单条消息的推力度：正向总和、负向总和各自封顶，超出等比缩小。

    保比例不保绝对值 —— 一段长文同时命中十几个词，那是"话长"，不是"情绪强"。
    """
    cap = LIMITS['msg_cap'] if cap is None else cap
    positive = sum(v for v in changes.values() if v > 0)
    negative = sum(-v for v in changes.values() if v < 0)
    scale_pos = (cap / positive) if positive > cap else 1.0
    scale_neg = (cap / negative) if negative > cap else 1.0
    if scale_pos == 1.0 and scale_neg == 1.0:
        return dict(changes)
    return dict((k, v * (scale_pos if v > 0 else scale_neg)) for k, v in changes.items())


def apply_message(state, text, now=None):
    """吃一条用户消息：判定 → 封顶 → 落到分值。返回 {'changed': n, 'distress': word}。"""
    stamp = now_ms(now)
    changes, distress_word = judge(text)
    changes = cap_deltas(changes)
    moved = 0
    for mid, delta in changes.items():
        if mid not in MOODS or not delta:
            continue
        before = state['values'][mid]
        after = clamp(before + delta)
        state['values'][mid] = after
        if after != before:
            moved += 1
    if distress_word:
        _, distress_snippet = find_distress(text)
        state['distressAt'] = stamp
        state['distressWord'] = distress_word
        state['distressSnippet'] = distress_snippet or ''
    state['messages'] = int(state.get('messages') or 0) + 1
    return {'changed': moved, 'distress': distress_word,
            'snippet': (state.get('distressSnippet') or '') if distress_word else ''}


def note_reply(state):
    state['replies'] = int(state.get('replies') or 0) + 1


# ---------------------------------------------------------------- 漂移 / 切换
def decay_values(values, ratio=None, noise=0.0, rng=random):
    ratio = LIMITS['decay_ratio'] if ratio is None else ratio
    out = {}
    for mid in MOOD_IDS:
        base = float(MOODS[mid]['baseline'])
        cur = float((values or {}).get(mid) or 0)
        out[mid] = clamp(cur + (base - cur) * ratio + (rng.random() * 2 - 1) * noise)
    return out


def transition(state, reason='periodic', now=None, force_margin=None):
    """候选分超过当前 + margin，且过了最短保持时间，才真的切换。"""
    stamp = now_ms(now)
    candidate = argmax(state['values'])
    current = state['current'] if state['current'] in MOODS else candidate
    if candidate == current:
        return {'switched': False, 'from': current, 'to': current}
    margin = LIMITS['margin'] if force_margin is None else force_margin
    enough = state['values'][candidate] >= state['values'][current] + margin
    held = stamp - int(state.get('lastSwitchAt') or 0) >= LIMITS['min_hold_ms']
    if not (enough and held):
        return {'switched': False, 'from': current, 'to': current, 'enough': enough, 'held': held}
    state['current'] = candidate
    state['lastSwitchAt'] = stamp
    state['history'].append({'at': stamp, 'from': current, 'to': candidate, 'reason': reason})
    if len(state['history']) > LIMITS['history_max']:
        state['history'] = state['history'][-LIMITS['history_max']:]
    return {'switched': True, 'from': current, 'to': candidate}


def periodic(state, now=None, rng=random):
    """一次周期判定：回落 + 扰动 + 当天活跃度加成，再试切换。"""
    stamp = now_ms(now)
    state['values'] = decay_values(state['values'], noise=LIMITS['noise'], rng=rng)
    active = int(state.get('messages') or 0)
    if active >= LIMITS['active_messages']:
        state['values']['focused'] = clamp(state['values']['focused'] + 4)
        state['values']['tired'] = clamp(state['values']['tired'] + min(6, active))
    elif active >= 3:
        state['values']['focused'] = clamp(state['values']['focused'] + 2)
        state['values']['tired'] = clamp(state['values']['tired'] + 2)
    state['messages'] = 0
    state['lastPeriodicAt'] = stamp
    state['nextPeriodicMs'] = int(rand_period(rng))
    return transition(state, 'periodic', now=now)


def periodic_if_due(state, now=None):
    stamp = now_ms(now)
    if stamp - int(state.get('lastPeriodicAt') or 0) >= int(state.get('nextPeriodicMs') or 0):
        return periodic(state, now=now)
    return None


# ---------------------------------------------------------------- 表现
def ranked(state):
    out = []
    for mid in MOOD_IDS:
        out.append({'id': mid, 'label': MOODS[mid]['label'],
                    'value': round(float(state['values'].get(mid) or 0), 1)})
    out.sort(key=lambda item: -item['value'])
    return out


def blend(state):
    rows = ranked(state)
    top = rows[0]['value']
    mixed = [r for r in rows[1:] if top - r['value'] < LIMITS['blend_gap']]
    return rows[0], mixed[:LIMITS['blend_max'] - 1]


def blend_label(state):
    primary, mixed = blend(state)
    if not mixed:
        return primary['label']
    if len(mixed) == 1:
        return '%s里掺着%s' % (primary['label'], mixed[0]['label'])
    return '%s混着%s' % (primary['label'], '、'.join(m['label'] for m in mixed))


def strength(state, damped=False):
    """三档强度，不报分值。damped=True（群聊）时整体降一档。"""
    primary, _ = blend(state)
    gap = primary['value'] - float(MOODS[primary['id']]['baseline'])
    level = '很重' if gap >= 25 else ('挺明显' if gap >= 12 else '刚起')
    if damped:
        level = {'很重': '挺明显', '挺明显': '刚起', '刚起': '刚起'}[level]
    return level


def distress_live(state, now=None):
    stamp = now_ms(now)
    at = int(state.get('distressAt') or 0)
    return bool(at) and (stamp - at) < LIMITS['distress_window_ms']


def render(state, kind='group', is_owner=False, now=None, group_damping=True):
    """把当前心情渲染成一段注入文本（≤900 字）。

    - 痛苦信号在场：只给停止表演那一段
    - 群聊 + 非主人 + 亲密类心情：换成不点名的中性说法，并明说别表现给群友
    - 其余：心情名 + 混合 + 三档强度 + 行为倾向 + 分寸
    """
    if distress_live(state, now):
        return DISTRESS_BLOCK

    primary, mixed = blend(state)
    mood_id = primary['id']
    label = primary['label']
    hint = MOODS[mood_id]['hint']
    in_group = kind == 'group'

    intimate_hidden = in_group and not is_owner and mood_id in INTIMATE
    if intimate_hidden:
        neutral = INTIMATE_GROUP.get(mood_id) or {'label': label, 'hint': hint}
        label = neutral['label']
        hint = neutral['hint']

    damped = in_group and group_damping
    level = strength(state, damped=damped)

    if intimate_hidden:
        headline = '现在是「%s」，%s。' % (label, level)
    elif mixed:
        others = '、'.join('「%s」' % m['label'] for m in mixed)
        headline = '现在是「%s」里掺着%s，%s。' % (label, others, level)
    else:
        headline = '现在是「%s」，%s。' % (label, level)

    lines = ['【当前心情】', headline, '倾向：' + hint]
    if intimate_hidden:
        lines.append('这条是对群友说的：按平常语气，不撒娇、不说亲密话。')
    if in_group and group_damping:
        lines.append('群里收着点：情绪比私聊淡一档。')
    lines.append('')
    lines.append(BOUNDARY)
    return '\n'.join(lines)


def describe(state, now=None):
    """/心情 用的人话状态（只给主人看）。"""
    stamp = now_ms(now)
    rows = ranked(state)
    primary, mixed = blend(state)
    lines = ['现在是「%s」，%s。' % (blend_label(state), strength(state))]
    lines.append('分值：' + ' / '.join('%s %.0f' % (r['label'], r['value']) for r in rows[:5]))
    since = stamp - int(state.get('lastSwitchAt') or 0)
    if state.get('lastSwitchAt'):
        lines.append('距上次换心情：%s' % spell(since))
    left = int(state.get('lastPeriodicAt') or 0) + int(state.get('nextPeriodicMs') or 0) - stamp
    lines.append('距下次判定：约 %s' % spell(max(0, left)))
    history = (state.get('history') or [])[-5:]
    if history:
        lines.append('最近：')
        for item in history:
            when = time.strftime('%m-%d %H:%M', time.localtime((item.get('at') or 0) / 1000))
            lines.append('  %s %s → %s' % (
                when,
                MOODS.get(item.get('from'), {}).get('label', item.get('from')),
                MOODS.get(item.get('to'), {}).get('label', item.get('to'))))
    else:
        lines.append('还没换过心情。')
    return '\n'.join(lines)


def spell(ms):
    minutes = max(0, int(round((ms or 0) / 60000.0)))
    if minutes < 1:
        return '不到 1 分钟'
    if minutes < 60:
        return '%d 分钟' % minutes
    hours, rest = divmod(minutes, 60)
    return '%d 小时%s' % (hours, (' %d 分' % rest) if rest else '')
