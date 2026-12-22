# -*- coding: utf-8 -*-
"""轻量风格审计：抓“客服总结式”回复，只记录，不自动改写。"""
import re


def clean(text):
    return re.sub(r'[\s\W_]+', '', str(text or '').lower())


def grams(text, n=2):
    body = clean(text)
    return {body[i:i + n] for i in range(max(0, len(body) - n + 1))}


def overlap(reply, previous):
    left, right = grams(reply), grams(previous)
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


OPENER = re.compile(r'^(看懂了|听懂了|懂了|嗯|哦|噢|对|确实|是啊|好|行|这|那|所以|也就是说|你是说|看来)[，,。！!、…\s]*')
SUMMARY_MARK = re.compile(r'^(看懂了|听懂了|你是说|也就是说|所以你|总结|总的来说|话说回来)')
STANCE = re.compile(
    r'[？?！!]|哈|笑死|草|离谱|可爱|差|烦|喜欢|讨厌|觉得|认为|感觉|'
    r'肯定|明明|什么鬼|也行|不行|谁敢|救命|服了|绝了|逆天|无语|难绷|绷不住|'
    r'最|太|我不同意|我不认'
)
ADVICE = re.compile(r'(建议|可以|应该|不如|试试|最好|记得|别一开始|先.*再|要.*才|得先|给它看|写.*规则|一次只)')


AGREE_TURN = re.compile(
    r'^(?:对|确实|是啊|也是|没错|有道理|同意|确实如此|是这个理)[，,。！!、…\s]*'
    r'.{0,30}?(?:不过|但是|但|只是|就是|可惜|然而)[，, \s]*')
FILLER_REWRITE = re.compile(r'(?:确实|但是|不过|所以说|也就是说|总的来说)')


def audit(reply, previous, recent=()):
    """返回 {summary, opener, overlap, stance, repeated, agree_turn, no_new_info}。

    只做检测和记录，不改写正文（避免用机械替换制造模板感）。
    - repeated: 与近期某条机器人回复观点/措辞高度重合（重复观点）
    - agree_turn: 附和 + 转折结构（「对…不过…」）
    - no_new_info: 相对上一句只是改写复述，几乎没有新增信息
    """
    text = str(reply or '').strip()
    prev = str(previous or '').strip()
    if not text:
        return {'summary': False, 'opener': False, 'overlap': 0.0, 'stance': False,
                'repeated': False, 'agree_turn': False, 'no_new_info': False}
    opener = bool(OPENER.match(text))
    ov = overlap(text, prev)
    stance = bool(STANCE.search(text))
    advice = bool(ADVICE.search(text))
    # 很短的反应句（草/嗯/好）不算总结
    short = len(clean(text)) <= 6
    summary = (
        not short
        and not stance
        and (
            (opener and ov >= 0.25)
            or bool(SUMMARY_MARK.match(text))
            or ('我认' in text and ov >= 0.25)
            or (advice and (ov >= 0.25 or len(clean(text)) >= 12))
            or (ov >= 0.55 and len(clean(prev)) >= 8)
        )
    )
    repeated = False
    for old in recent or ():
        old_text = str(old or '').strip()
        if not old_text or old_text == text:
            continue
        if overlap(text, old_text) >= 0.62 and len(clean(text)) >= 8:
            repeated = True
            break
    agree_turn = bool(AGREE_TURN.match(text)) and len(clean(text)) >= 8
    # 无新增信息的改写式回答：去掉附和开头和转折词后，几乎只是上一句的复述。
    core = AGREE_TURN.sub('', text)
    core = OPENER.sub('', core)
    no_new_info = bool(
        len(clean(text)) >= 8
        and prev
        and (overlap(core, prev) >= 0.6 or ov >= 0.62)
        and not re.search(r'[?？]', text)
        and not re.search(r'\d', text)
    )
    return {'summary': summary, 'opener': opener, 'overlap': round(ov, 3), 'stance': stance,
            'repeated': repeated, 'agree_turn': agree_turn, 'no_new_info': no_new_info}

BANNED = [
    (r'这句话我认(?!真)', '这句话确实'),
    (r'这个说法我认(?!真)', '这个说法确实'),
    (r'这个我认(?!真)', '这个确实'),
    (r'这句我认(?!真)', '这句确实'),
    (r'我认这个(?!真)', '这个确实'),
    (r'我认(?!真|为|识|输|错|同|可)', '确实'),
    (r'这条我不接(?!触|受|纳|收|通|近|管|手)', '这条不聊'),
    (r'这个我不接(?!触|受|纳|收|通|近|管|手)', '这个不聊'),
    (r'那个方向我不接(?!触|受|纳|收|通|近|管|手)', '那个方向不聊'),
    (r'我不接这个(?!触|受|纳|收|通|近|管|手)', '不聊这个'),
    (r'我不接(?!触|受|纳|收|通|近|管|手)', '不聊这个'),
    (r'这个我不跟(?!踪|进|随|风)', '这个不掺和'),
    (r'我不跟(?!踪|进|随|风)', '不掺和'),
]


def rewrite(text):
    """把明显的 AI 边界词换成口语；只换固定短语，不改内容。"""
    body = str(text or '')
    changed = []
    for pattern, repl in BANNED:
        body, count = re.subn(pattern, repl, body)
        if count:
            changed.append(repl)
    return body, changed

