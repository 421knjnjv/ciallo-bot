# -*- coding: utf-8 -*-
r"""称呼表：以 QQ 号为准，按群覆盖的叫人方式。

只对 \`scoped_groups\` 里的群生效；
其他群原样用群名片，不读这张表。
主人（persona.owner）在任何群都叫「主人」。

数据在配置指定的 names.file（默认 \`state/names.json\`），控制台「称呼」页可以手动增删改。
学习只产「候选」，永远不自动生效：候选攒够次数才出现在控制台，由人确认。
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

OWNER_NAME = '主人'

# 「甲某，……」「乙某：……」。只在名字后面紧跟标点时才算称呼，避免把整句开头当名字。
ADDR = re.compile(r'^[\s，,。.!！~～…：:、]*([\u4e00-\u9fa5A-Za-z0-9_]{1,6})[，,：:]')
STOP = {
    '在', '那', '这', '嗯', '哦', '好', '行', '我', '你', '他', '她', '它', '对', '就', '不',
    '没', '来', '去', '说', '是', '有', '也', '都', '还', '要', '能', '会', '让', '把', '被',
    '这个', '那个', '这样', '那样', '现在', '刚才', '然后', '所以', '但是', '不过', '其实',
    '反正', '就是', '可能', '应该', '大家', '我们', '你们', '他们', '咱们', '好的', '嗯嗯',
    '我觉得', '我想', '我说', '你看', '你说', '话说', '对了', '等下', '等等', '确实',
}
CANDIDATE_MIN_HITS = 2


class NamesPlugin(Plugin):
    name = 'names'
    description = '称呼表（QQ→叫法，可按群覆盖）'
    version = '0.2'

    def setup(self):
        conf = self.cfg('names', {}) or {}
        configured_scopes = [int(g) for g in (conf.get('scoped_groups') or []) if str(g).isdigit()]
        app = self.ctx.get('app')
        self.base = getattr(app, 'base', '') or ''
        path = conf.get('file') or 'state/names.json'
        self.path = state_path(self.ctx, path, 'names.json', legacy=os.path.join(self.base, path))
        self.owner = str(self.cfg('persona.owner') or '')
        self.lock = threading.RLock()
        self.state = self.load()
        if configured_scopes and not self.state.get('scoped_groups'):
            self.state['scoped_groups'] = configured_scopes
            self.save(self.state)
        self.seen = {}          # uid -> {'nick': 最近群名片, 'gid': 最近群, 'ts': 时间}
        self.last_speaker = {}  # gid -> uid，用来把「阿甲，」这类称呼归给上一位发言人
        self.dirty = False
        self.provide('names', self)
        self.on('message', self.observe, priority=300)
        self.every('flush', 30, self.flush)
        self.logger.info('称呼表：%d 条别名、%d 条候选，作用群 %s',
                         len(self.aliases()), len(self.pending()), self.scope())

    def teardown(self):
        try:
            self.flush()
        except Exception:
            self.logger.debug('候选落盘失败', exc_info=True)
        super().teardown()

    # ---------- 读写 ----------
    def defaults(self):
        return {
            'version': 2,
            'scoped_groups': [],
            'aliases': {},
            'candidates': {},
        }

    def load(self):
        data = None
        try:
            with open(self.path, encoding='utf-8') as handle:
                data = json.load(handle)
        except FileNotFoundError:
            data = None
        except Exception as error:
            self.logger.warning('称呼表读取失败，用默认值: %s', error)
            data = None
        state = self.defaults()
        if isinstance(data, dict):
            for key in ('version', 'scoped_groups', 'aliases', 'candidates'):
                if key in data:
                    state[key] = data[key]
        if not isinstance(state.get('scoped_groups'), list):
            state['scoped_groups'] = self.defaults()['scoped_groups']
        if not isinstance(state.get('aliases'), dict):
            state['aliases'] = {}
        if not isinstance(state.get('candidates'), dict):
            state['candidates'] = {}
        if not os.path.exists(self.path):
            self.save(state)
        return state

    def save(self, state=None):
        state = self.state if state is None else state
        folder = os.path.dirname(self.path) or '.'
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=folder, prefix='.names', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(state, handle, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self.dirty = False

    def flush(self):
        if not self.dirty:
            return
        with self.lock:
            self.save(self.state)

    def aliases(self):
        return self.state.get('aliases') or {}

    def candidates(self):
        return self.state.get('candidates') or {}

    def scope(self):
        return [int(g) for g in (self.state.get('scoped_groups') or []) if str(g).isdigit()]

    def scoped(self, gid):
        try:
            return int(gid) in self.scope()
        except (TypeError, ValueError):
            return False

    # ---------- 查 ----------
    def alias(self, uid, gid=None):
        """uid 在这套表里的叫法；没有就返回空串。群内覆盖优先于全局。"""
        entry = self.aliases().get(str(uid or ''))
        if not isinstance(entry, dict):
            return ''
        if gid is not None and self.scoped(gid):
            groups = entry.get('groups') or {}
            name = str(groups.get(str(gid)) or '').strip()
            if name:
                return name
        return str(entry.get('name') or '').strip()

    def display(self, uid, gid, fallback=''):
        """渲染上下文用：主人恒为「主人」；非作用群不读表；查不到回退群名片。"""
        uid = str(uid or '')
        if not uid:
            return fallback
        if self.owner and uid == self.owner:
            service = self.ctx.get('persona_card')
            return service.card.owner_title if service else OWNER_NAME
        if gid is None:
            return fallback
        if not self.scoped(gid):
            return fallback
        return self.alias(uid, gid) or fallback

    # ---------- 写 ----------
    def set(self, uid, name=None, gid=None):
        uid = str(uid or '').strip()
        if not uid.isdigit():
            return {'ok': False, 'error': 'QQ 号不对'}
        name = str(name or '').strip()
        with self.lock:
            aliases = dict(self.aliases())
            entry = dict(aliases.get(uid) or {})
            groups = dict(entry.get('groups') or {})
            if gid is None:
                if name:
                    entry['name'] = name
                else:
                    entry.pop('name', None)
            else:
                gid = str(gid).strip()
                if not gid.isdigit():
                    return {'ok': False, 'error': '群号不对'}
                if name:
                    groups[gid] = name
                else:
                    groups.pop(gid, None)
                entry['groups'] = groups
            if entry.get('name') or entry.get('groups'):
                aliases[uid] = entry
            else:
                aliases.pop(uid, None)
            state = dict(self.state)
            state['aliases'] = aliases
            self.state = state
            self.save(state)
        self.logger.info('称呼表更新：%s -> %r（群 %s）', uid, name, gid or '全局')
        return {'ok': True, 'uid': uid, 'name': name, 'gid': gid}

    def remove(self, uid, gid=None):
        return self.set(uid, '', gid)

    def add_scope(self, gid):
        gid = int(gid)
        with self.lock:
            scope = [g for g in self.scope() if g != gid] + [gid]
            state = dict(self.state)
            state['scoped_groups'] = scope
            self.state = state
            self.save(state)
        return {'ok': True, 'scoped_groups': scope}

    # ---------- 学习（只产候选） ----------
    def add_candidate(self, uid, gid, name, source='call'):
        uid = str(uid or '').strip()
        name = str(name or '').strip()
        gid = str(gid or '').strip()
        if not uid.isdigit() or not gid.isdigit() or not self.scoped(gid):
            return None
        if self.owner and uid == self.owner:
            return None
        if not (2 <= len(name) <= 8) or name in STOP:
            return None
        if name == self.alias(uid, gid):
            return None
        key = '%s:%s:%s' % (uid, gid, name)
        now = time.time()
        with self.lock:
            cands = dict(self.candidates())
            item = dict(cands.get(key) or {})
            item.update({'uid': uid, 'gid': gid, 'name': name})
            item.setdefault('source', source)
            item['hits'] = int(item.get('hits') or 0) + 1
            item['first'] = item.get('first') or now
            item['last'] = now
            cands[key] = item
            state = dict(self.state)
            state['candidates'] = cands
            self.state = state
            self.dirty = True
        return key

    def pending(self):
        """攒够次数、还没确认的候选。"""
        out = []
        for key, item in self.candidates().items():
            if not isinstance(item, dict):
                continue
            if int(item.get('hits') or 0) < CANDIDATE_MIN_HITS:
                continue
            uid = str(item.get('uid') or '')
            hint = self.seen.get(uid) or {}
            out.append({'key': key, 'uid': uid, 'gid': str(item.get('gid') or ''),
                        'name': str(item.get('name') or ''),
                        'source': str(item.get('source') or ''),
                        'hits': int(item.get('hits') or 0),
                        'last': item.get('last') or 0,
                        'nick': hint.get('nick') or ''})
        out.sort(key=lambda row: (-row['hits'], -float(row['last'] or 0)))
        return out

    def confirm(self, key, gid=None):
        """采用候选：写成别名（gid 为空=全群），然后把它从候选里删掉。"""
        item = self.candidates().get(str(key or ''))
        if not isinstance(item, dict):
            return {'ok': False, 'error': '候选不存在'}
        uid = str(item.get('uid') or '')
        name = str(item.get('name') or '')
        target = gid if gid not in (None, '') else item.get('gid')
        result = self.set(uid, name, target)
        if result.get('ok'):
            self.dismiss(key)
        return result

    def dismiss(self, key=None):
        with self.lock:
            cands = dict(self.candidates())
            if key is None:
                cands = {}
            else:
                cands.pop(str(key), None)
            state = dict(self.state)
            state['candidates'] = cands
            self.state = state
            self.save(state)
        return {'ok': True}

    # ---------- 观察（学习入口） ----------
    def observe(self, payload):
        if not payload or payload.get('kind') != 'group':
            return None
        if ineligible_for_learning(payload):
            return None
        gid = str(payload.get('group_id') or '')
        uid = str(payload.get('user_id') or '')
        if not uid.isdigit() or not self.scoped(gid):
            return None
        nick = str(payload.get('nickname') or '').strip()
        prev = self.seen.get(uid) or {}
        # 群名片改名 → 候选新名字
        if nick and prev.get('nick') and prev.get('nick') != nick:
            self.add_candidate(uid, gid, nick, 'card')
        self.seen[uid] = {'nick': nick or prev.get('nick') or '',
                          'gid': gid, 'ts': time.time()}
        # 「阿甲，……」→ 归给上一位（不是自己的）发言人
        text = str(payload.get('text') or '')
        match = ADDR.match(text)
        history = self.last_speaker.setdefault(gid, [])
        if match:
            who = next((item for item in reversed(history) if item != uid), '')
            if who:
                self.add_candidate(who, gid, match.group(1), 'call')
        history.append(uid)
        del history[:-3]
        return None

    # ---------- 给控制台 ----------
    def rows(self):
        out = []
        for uid, entry in sorted(self.aliases().items()):
            if not isinstance(entry, dict):
                continue
            hint = self.seen.get(uid) or {}
            out.append({
                'uid': uid,
                'name': str(entry.get('name') or ''),
                'groups': dict(entry.get('groups') or {}),
                'nick': hint.get('nick') or '',
                'gid': hint.get('gid') or '',
                'ts': hint.get('ts') or 0,
            })
        return out

    def people(self, limit=80):
        """最近在作用群里说过话的人，方便手动加称呼。"""
        out = []
        for uid, hint in self.seen.items():
            if not self.scoped(hint.get('gid')):
                continue
            out.append({'uid': uid, 'nick': hint.get('nick') or '',
                        'gid': hint.get('gid') or '', 'ts': hint.get('ts') or 0,
                        'name': self.alias(uid, hint.get('gid'))})
        out.sort(key=lambda item: -float(item['ts'] or 0))
        return out[:limit]


PLUGIN = NamesPlugin
