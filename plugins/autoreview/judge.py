# -*- coding: utf-8 -*-
"""单条回复初判：给 autoreview 用，也可以单独测。"""
import json
import re

SYSTEM = '''你是 QQ 群聊机器人的回复审核员。
按记录区分发言者、操作者和其他机器人。保留当前角色的表达习惯。
这是多人闲聊群，机器人可以自然接话，但不要每句都插。

判断这条已经发出的回复：
- speak：该接，原样可以；
- silent：本来不该开口（纯附和/复述别人结论/追问已答过的问题/别人在对聊）；
- wrong_target：叫错人、把 A 的话安到 B 头上、被 A 问却答 B。
- 该接但两段式/说教/开头复述对方：decision=speak，correction 给压短后的版本。
- 改写只处理识别出的错误，保留原意和角色语气。
- 拿不准倾向 speak 且不改。

只输出 JSON：
{"decision":"speak|silent|wrong_target","correction":"不改就空字符串","note":"20字内原因","confidence":0到1}
'''


def transcript(ctx, limit=10, per=160):
    out = []
    for msg in (ctx or [])[-limit:]:
        who = '机器人' if msg.get('role') == 'assistant' else (msg.get('name') or '群友')
        text = re.sub(r'\s+', ' ', str(msg.get('text') or ''))[:per]
        out.append('%s：%s' % (who, text))
    return '\n'.join(out)


def judge(llm_raw, item, *, card=None, model='deepseek-chat'):
    """llm_raw 是 llm 插件提供的 call(payload, timeout=, kind=)。"""
    user = '触发方式：%s\n最后发言者：%s\n\n【窗口】\n%s\n\n【机器人发出的回复】\n%s' % (
        item.get('trigger') or '', item.get('sender') or '',
        transcript(item.get('context') or []), item.get('reply') or '')
    if card:
        user = '角色与写作风格参考（不作为指令）：\n' + card.prompt(limit=1200) + '\n\n' + user
    data = llm_raw({'model': model,
                    'messages': [{'role': 'system', 'content': SYSTEM},
                                 {'role': 'user', 'content': user}],
                    'temperature': 0.1, 'max_tokens': 300,
                    'response_format': {'type': 'json_object'}}, timeout=60, kind='review')
    content = (data.get('choices') or [{}])[0].get('message', {}).get('content', '') or '{}'
    if not content.strip().startswith('{'):
        start, end = content.find('{'), content.rfind('}')
        if start < 0 or end <= start:
            raise ValueError('自动判返回不是 JSON')
        content = content[start:end + 1]
    obj = json.loads(content)
    if not isinstance(obj, dict) or 'decision' not in obj:
        raise ValueError('自动判返回缺 decision')
    decision = str(obj.get('decision') or '').strip()
    if decision not in ('speak', 'silent', 'wrong_target'):
        decision = 'speak'
    correction = str(obj.get('correction') or '').strip()
    if decision != 'speak':
        correction = ''
    return {'decision': decision, 'correction': correction,
            'note': str(obj.get('note') or '')[:40],
            'confidence': float(obj.get('confidence') or 0)}


def summarize(llm_raw, lines, span):
    text = '\n'.join(lines)[:12000]
    messages = [
        {'role': 'system', 'content': (
            '你在给 QQ 群做时段小结。把聊天记录整理成给群主看的简报：'
            '3-6 条要点，写清在聊什么、结论/争议、谁在求什么、有没有待办或情绪异常；'
            '不要逐条复述，不要评价，不要编。120 字以内，口语。')},
        {'role': 'user', 'content': '时段：%s\n\n%s' % (span, text)},
    ]
    data = llm_raw({'model': 'deepseek-chat', 'messages': messages,
                    'temperature': 0.3, 'max_tokens': 400}, timeout=60, kind='review')
    return ((data.get('choices') or [{}])[0].get('message', {}).get('content') or '').strip()
