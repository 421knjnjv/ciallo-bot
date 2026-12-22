# -*- coding: utf-8 -*-
"""轻量执行体：/agent <任务>，用工具在几秒内把一件小事办完。

和 /dsh 的分工：
  · /agent 是框架里的工具循环，白名单就下面这几个，快、只读为主；
  · /dsh 是真去服务器上跑 DSH，慢、能改东西、要提权。
工具登记成 danger=high + scope=private，所以闲聊时 persona 不会自己去调。
"""
import time

from core.agent import Agent
from core.plugin import Plugin
from core.policy import trusted_actor
from core.redact import redact
from core.tasks import TaskBusy
from core.tools import Tool
from core.turn import actor as turn_actor, external as turn_external

SYSTEM = ('你是机器人的执行体，仅接受已认证操作者的任务。可以用工具查东西，'
          '查到什么就说什么，查不到就说查不到，不要编。')


class AgentPlugin(Plugin):
    name = 'agent'
    description = '轻量执行体'
    version = '0.1'
    needs = ('llm:tools', 'sender')

    def setup(self):
        self.max_steps = int(self.cfg('agent.max_steps') or 5)
        self.tools = []
        self._register('agent_time', '现在几点', {}, self.t_time)
        self._register('agent_sysinfo', '服务器状态（硬盘/内存/开机时长）', {}, self.t_sysinfo)
        self._register('agent_balance', '查 API 余额', {}, self.t_balance)
        self._register('agent_recall', '翻旧事：在长期记忆里搜关键词',
                       {'query': {'type': 'string', 'description': '关键词'}}, self.t_recall)
        self._register('agent_brief', '生成一份早报内容', {}, self.t_brief)
        self._register('agent_search', '联网搜一下',
                       {'query': {'type': 'string', 'description': '搜索词'}}, self.t_search)
        self.command(['/agent'], self.cmd_agent, scope='private', sensitive=True,
                     authority=True)
        self.logger.info('执行体就绪（%d 个工具）', len(self.tools))

    def _register(self, name, desc, props, handler):
        tool = Tool(name=name, description=desc,
                    parameters={'type': 'object', 'properties': props or {}},
                    handler=handler, danger='high', scope='private')
        self.register_tool(tool)
        self.tools.append(name)

    # ---------- 工具 ----------
    def t_time(self):
        return time.strftime('%Y-%m-%d %H:%M:%S %A（北京时间）', time.localtime())

    def t_sysinfo(self):
        morning = self.ctx.get('morning')
        return morning.sysinfo() if morning is not None else '取不到'

    def t_balance(self):
        morning = self.ctx.get('morning')
        return morning.balance() if morning is not None else '取不到'

    def t_recall(self, query=''):
        memory = self.ctx.get('memory')
        if memory is None:
            return '记忆没启用'
        return memory.search_text(query, 5)

    def t_search(self, query=''):
        search = self.ctx.get('websearch')
        if search is None:
            return '搜索没启用'
        result = search.search(query)
        if result:
            # 直接调用搜索也属于引入外部资料：本轮后续高权限动作降权。
            turn_external.set(True)
        return result or '没搜到'

    def t_brief(self):
        morning = self.ctx.get('morning')
        return morning.build() if morning is not None else '取不到'

    # ---------- 命令 ----------
    def cmd_agent(self, payload, rest):
        # 启动后台线程前再次验证可信主体：群消息/非主人/外部引用/身份缺失一律拒绝。
        if trusted_actor(self.ctx, payload) is None:
            self.logger.warning('拒绝未授权 /agent 调用')
            return '这条命令只能在主人私聊里用'
        task = (rest or '').strip()
        if not task:
            return '用法：/agent <任务>，比如 /agent 现在磁盘还剩多少'
        # /agent 属于后台模型任务：进入有界 model 队列，显式携带可信操作主体与会话。
        actor = trusted_actor(self.ctx, payload)
        context = self.tasks_manager().capture(actor=actor, external=False) if self.tasks_manager() else None
        submitted = self.submit_task('model', self._run, payload, task, context=context)
        if not submitted:
            self.logger.warning('执行体队列已满或不可用（%s），任务未启动', submitted.reason)
            return '现在后台任务太多了，等会儿再试。'
        return '收到，开始处理。'

    def _run(self, payload, task):
        if trusted_actor(self.ctx, payload) is None:
            self.logger.warning('拒绝未授权 /agent 后台任务')
            return
        raw_chat = self.ctx.get('llm:tools')
        def chat(messages, specs, **kwargs):
            return self.model_request(raw_chat, messages, specs, kind='agent', **kwargs)
        agent = Agent(chat, self.ctx.tools, max_steps=self.max_steps)
        service = self.ctx.get('persona_card')
        card = service.card if service else None
        messages = [{'role': 'system', 'content': SYSTEM},
                    {'role': 'user', 'content': task}]
        started = time.time()
        # 高权限工具只在可信主人私聊命令链路中可用；群消息/外部素材/身份缺失一律拒绝。
        token = turn_actor.set(trusted_actor(self.ctx, payload))
        ext_token = turn_external.set(False)
        try:
            text, trace = agent.run(messages, allowed=set(self.tools), scope='private')
        except TaskBusy as error:
            self.logger.info('执行体模型繁忙，已中止（%s）', error.reason)
            return
        finally:
            turn_actor.reset(token)
            turn_external.reset(ext_token)
        self.logger.info('执行体完成 %.1fs，工具 %d 次：%s', time.time() - started, len(trace),
                         ', '.join(t.get('tool') or '' for t in trace))
        fallback = '%s，任务没有完成。' % card.owner_title if card else '这事儿我没办成，换个说法再试试'
        self.reply(payload, redact(text) or fallback)


PLUGIN = AgentPlugin
