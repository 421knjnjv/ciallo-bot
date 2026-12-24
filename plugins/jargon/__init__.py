# -*- coding: utf-8 -*-
"""黑话词库：从群聊里学「别人看不懂的词」，按群隔离，注入给模型。

数据格式和 brain 时代兼容：
    {"items": [{"term": "蚌埠住了", "meaning": "绷不住了", "gid": "123", "weight": 1}]}

学习不是每句都学：每个群攒够 learn_every 条再让模型抽一次（最多 3 个），
抽出来的词按群记，别的群不会串味。
"""
import json
import os
import re
import tempfile
import threading
import time

from core.plugin import Plugin
from core.persona_card.state import state_path
from core.policy import ineligible_for_learning
from core.tasks import TaskBusy

BAD = re.compile(r'http|www\.|@\d|[\d]{6,}')
PROMPT = ('下面是一个 QQ 群的真实聊天片段。找出其中别人可能看不懂的黑话/新词/圈内梗（最多 3 个），'
          '给出简短含义。返回 JSON 数组，例如 [{"term":"蚌埠住了","meaning":"绷不住了"}]，没有就返回 []。')


def parse_items(raw):
    """从模型输出里抠出 [{term, meaning}]，脏东西丢掉。"""
    if not raw:
        return []
    start, end = raw.find('['), raw.rfind(']')
    if start < 0 or end <= start:
        return []
    try:
        items = json.loads(raw[start:end + 1])
    except ValueError:
        return []
    out = []
    for item in items[:5]:
        if not isinstance(item, dict):
            continue
        term = str(item.get('term') or '').strip()
        meaning = str(item.get('meaning') or '').strip()
        if not term or not meaning or len(term) > 12 or len(meaning) > 40:
            continue
        if BAD.search(term) or BAD.search(meaning):
            continue
        out.append({'term': term, 'meaning': meaning})
    return out


def _term_key(term):
    """同群判重用：去空白、忽略大小写，避免 dsh/DSH、lora/LoRA 再进两条。"""
    return re.sub(r'\s+', '', str(term or '')).lower()


class JargonPlugin(Plugin):
    name = 'jargon'
    description = '黑话词库：从群聊里学、按群注入'
    version = '0.1'
    needs = ('llm:raw',)

    def setup(self):
        conf = self.cfg('jargon', {}) or {}
        self.file = state_path(self.ctx, conf.get('file'), 'jargon.json',
                               legacy=conf.get('file') or './data/jargon.json')
        self.every = int(conf.get('learn_every') or 40)
        self.limit = int(conf.get('limit') or 8)
        self.max_items = int(conf.get('max_items') or 1000)
        self.enabled = bool(conf.get('enabled', True))
        self.data = self.load()
        self.jargon = self.data          # console 的 /api/jargon 读这个
        self.buf = {}
        self.lock = threading.RLock()
        self.on('message', self.on_message, priority=80)
        self.command(['/黑话'], self.cmd_jargon, scope='private')
        self.provide('jargon', self)
        self.logger.info('黑话词库：%d 条', len(self.data.get('items') or []))

    # ---------- 存取 ----------
    def load(self):
        try:
            with open(self.file, encoding='utf-8') as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get('items'), list):
                return data
        except (OSError, ValueError):
            pass
        return {'items': []}

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.file) or '.', exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.file) or '.',
                                       prefix='.jargon', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self.data, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.file)
        except OSError as error:
            self.logger.warning('词库保存失败: %s', error)

    # ---------- 人工编辑 ----------
    def export_items(self):
        out = []
        for index, item in enumerate(self.data.get('items') or []):
            if not isinstance(item, dict):
                continue
            out.append({
                'index': index,
                'term': str(item.get('term') or ''),
                'meaning': str(item.get('meaning') or ''),
                'gid': str(item.get('gid') or ''),
                'weight': float(item.get('weight') or 1),
                'aliases': list(item.get('aliases') or []),
                'variants': [{'gid': str(v.get('gid') or ''), 'meaning': str(v.get('meaning') or '')}
                             for v in (item.get('variants') or []) if isinstance(v, dict)],
            })
        out.sort(key=lambda row: (-row['weight'], row['term']))
        return out

    def update(self, index, term=None, meaning=None, aliases=None):
        with self.lock:
            pool = self.data.get('items') or []
            try:
                index = int(index)
            except (TypeError, ValueError):
                return {'ok': False, 'error': '序号不对'}
            if index < 0 or index >= len(pool):
                return {'ok': False, 'error': '这个词条不存在'}
            item = pool[index]
            if term is not None:
                text = str(term).strip()
                if not text:
                    return {'ok': False, 'error': '词条名不能为空'}
                item['term'] = text
            if meaning is not None:
                item['meaning'] = str(meaning).strip()
                # 人工改了主释义，就清掉按群的分义——否则那个群还在用旧的分义，
                # 改了等于没改（跨群匹配时 variants 优先）。
                if item.pop('variants', None):
                    self.logger.info('词条 %s 更新主释义，已清掉按群分义', item.get('term'))
            if aliases is not None:
                if isinstance(aliases, str):
                    aliases = re.split(r'[,，、\s]+', aliases)
                item['aliases'] = [str(x).strip() for x in aliases if str(x).strip()]
            self.save()
        self.logger.info('词条更新：%s', item.get('term'))
        return {'ok': True, 'index': index}

    def delete_item(self, index):
        with self.lock:
            pool = self.data.get('items') or []
            try:
                index = int(index)
            except (TypeError, ValueError):
                return {'ok': False, 'error': '序号不对'}
            if index < 0 or index >= len(pool):
                return {'ok': False, 'error': '这个词条不存在'}
            removed = pool.pop(index)
            self.save()
        self.logger.info('删除词条：%s', removed.get('term'))
        return {'ok': True, 'term': removed.get('term')}

    def merge_duplicates(self):
        """按词条名归一合并重复：权重相加，别名与变体取并集。"""
        with self.lock:
            pool = [x for x in (self.data.get('items') or []) if isinstance(x, dict)]
            groups, order = {}, []
            for item in pool:
                key = _term_key(item.get('term'))
                if not key:
                    continue
                if key not in groups:
                    groups[key] = [item]
                    order.append(key)
                else:
                    groups[key].append(item)
            merged = 0
            out = []
            for key in order:
                bucket = groups[key]
                if len(bucket) == 1:
                    out.append(bucket[0])
                    continue
                merged += len(bucket) - 1
                keep = dict(max(bucket, key=lambda x: float(x.get('weight') or 1)))
                keep['weight'] = round(sum(float(x.get('weight') or 1) for x in bucket), 2)
                terms = {_term_key(keep.get('term'))}
                aliases = [str(x) for x in (keep.get('aliases') or [])]
                variants = list(keep.get('variants') or [])
                meaning = str(keep.get('meaning') or '')
                for item in bucket:
                    for name in [item.get('term')] + list(item.get('aliases') or []):
                        name = str(name or '').strip()
                        if name and _term_key(name) not in terms:
                            terms.add(_term_key(name))
                            aliases.append(name)
                    for variant in item.get('variants') or []:
                        if not any(str(v.get('meaning')) == str(variant.get('meaning')) for v in variants):
                            variants.append(variant)
                    extra = str(item.get('meaning') or '').strip()
                    if extra and extra not in meaning:
                        meaning = (meaning + '；' + extra)[:200]
                if aliases:
                    keep['aliases'] = aliases
                if variants:
                    keep['variants'] = variants
                keep['meaning'] = meaning
                out.append(keep)
            self.data['items'] = out
            self.save()
        if merged:
            self.logger.info('合并重复词条 %d 条', merged)
        return {'ok': True, 'merged': merged, 'left': len(out)}

    # ---------- 注入 ----------
    def lookup(self, term, gid=None):
        """按词条名查一条（本群的优先，其次全局），给梗百科这类插件复用。"""
        name = str(term or '').strip()
        if not name:
            return None
        target = _term_key(name)
        global_item = None
        for item in self.data.get('items') or []:
            names = [item.get('term')] + list(item.get('aliases') or [])
            if not any(_term_key(n) == target for n in names):
                continue
            owner = str(item.get('gid') or '')
            if owner and gid is not None and owner == str(gid):
                return item
            if not owner:
                global_item = global_item or item
        return global_item

    def meaning_for(self, item, gid=None):
        """优先用本群自己的释义（variants）；其他群私有词条只匹配词名，不回退其私有释义。"""
        if not isinstance(item, dict):
            return ''
        if gid is not None:
            target = str(gid).strip()
            for variant in item.get('variants') or []:
                if str(variant.get('gid') or '').strip() == target:
                    text = str(variant.get('meaning') or '').strip()
                    if text:
                        return text
            owner = str(item.get('gid') or '').strip()
            if owner and not bool(item.get('public')) and owner != target:
                return ''
        return str(item.get('meaning') or '')

    def match(self, gid, text, limit=None):
        """本地检索：跨群匹配全部词条（V10），只返回窗口里真的出现的词条名或别名。

        跨群命中的私有词条只保留词名，释义由 meaning_for 按群隔离，不泄露他群私有释义。
        """
        body = str(text or '').lower()
        if not body:
            return []
        items = [x for x in (self.data.get('items') or []) if x.get('term')]
        limit = self.limit if limit is None else int(limit)
        hits = []
        for item in items:
            names = [item.get('term')] + list(item.get('aliases') or [])
            used = ''
            for name in names:
                key = str(name or '').strip().lower()
                if key and key in body:
                    used = key
                    break
            if not used:
                continue
            hits.append((len(used), float(item.get('weight') or 1), item))
        hits.sort(key=lambda row: (-row[0], -row[1]))
        return [row[2] for row in hits[:limit]]

    def jargon_block(self, gid=None, text=''):
        """注入用的黑话清单：只放当前窗口里匹配到的词条，不做权重垫底。

        weight 现在只用于「同一批命中里谁在前」和淘汰旧词，不再决定注入什么。
        """
        picked = self.match(gid, text)
        if not picked:
            return ''
        lines = []
        for x in picked:
            meaning = self.meaning_for(x, gid)[:80]
            if not meaning:
                # 其他群私有词条：允许跨群识别词名，但不把他群私有释义注入本群。
                continue
            lines.append('- %s：%s' % (x['term'], meaning))
        if not lines:
            return ''
        return '【群里的黑话】\n' + '\n'.join(lines)

    # ---------- 学 ----------
    def on_message(self, payload):
        if not self.enabled or not payload or payload.get('kind') != 'group':
            return None
        if (self.cfg('memory.v2_learning', False)
                and getattr(self.ctx.get('memory'), 'backend', None) == 'sqlite'):
            return None
        if ineligible_for_learning(payload):
            return None
        text = str(payload.get('text') or '').strip()
        if len(text) < 2 or text.startswith('/'):
            return None
        gid = str(payload.get('group_id') or '')
        if not gid:
            return None
        lines = self.buf.setdefault(gid, [])
        lines.append('%s: %s' % (payload.get('nickname') or '?', text[:100]))
        if len(lines) < self.every:
            return None
        sample = lines[-40:]
        self.buf[gid] = []
        # 黑话抽取是有界后台模型任务：不阻塞消息总线，队列满时丢弃本批（缓冲已由新消息继续累计）。
        submitted = self.submit_task('model', self._learn_bg, gid, sample)
        if not submitted:
            self.logger.info('黑话学习队列已满或不可用（%s），跳过本批', submitted.reason)
        return None

    def _learn_bg(self, gid, lines):
        try:
            self.learn(gid, lines, background=True)
        except Exception as error:
            self.logger.warning('黑话学习后台任务异常: %s', type(error).__name__)

    def learn(self, gid, lines, background=False):
        try:
            raw = self.model_request(
                self.ctx.get('llm:raw'),
                {'model': self.cfg('llm.model') or 'deepseek-chat',
                 'messages': [{'role': 'system', 'content': PROMPT},
                              {'role': 'user', 'content': chr(10).join(lines)}],
                 'temperature': 0.3, 'max_tokens': 200}, kind='jargon')
            text = raw['choices'][0]['message']['content']
        except TaskBusy as error:
            self.logger.info('黑话抽取模型繁忙，跳过（%s）', error.reason)
            return 0
        except Exception as error:
            self.logger.warning('黑话抽取失败: %s', error)
            return 0
        items = parse_items(text)
        if not items:
            return 0
        added = 0
        with self.lock:
            pool = self.data.setdefault('items', [])
            index = {(str(x.get('gid')), _term_key(x.get('term'))): x for x in pool}
            global_index = {}
            for entry in pool:
                if entry.get('gid'):
                    continue
                for name in [entry.get('term')] + list(entry.get('aliases') or []):
                    global_index[_term_key(name)] = entry
            for item in items:
                tk = _term_key(item['term'])
                key = (str(gid), tk)
                if key in index:
                    old = index[key]
                    old['weight'] = float(old.get('weight') or 1) + 1
                    if item['meaning'] and item['meaning'] not in str(old.get('meaning') or ''):
                        old['meaning'] = (str(old.get('meaning') or '') + '；' + item['meaning'])[:120]
                    continue
                if tk in global_index:
                    old = global_index[tk]
                    old['weight'] = float(old.get('weight') or 1) + 1
                    variants = old.setdefault('variants', [])
                    if item['meaning'] and item['meaning'] not in str(old.get('meaning') or '') \
                            and all(str(v.get('meaning') or '') != item['meaning'] for v in variants):
                        variants.append({'gid': str(gid), 'meaning': item['meaning'], 'weight': 1})
                    continue
                pool.append({'term': item['term'], 'meaning': item['meaning'],
                             'gid': str(gid), 'weight': 1, 'ts': int(time.time())})
                added += 1
            if len(pool) > self.max_items:
                # 先淘汰权重最低、最旧的；新词时间戳新，同权重也会排在后面，不会被立刻裁掉
                pool.sort(key=lambda x: (float(x.get('weight') or 1), float(x.get('ts') or 0)))
                del pool[:len(pool) - self.max_items]
            if added:
                self.save()
        if added:
            self.logger.info('学到 %d 个黑话（群 %s）', added, gid)
        return added

    # ---------- 命令 ----------
    def cmd_jargon(self, payload, rest):
        arg = (rest or '').strip()
        if arg.startswith('记'):
            body = arg[1:].strip()
            if '=' in body:
                term, meaning = [x.strip() for x in body.split('=', 1)]
            elif '：' in body:
                term, meaning = [x.strip() for x in body.split('：', 1)]
            else:
                return '用法：/黑话 记 蚌埠住了=绷不住了'
            if not term or not meaning:
                return '词和意思都要写'
            with self.lock:
                pool = self.data.setdefault('items', [])
                existing = next((x for x in pool
                                 if not x.get('gid') and any(
                                     _term_key(n) == _term_key(term)
                                     for n in [x.get('term')] + list(x.get('aliases') or []))), None)
                if existing is not None:
                    existing['weight'] = float(existing.get('weight') or 1) + 2
                    existing['ts'] = int(time.time())
                    if meaning not in str(existing.get('meaning') or ''):
                        existing['meaning'] = (str(existing.get('meaning') or '') + '；' + meaning)[:120]
                else:
                    pool.append({'term': term[:12], 'meaning': meaning[:40], 'gid': '',
                                 'weight': 2, 'ts': int(time.time())})
                self.save()
            return '记下了：%s = %s' % (term, meaning)
        if arg.startswith('忘'):
            term = arg[1:].strip()
            with self.lock:
                before = len(self.data.get('items') or [])
                self.data['items'] = [x for x in (self.data.get('items') or [])
                                      if x.get('term') != term]
                after = len(self.data['items'])
            if after < before:
                self.save()
                return '删了 %d 条「%s」' % (before - after, term)
            return '没找到「%s」' % term
        items = self.data.get('items') or []
        if not items:
            return '词库还是空的，攒够 %d 条群聊我自学' % self.every
        items = sorted(items, key=lambda x: -float(x.get('weight') or 1))[:15]
        return '黑话 %d 条（显示前 %d）：\n' % (len(self.data['items']), len(items)) + \
               '\n'.join('· %s = %s' % (x['term'], str(x.get('meaning'))[:30]) for x in items)


PLUGIN = JargonPlugin
