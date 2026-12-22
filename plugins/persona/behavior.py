"""One turn policy: stable preferences, current task, emotion and speaking intent.

Only trusted configuration and closed emotion enums become instructions. No
extra model call; classification is deliberately conservative.
"""
from dataclasses import dataclass
import re

from .social import current_distress, requests_space

DETAIL = re.compile(r'详细|完整|解释|分析|比较|区别|步骤|教程|怎么|如何|为什么|为啥|原因|原理|代码|配置|报错|帮我|方案|建议|举例|列出|总结|写一|翻译|计算|排查|修复|优化|备份|安装|复现|证明')
BRIEF = re.compile(r'简单回答|简短|一句话|只说结论')
# 闲聊/玩笑/分享/求助/严肃回应：保守识别，只影响本轮表达策略。
HELP = re.compile(r'帮我|帮忙|求助|怎么办|怎么修|怎么解决|教我|能帮|求个|求推荐|有没有办法|救救|卡住了|报错了')
JOKE = re.compile(r'哈哈|笑死|草|绷不住|难绷|梗|乐死|笑不活|离谱|什么鬼|[🤣😆😂]')
SERIOUS = re.compile(r'认真|正经说|严谨|很严重|崩溃|分手|去世|生病|住院|抑郁|撑不住|好难过|想哭|焦虑|失眠')
SHARE = re.compile(r'我(?:今天|刚刚|刚才|昨天|终于|也|又)|发现|安利|推荐|分享|记录一下|我的')
ACK_ONLY = re.compile(r'^[\s嗯哦啊哈嘿好对是行谢了收到明白.!！。~～?？]+$')


def anchor(payload):
    batch = payload.get('batch') or [payload]
    index = payload.get('_reply_anchor', len(batch)-1)
    return batch[index] if isinstance(index, int) and 0 <= index < len(batch) else batch[-1]


@dataclass(frozen=True)
class Profile:
    initiative: str = 'balanced'
    expressiveness: str = 'natural'
    detail: str = 'adaptive'

    @classmethod
    def load(cls, value):
        value = value if isinstance(value, dict) else {}
        def pick(key, choices, default):
            v = value.get(key)
            return v if v in choices else default
        return cls(pick('initiative', ('quiet', 'balanced', 'active'), 'balanced'),
                   pick('expressiveness', ('restrained', 'natural', 'playful'), 'natural'),
                   pick('detail', ('adaptive', 'brief', 'thorough'), 'adaptive'))

    def proactive_prompt(self):
        return {'restrained': '语气平实，别刻意卖萌。', 'natural': '像平常聊天。',
                'playful': '可以轻松俏皮，但不硬造梗。'}[self.expressiveness]

    def score(self, value):
        # Do not revive hard rejects or override group controls.
        return max(0., min(1., value + {'quiet': -.10, 'balanced': 0., 'active': .08}[self.initiative]))


@dataclass(frozen=True)
class TurnPolicy:
    depth: str
    may_silence: bool
    tone: str
    casual: bool
    continuing: bool
    expression: str
    serious: bool
    mode: str
    care: bool
    retry_silence: bool = False
    respect_space: bool = False
    intent: str = 'chat'

    @classmethod
    def build(cls, profile, payload, why='', plan=None):
        msg = anchor(payload)
        text = str(msg.get('text') or '')
        plan = plan or {}
        obs = msg.get('_emotion_observation') or {}
        continuing = bool((payload.get('_cognition') or {}).get('continuing'))
        tone = plan.get('tone') or ''
        # A channel's protection window can cover messages from unrelated people.
        # Keep a gentle style without treating every later message as a crisis.
        if tone == 'distress' and not obs.get('distress'):
            tone = 'protected'
        serious = plan.get('d_t') in ('serious_plain', 'repair_plain', 'restrained') or tone in ('distress', 'protected')
        directed_help = (obs.get('attributed_to') == 'self' and not obs.get('failed')
                         and not obs.get('out_of_order') and (obs.get('help_request') or obs.get('repair') or obs.get('distress')))
        distress = current_distress(msg)
        if distress:
            serious, tone = True, 'distress'
        space = requests_space(text)
        # 意图分类：求助/严肃优先；其余在玩笑、分享、闲聊之间保守区分。
        if serious or distress or directed_help or (HELP.search(text) and (payload.get('at_me') or why in ('at', 'followup'))):
            intent = 'help' if not (serious or distress) else 'serious'
        elif SERIOUS.search(text):
            intent, serious = 'serious', True
        elif JOKE.search(text):
            intent = 'joke'
        elif SHARE.search(text):
            intent = 'share'
        else:
            intent = 'chat'
        # 只有明确求助/严肃/图片/被点名长文才升级完整回答；闲聊和玩笑不因长句自动变成讲解。
        substantive = bool(directed_help or (DETAIL.search(text) and (payload.get('kind') == 'private' or payload.get('at_me') or why in ('at', 'followup') or intent in ('help', 'serious')))
                           or (continuing and intent in ('help', 'serious', 'share'))
                           or msg.get('images') or msg.get('forwards')
                           or (len(text) > (80 if profile.detail == 'brief' else 40) and intent in ('help', 'serious', 'share')))
        depth = 'complete' if substantive or serious or profile.detail == 'thorough' else 'short'
        if BRIEF.search(text) and tone != 'distress':
            depth = 'short'
        # Unknown or non-casual turns must never lose content in post-processing.
        casual = depth == 'short' and not substantive and not serious and len(text) <= 30 and not re.search(r'[?？]', text)
        # 非明确点名的低价值 followup 也允许沉默（短附和、无新信息、上一条是别的机器人回答）。
        low_value_followup = bool(
            continuing and why == 'followup' and not payload.get('at_me')
            and not msg.get('images') and not msg.get('forwards')
            and not directed_help and not distress
            and (ACK_ONLY.match(text) or (len(text.strip()) <= 8 and not re.search(r'[?？]', text)))
            and bool((payload.get('_cognition') or {}).get('other_bot_answer')))
        may_silence = payload.get('kind') == 'group' and (
            (why in ('gates', 'batch') and not payload.get('at_me') and not directed_help and not continuing)
            or low_value_followup)
        may_silence = space or (may_silence and not distress)
        retry = not may_silence and bool(DETAIL.search(text) or continuing or directed_help or distress or msg.get('images') or msg.get('forwards'))
        return cls(depth, may_silence, tone, casual, continuing, profile.expressiveness, serious,
                   plan.get('d_t') or '', bool(plan.get('care')), retry, space, intent)

    def prompt(self, emotion_text=''):
        lines = ['【本轮行为策略】', '身份与安全边界固定；下列只决定本轮表达，不改人设。']
        lines.append('先给结论，必要信息和步骤说完整；可以分段或列举。' if self.depth == 'complete' else '自然简短，有必要仍可补充信息。')
        lines.append('不要机械复述、硬加语气词或套用固定结尾。')
        # 不同场景的回应策略（保守版本）：闲聊优先具体反应，求助克制务实。
        if self.intent == 'help':
            lines.append('这是求助：先给能用的判断或步骤，别卖萌、别绕弯；不确定的部分直说，不编造。')
        elif self.intent == 'serious':
            lines.append('对方在认真或难过：语气克制、平实，先接住对方处境，不拿它开玩笑，也不淡化问题。')
        elif self.intent == 'joke':
            lines.append('这是玩笑或接梗：优先给一个具体的反应或顺着梗接一句，通常只接一个点，不追加原理、注意事项和总结。')
        elif self.intent == 'share':
            lines.append('对方在分享自己的事：先对具体细节给反应或问一句，不急着给建议、不写成总结。')
        else:
            lines.append('这是闲聊：优先给一个具体反应（小得意、好奇、嘴硬、被逗到或轻微嫌弃都行），通常只接一个点，可以不说满；'
                         '表情、颜文字和「喵」都是可选项，不强制每条都带；用具体场景细节表达可爱，不靠固定语气词。')
        if self.continuing:
            lines.append('结合前文理解指代，若已换题则不硬接。')
        if self.serious:
            lines.append('认真、平实地回应，不戏谑。')
        else:
            lines.append({'natural': '语气像平常聊天。', 'restrained': '表达平实，不刻意卖萌。', 'playful': '轻松话题可以俏皮，但不拿严肃问题开玩笑。'}[self.expression])
        if self.tone == 'protected':
            lines.append('保持温和，结合前文判断当前对象是否仍需支持；不要把无关发言误当成求救。')
        elif emotion_text:
            # Restrained profiles don't need the optional playful tone hint.
            if self.expression == 'restrained' and self.tone in ('light', 'micro_light'):
                lines.append('先答实际问题，语气平实，不强加玩笑。')
            else:
                lines.append(emotion_text)
        if self.care and not self.serious:
            lines.append('有实际需要时可以多一点关照，不索取情绪回应，不假装亲密。')
        if self.respect_space:
            lines.append('对方要求暂时不被打扰，保持沉默，只输出 <SILENT>。')
        elif self.may_silence:
            lines.append('若话题无关、已有回答、只是附和或没有自然内容可补充，只输出 <SILENT>，否则自然接话。')
            lines.append('沉默也是自然的一部分；没接住的话不必硬接，更不要复述对方的话再同意。')
        else:
            lines.append('本轮应回应，不输出 <SILENT>；无法回答时说明原因。')
        return '\n'.join(lines)

    def edit(self, text, question, mode):
        # Destructive regex trimming is opt-in legacy behavior, not the default.
        from .editor import trim
        if mode == 'off' or not self.casual:
            return text, []
        if mode == 'legacy':
            return trim(text, question)
        # Only remove literal duplicate paragraphs, preserving meaningful content.
        parts = re.split(r'\n\s*\n', text)
        if len(parts) > 1 and len(set(p.strip() for p in parts)) < len(parts):
            seen = set()
            kept = []
            for p in parts:
                if p.strip() not in seen:
                    kept.append(p)
                    seen.add(p.strip())
            return '\n\n'.join(kept), ['去重复段落']
        return text, []
