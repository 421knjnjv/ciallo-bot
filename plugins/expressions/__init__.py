# -*- coding: utf-8 -*-
"""表达学习插件：从群聊里学「这群人怎么说话」，按群隔离。"""
import json
import os
import tempfile
import threading

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.policy import ineligible_for_learning
from core.tasks import TaskBusy

PROMPT = ('下面是一个 QQ 群的真实聊天。总结 3 条这个群的人说话时常用的短句或口头禅，'
          '每条 12 字以内，只输出 JSON 数组，例如 ["行吧那就这样","确实有点离谱"]。不要解释。\n\n')


class ExpressionsPlugin(Plugin):
    name = 'expressions'
    description = '学习群里的说话方式'
    version = '0.1'
    needs = ('llm',)

    def setup(self):
        conf = self.cfg('expressions', {}) or {}
        self.file = state_path(self.ctx, conf.get('file'), 'expressions.json')
        self.every_n = int(conf.get('every') or 40)
        self.limit = int(conf.get('limit') or 6)
        self.data = self.load()
        self.buffer = {}
        self._lock = threading.RLock()
        self.provide('expressions', self)
        self.on('message', self.on_message, priority=300)

    def load(self):
        try:
            with open(self.file, encoding='utf-8') as handle:
                return json.load(handle)
        except Exception:
            return {'items': []}

    def save(self):
        with self._lock:
            os.makedirs(os.path.dirname(self.file) or '.', exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.file) or '.', prefix='.expr', suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    json.dump(self.data, handle, ensure_ascii=False, indent=1)
                os.replace(tmp, self.file)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def on_message(self, payload):
        if not payload or payload.get('kind') != 'group':
            return None
        if (self.cfg('memory.v2_learning', False)
                and getattr(self.ctx.get('memory'), 'backend', None) == 'sqlite'):
            return None
        if ineligible_for_learning(payload):
            return None
        text = (payload.get('text') or '').strip()
        if len(text) < 2:
            return None
        gid = payload.get('group_id')
        buf = self.buffer.setdefault(gid, [])
        buf.append(text[:120])
        if len(buf) >= self.every_n:
            sample = buf[-30:]
            self.buffer[gid] = []
            # 表达学习属于非关键后台模型任务：异步入有界 model 队列，不阻塞消息链；
            # 显式携带触发时的可信上下文，队列满时记录降级并保留缓冲下轮再学。
            result = self.submit_task('model', self._learn_bg, str(gid), sample)
            if not result:
                self.logger.info('表达学习队列已满或不可用（%s），本轮跳过', result.reason)
                # 保留最近的样本（有界），下轮满足条件再学。
                kept = (self.buffer.get(gid) or []) + sample
                self.buffer[gid] = kept[-30:]
        return None

    def _learn_bg(self, gid, lines):
        try:
            self.learn(gid, lines, background=True)
        except Exception as error:
            self.logger.warning('表达学习后台任务异常: %s', type(error).__name__)

    def learn(self, gid, lines, background=False):
        sample = '\n'.join('- ' + line for line in lines)
        llm = self.ctx.get('llm')
        try:
            # 统一模型并发闸门（后台任务上下文由 submit_task 携带）；繁忙时降级。
            raw = self.model_request(llm, [{'role': 'system', 'content': '你只输出 JSON。'},
                                           {'role': 'user', 'content': PROMPT + sample}],
                                     temperature=0.3, max_tokens=200, kind='expressions')
        except TaskBusy as error:
            self.logger.info('表达学习模型繁忙，跳过（%s）', error.reason)
            return
        except Exception as error:
            self.logger.warning('表达学习失败: %s', error)
            return
        start, end = raw.find('['), raw.rfind(']')
        if start < 0 or end <= start:
            return
        try:
            items = json.loads(raw[start:end + 1])
        except Exception:
            return
        # 后台 model worker 可并发执行不同群学习：数据更新与落盘统一加锁。
        with self._lock:
            pool = self.data.setdefault('items', [])
            texts = {str(x.get('text')) for x in pool}
            added = 0
            for item in items[:5]:
                text = str(item).strip()
                if not text or len(text) > 14 or text in texts:
                    continue
                pool.append({'text': text, 'gid': str(gid)})
                texts.add(text)
                added += 1
            if added:
                self.data['items'] = pool[-150:]
                self.save()
                self.logger.info('表达学习：群 %s 新增 %d 条', gid, added)

    def prompt_block(self, kind, key, limit=None):
        limit = limit or self.limit
        with self._lock:
            items = [x for x in (self.data.get('items') or []) if str(x.get('gid')) == str(key)]
        if not items:
            return ''
        lines = ['- ' + x['text'] for x in items[-limit:]]
        return '【这个群的人说话方式（可以借语气，别照抄）】\n' + '\n'.join(lines)


PLUGIN = ExpressionsPlugin
