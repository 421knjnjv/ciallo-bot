# -*- coding: utf-8 -*-
"""回复后处理：两段裁剪、回声开头、身份问答。

都是纯函数，方便 tests/test_editor.py 直接验，不碰网络和状态。
"""
import re

from .style import overlap

# 第二段里有这些才算「具体信息」，否则视为说教/附和，删掉。
CONCRETE = re.compile(
    r'(\d|https?://|代码|命令|参数|文件|路径|报错|日志|配置|步骤|端口|版本|'
    r'备份|安装|运行|测试|第[一二三四五]步|先.{0,12}再)')

ECHO = re.compile(r'^(嗯+|哦+|噢+|对|确实|是啊|也是|好|行|这个确实)[，,。！!、…\s～~]*')

def trim(text, previous=''):
    """把两段式回复压成一段；返回 (新文本, 改动原因列表)。"""
    body = str(text or '').strip()
    why = []
    if not body:
        return body, why

    paras = [part.strip() for part in re.split(r'\n\s*\n', body) if part.strip()]
    if len(paras) >= 2:
        rest = ' '.join(paras[1:])
        if CONCRETE.search(rest):
            body = ' '.join(paras)
            why.append('并两段')
        else:
            body = paras[0]
            why.append('删第二段')

    match = ECHO.match(body)
    if match and previous:
        rest = body[match.end():].strip()
        # 只有整句跟上一句高度重合时才当回声去掉开头，避免误删正常语气词。
        if len(rest) >= 4 and overlap(body, previous) >= 0.5:
            body = rest
            why.append('去回声开头')

    body = re.sub(r'[ \t]+\n', '\n', body).strip()
    return body, why


IDENTITY_OWNER = re.compile(
    r'^(?:请问)?(?:(?:你|您)(?:的)?主人(?:是谁|叫什么|叫啥|是哪位|哪位|是哪个|叫(?:什么|啥)?|谁)|'
    r'谁是(?:你|您)?(?:的)?主人)(?:呀|啊|呢|吗|嘛)?$')
IDENTITY_OWNER_NEG = re.compile(r'^(.{1,12}?)(?:是|算)(?:你|您)主人(?:吗|嘛|么|呀|啊)?$')
IDENTITY_SELF = re.compile(
    r'^(?:请问)?(?:你|您)(?:到底|究竟)?(?:是|叫)(?:谁|什么名字|啥名字|什么)(?:呀|啊|呢|吗)?$|'
    r'^(?:请问)?(?:你|您)(?:到底|究竟)?叫什么(?:名字)?(?:呀|啊|呢|吗)?$')
IDENTITY_ASKER = re.compile(
    r'^我(?:到底|究竟)?(?:是|叫)(?:谁|什么名字|啥名字)(?:呀|啊|呢|吗)?$')

QUOTE_SPAN = re.compile(
    r'(```[\s\S]*?```|`[^`]*`|「[^」]*」|『[^』]*』|“[^”]*”|‘[^’]*’|"[^"]*"|'
    r"(?<![A-Za-z0-9_])'[^'\n]*'(?![A-Za-z0-9_]))")
REPORTED = re.compile(r'(例如|比如|举例|例句|示例|小说|台词|对白|剧本|开头|那句|这句|引用|摘抄|原文|标题|作文|论文|代码|函数|变量)')
# 只白名单匹配礼貌词和机器人自己的名字；不再匹配任意 1-12 字 + 逗号/冒号。
POLITE_WORDS = ('请问', '那个', '诶', '喂', '你好', '嗨', '话说', '嗯', '哎')
# 转述/言说动词前缀：她说，/他问：/群里说，等；不得剥掉后当成直接提问。
REPORTED_PREFIX = re.compile(
    r'^[\u4e00-\u9fa5A-Za-z0-9_]{0,6}(?:说|问|问道|喊道|写道|讲|答|回复|提到|表示)[，,：:]')
# 身份否定/确认问句：「群友B是你主人吗」是明确问句，仍要纠正；
# 「我不是你主人」这类普通第一人称否定陈述不是身份提问，不得触发。
IDENTITY_OWNER_NEG_STATEMENT = re.compile(
    r'^我(?:才|并|也|其实|本来|真的)?不(?:是|算|叫)(?:你|您)(?:的)?主人(?:呀|啊|呢|吗|嘛|哦|啦)?$')
# 多任务问句由 _identity_question 的逗号检查拦截（天气如何，你是谁）。


def _clean_names(names):
    out = []
    for name in names or ():
        name = str(name or '').strip()
        if name and name not in out:
            out.append(name)
    return sorted(out, key=len, reverse=True)


def _identity_question(question, self_names=(), self_name=''):
    """只在明确的整句身份询问上返回清理后的问句；引号/转述/示例/多问题返回空串。"""
    raw = re.sub(r'@\S+', ' ', str(question or '')).strip()
    if not raw or len(raw) > 40:
        return ''
    if raw.count('？') + raw.count('?') > 1 or re.search(r'(另外|还有|顺便|而且|以及|然后)', raw):
        return ''
    if REPORTED.search(raw):
        return ''
    if QUOTE_SPAN.search(raw):
        return ''
    body = re.sub(r'[\s]+', '', raw)
    # 无任何疑问标记的陈述句（如「群友B是你主人。」「群友B是你主人」）不是身份提问。
    if not ('?' in raw or '？' in raw or re.search(r'(?:吗|嘛|么|呢|谁|什么|啥|哪|几|多少)', body)):
        return ''
    if REPORTED_PREFIX.match(body):
        return ''
    # 白名单：礼貌词 + 当前机器人自己的名字（仅在这些词后带标点/空白/句首时剥离）。
    names = _clean_names(list(self_names or ()) + ([self_name] if self_name else []))
    changed = True
    while changed:
        changed = False
        for word in names:
            if body.startswith(word):
                rest = body[len(word):]
                if not rest or rest[0] in '，,：:！!？? ':
                    body = rest.lstrip('，,：:！! ')
                    changed = True
                    break
        if changed:
            continue
        for word in POLITE_WORDS:
            if body.startswith(word):
                rest = body[len(word):]
                body = rest.lstrip('，,：:！! ')
                changed = True
                break
    # 剥离称呼后仍带逗号，说明是逗号连接的多任务问句（天气如何，你是谁）。
    if re.search(r'[，,]', body):
        return ''
    body = re.sub(r'[？?！!。.~～…]+$', '', body)
    # 只允许整句匹配，避免句中任意位置出现「你是谁」就触发。
    return body


def identity(question, reply, owner_name='', asker='', self_name='', kind='group',
             self_names=(), audience='', addressed_elsewhere=None, card=None, is_owner=False):
    """身份类问题直接给确定答案，不让模型在窗口里瞎串人。

    只处理明确向机器人提出的整句身份问题；引号内的话、转述、小说对白、
    示例、代码以及多问题回复一律不覆盖。群聊里指向他人的问题不纠正。
    """
    text = str(reply or '').strip()
    q = _identity_question(question, self_names=self_names, self_name=self_name)
    if card:
        title = card.owner_title
        for alias in sorted((title, *card.fields.get('owner_aliases', ())), key=len, reverse=True):
            q = q.replace('的' + alias, '的主人').replace('你' + alias, '你主人')
    if not q:
        return text, []
    # 结合明确受话人/路由结果：群聊中指向其他人（或继承指向他人）的问题不纠正。
    if kind == 'group':
        if addressed_elsewhere or (audience and audience != 'me'):
            return text, []
    # 多问题或带追问的回复不整条覆盖，避免把其它问题的答案一起吃掉。
    # 单句末尾的一个终结标点（。/！）不算多句。
    bare = re.sub(r'[。！!~～…\.]+$', '', text)
    if re.search(r'[?？]', bare) or len(re.findall(r'[。！!\n]', bare)) >= 1:
        return text, []
    if IDENTITY_OWNER.fullmatch(q):
        # 回答里带逗号连接的其他任务时不整条覆盖（甲，管理员呀）。
        if text.count('，') + text.count(',') >= 1 and not re.match(
                r'^我主人是[^，,。！!]{1,20}[。！!~～]*$', text):
            return text, []
        if card:
            answer = '是你，%s。' % title if is_owner and kind == 'private' else (owner_name or title) + '。'
        elif kind == 'private':
            answer = '就是主人你呀～'
        else:
            answer = ('我主人是 %s 呀～' % owner_name) if owner_name else '就是主人呀～'
        return answer, ['身份纠正']
    if IDENTITY_OWNER_NEG_STATEMENT.fullmatch(q):
        return text, []
    match = IDENTITY_OWNER_NEG.fullmatch(q)
    if match and not match.group(1).startswith(('我', '俺', '本人')):
        if text.count('，') + text.count(',') >= 1 and not re.match(
                r'^(?:不是呀|我主人是)[^，,。！!]{0,24}[。！!~～]*$', text):
            return text, []
        if card:
            owner_display = owner_name or title
            return '是%s。' % owner_display, ['身份纠正']
        if kind == 'private':
            return '就是主人你呀～', ['身份纠正']
        if owner_name and owner_name in q:
            return '我主人是 %s 呀～' % owner_name, ['身份纠正']
        if match.group(1):
            return (('不是呀，我主人是 %s～' % owner_name) if owner_name
                    else '不是呀～'), ['身份纠正']
    if IDENTITY_SELF.fullmatch(q):
        # 回答里带其它任务（逗号分隔的非身份内容）时不整条覆盖。
        if text.count('，') + text.count(',') >= 1 and not re.match(
                r'^我是[^，,。！!]{1,12}[。！!~～]*$', text):
            return text, []
        if card:
            return '%s是%s。' % (card.fields.get('self_reference') or '我', card.name), ['身份纠正']
        return '我是%s呀～' % (self_name or '机器人'), ['身份纠正']
    if IDENTITY_ASKER.fullmatch(q) and asker:
        return '你是%s呀～' % asker, ['身份纠正']
    return text, []
