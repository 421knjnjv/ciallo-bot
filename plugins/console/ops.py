# -*- coding: utf-8 -*-
"""控制台运营与只读数据接口（V10 F2-02）。

包含健康/诊断/总览、记忆统计、日志、敏感词、提权签发、词库、群聊、称呼、回复记录、
表情、日记等业务方法，以及 HTTP JSON 路由分发。原有响应结构与脱敏规则保持兼容。
"""
import base64
import json
import os
import re
import secrets
import time

from core import delivery
from core import secure
from core.persona_card.state import state_path
from core.redact import redact


class OperationsMixin:
    # ---------------------------------------------------------------- 数据
    def health(self):
        """健康/就绪摘要：只返回状态与原因，不含配置值。"""
        from core import health as healthmod
        info = healthmod.assess(self.ctx)
        console = getattr(self.ctx, 'plugins', {}).get('console')
        console_view = None
        if console is not None and hasattr(console, 'readiness'):
            console_view = console.readiness()
        info['console'] = console_view
        info['diagnostics'] = healthmod.diagnostics(self.ctx)
        return info

    def diagnostics(self):
        """统一诊断统计：入口/队列/模型/存储/发送/管理。"""
        from core import health as healthmod
        return healthmod.diagnostics(self.ctx)

    def overview(self):
        app = self.ctx.get('app')
        started = getattr(app, 'started_at', 0) or 0
        jobs = {}
        for job in self.ctx.scheduler.snapshot():
            owner = job['name'].split(':')[0]
            jobs[owner] = jobs.get(owner, 0) + 1
        plugins = []
        for key, instance in self.ctx.plugins.items():
            panel = self.panel_meta(key)
            plugins.append({
                'key': key,
                'name': getattr(instance, 'name', key),
                'version': getattr(instance, 'version', ''),
                'description': getattr(instance, 'description', ''),
                'jobs': jobs.get(getattr(instance, 'name', key), 0),
                'panel': bool(panel),
                'panel_title': panel['title'] if panel else '',
            })
        plugins.sort(key=lambda item: item['name'])
        memory = self.memory()
        return {
            'app': {
                'name': self.cfg('app.name') or 'ciallo-bot',
                'started_at': int(started),
                'uptime': int(time.time() - started) if started else 0,
                'now': int(time.time()),
            },
            'plugins': plugins,
            'commands': [{'trigger': t, 'plugin': c.get('plugin') or ''}
                         for t, c in sorted(self.ctx.commands.items())],
            'memory': {
                'backend': memory['backend'],
                'total': memory['total'],
                'stats': memory['stats'],
                'pending': len(memory['pending']),
                'error': memory['error'],
            },
            'safety': {'words': len(self._safety_load()['words']),
                       'allow': len(self._safety_load()['allow'])},
            'auth': {'password': bool(self.password)},
            'health': self.health_summary(),
            'diagnostics': self.diagnostics(),
            'usage': self.usage_summary(),
        }

    def usage_summary(self, days=7):
        """控制台用量摘要：走日聚合索引，不扫描全量记录，不含配置值。"""
        service = self.ctx.get('usage') if hasattr(self.ctx, 'get') else None
        if service is None:
            return {'available': False, 'days': days, 'calls': 0, 'prompt': 0,
                    'completion': 0, 'cached': 0, 'requests': 0, 'unknown': 0,
                    'failed': 0, 'cost': 0.0, 'search_cost': 0.0,
                    'by_day': [], 'by_kind': {}}
        try:
            summary = service.summary(days=days) if hasattr(service, 'summary') else {}
            if not isinstance(summary, dict):
                summary = {}
            summary = dict(summary)
            summary['available'] = True
            return summary
        except Exception as error:
            return {'available': False, 'error': '用量摘要不可用：%s' % type(error).__name__,
                    'days': days, 'calls': 0, 'prompt': 0, 'completion': 0, 'cached': 0,
                    'requests': 0, 'unknown': 0, 'failed': 0, 'cost': 0.0,
                    'search_cost': 0.0, 'by_day': [], 'by_kind': {}}

    def health_summary(self):
        from core import health as healthmod
        return healthmod.summary(self.ctx)

    def memory(self):
        service = self.ctx.get('memory')
        if service is None:
            return {'backend': 'none', 'read_only': False, 'stats': [], 'total': 0,
                    'pending': [], 'error': '', 'text': '记忆插件未启用'}
        backend = str(getattr(service, 'backend', 'json'))
        out = {'backend': backend, 'read_only': bool(getattr(service, 'read_only', False)),
               'stats': [], 'total': 0, 'pending': [], 'error': '', 'text': ''}
        if backend == 'sqlite' and hasattr(service, 'store'):
            store = service.store
            try:
                counts = store.counts()
            except Exception as error:
                counts = {}
                out['error'] = '读取统计失败：%s' % error
            out['stats'] = [{'layer': layer, 'count': value.get('n', 0),
                             'chars': value.get('chars', 0)}
                            for layer, value in sorted(counts.items())]
            out['total'] = sum(item['count'] for item in out['stats'])
            try:
                out['pending'] = [{'kind': p.get('kind'), 'key': p.get('key'), 'n': p.get('n')}
                                  for p in store.pending_batches(min_batch=1)[:20]]
            except Exception:
                out['pending'] = []
            try:
                out['error'] = store._meta('last_digest_error') or out['error']
            except Exception:
                pass
            try:
                out['journal_pending'] = len(store.pending_journals())
            except Exception as error:
                out['journal_pending'] = None
                out['journal_pending_error'] = '统计不可用：%s' % type(error).__name__
            try:
                out['journal_legacy_matches'] = store.journal_legacy_matches()
            except Exception as error:
                out['journal_legacy_matches'] = None
                out['journal_legacy_matches_error'] = '统计不可用：%s' % type(error).__name__
            try:
                out['digest_failed'] = store.digest_failures()
            except Exception as error:
                out['digest_failed'] = None
                out['digest_failed_error'] = '统计不可用：%s' % type(error).__name__
        try:
            out['text'] = service.stats_text() if hasattr(service, 'stats_text') else ''
        except Exception as error:
            out['text'] = '统计文本不可用：%s' % error
        if not out['stats'] and backend != 'sqlite':
            out['stats'] = [{'layer': 'json', 'count': len(getattr(service, 'data', {}) or {}), 'chars': 0}]
            out['total'] = out['stats'][0]['count']
        return out

    def logs(self, n=200):
        LEVEL = re.compile(r'\b(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\b')
        lines = []
        try:
            with open(self.log_file, 'rb') as handle:
                handle.seek(0, 2)
                size = handle.tell()
                handle.seek(max(0, size - 262144))
                text = handle.read().decode('utf-8', 'replace')
            for line in text.splitlines()[-n:]:
                line = redact(line)
                match = LEVEL.search(line)
                lines.append({'level': (match.group(1) if match else '').upper(), 'text': line})
        except Exception as error:
            return {'lines': [], 'error': '读日志失败：%s' % error, 'file': self.log_file}
        return {'lines': lines, 'error': '', 'file': self.log_file}

    # ---------- 敏感词 ----------
    def _safety_load(self):
        try:
            with open(self.sensitive_file, encoding='utf-8') as handle:
                data = json.load(handle)
        except Exception:
            data = {}
        if not isinstance(data.get('words'), list):
            data['words'] = []
        if not isinstance(data.get('allow'), list):
            data['allow'] = []
        return data

    def _safety_save(self, data):
        os.makedirs(os.path.dirname(self.sensitive_file) or '.', exist_ok=True)
        tmp = self.sensitive_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, self.sensitive_file)

    def safety_list(self):
        data = self._safety_load()
        words = []
        for item in data['words']:
            if isinstance(item, str):
                item = {'w': item}
            words.append({'w': item.get('w'), 'note': item.get('note') or '',
                          'level': item.get('level') or ''})
        return {'words': words, 'allow': data['allow']}

    def safety_change(self, action, body):
        data = self._safety_load()
        if action == 'add':
            word = str(body.get('word') or '').strip()
            note = str(body.get('note') or '')[:40]
            if len(word) < 2:
                return {'ok': False, 'error': '词至少两个字'}
            if any((isinstance(x, dict) and x.get('w') == word) or x == word for x in data['words']):
                return {'ok': False, 'error': '已经在词库里'}
            data['words'].append({'w': word, 'note': note})
            self._safety_save(data)
            return {'ok': True}
        if action == 'allow':
            phrase = str(body.get('phrase') or '').strip()
            if len(phrase) < 2:
                return {'ok': False, 'error': '豁免短语至少两个字'}
            if phrase in data['allow']:
                return {'ok': False, 'error': '已经有了'}
            data['allow'].append(phrase)
            self._safety_save(data)
            return {'ok': True}
        if action == 'del':
            kind = body.get('kind')
            raw_index = body.get('index')
            try:
                index = int(raw_index) if raw_index is not None else -1
            except (TypeError, ValueError):
                index = -1
            pool = data['words'] if kind == 'word' else data['allow']
            if 0 <= index < len(pool):
                pool.pop(index)
                self._safety_save(data)
                return {'ok': True}
            return {'ok': False, 'error': '没有这一条'}
        return {'ok': False, 'error': '未知操作'}

    # ---------- 提权 ----------
    def _elevate_audit(self, event, **fields):
        secure.audit_append(self.elevate_history, event, **fields)

    def elevate_list(self):
        data = secure.read_json(self.pending_file, {}) or {}
        if not isinstance(data, dict):
            data = {}
        now = time.time()
        items = []
        for rid, item in data.items():
            if not isinstance(item, dict):
                continue
            if item.get('used') or float(item.get('exp') or 0) <= now:
                continue
            # 审批页需要脱敏后的必要操作摘要，不返回完整命令正文。
            items.append({'id': rid, 'cmd': redact(str(item.get('cmd') or ''))[:160],
                          'cmd_len': len(str(item.get('cmd') or '')),
                          'left': int(float(item.get('exp') or now) - now)})
        items.sort(key=lambda x: x['left'])
        history = []
        try:
            with open(self.elevate_history, encoding='utf-8') as handle:
                for line in handle.readlines()[-20:]:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        continue
                    safe = {}
                    for field in ('at', 'event', 'rid', 'kind', 'result', 'reason',
                                  'ttl', 'cmd_len', 'sensitive'):
                        if field in row:
                            safe[field] = row[field]
                    history.append(safe)
        except Exception:
            pass
        return {'pending': items, 'history': history}

    def elevate_issue(self, rid):
        rid = str(rid or '').strip()
        if not rid:
            return {'ok': False, 'error': '缺少 id'}
        if delivery.is_shadow(self.ctx):
            # 影子模式：不签发提权令牌，只记录模拟操作
            self._elevate_audit('denied', rid=rid, result='rejected', reason='shadow')
            delivery.record_simulated(self.ctx, kind='server', action='elevate_issue',
                                      payload={}, text='')
            return {'ok': False, 'error': '影子模式不允许签发提权令牌'}
        dsh = self.ctx.plugins.get('dsh')
        dsh_enabled = (bool(getattr(dsh, 'enabled', False)) if dsh is not None
                       else bool(self.cfg('dsh.enabled')))
        if not dsh_enabled:
            self._elevate_audit('denied', rid=rid, result='rejected', reason='dsh-disabled')
            return {'ok': False, 'error': 'DSH 未启用'}
        try:
            # 固定锁顺序：进程内签发锁 -> 待授权记录锁 -> 活动授权文件锁，
            # 与 DSH 消费端共享活动授权文件锁，避免不同授权互相覆盖。
            with self._elevate_lock, secure.file_lock(self.pending_file), \
                    secure.file_lock(self.token_file):
                data = secure.read_json(self.pending_file, None)
                if not isinstance(data, dict):
                    return {'ok': False, 'error': '没有待授权记录'}
                item = data.get(rid)
                now = time.time()
                if not isinstance(item, dict):
                    self._elevate_audit('denied', rid=rid, result='rejected', reason='missing')
                    return {'ok': False, 'error': '没有这条待授权记录'}
                if item.get('used'):
                    self._elevate_audit('denied', rid=rid, result='rejected', reason='used')
                    return {'ok': False, 'error': '这条已过期或已用过'}
                if float(item.get('exp') or 0) <= now:
                    self._elevate_audit('denied', rid=rid, result='rejected', reason='expired')
                    return {'ok': False, 'error': '这条已过期或已用过'}
                cmd = str(item.get('cmd') or '')
                if not cmd.strip():
                    self._elevate_audit('denied', rid=rid, result='rejected', reason='empty')
                    return {'ok': False, 'error': '命令为空'}
                active = secure.read_json(self.token_file, None)
                if isinstance(active, dict) and active.get('nonce') \
                        and float(active.get('expires') or 0) > now:
                    self._elevate_audit('denied', rid=rid, result='rejected',
                                        reason='active-exists')
                    return {'ok': False, 'error': '已有未使用的授权，先消费后再签发'}
                token = secrets.token_urlsafe(16)
                item['used'] = True
                item['used_at'] = now
                data[rid] = item
                secure.atomic_write_json(self.pending_file, data, 0o600)
                payload = {'expires': int(now) + self.token_ttl, 'cmd': cmd,
                           'nonce': token, 'by': 'console-v2'}
                try:
                    secure.atomic_write_json(self.token_file, payload, 0o600)
                except Exception as error:
                    # 活动授权写入失败：记录明确失败审计，不返回成功。
                    self.logger.warning('写入活动授权失败（%s）', type(error).__name__)
                    self._elevate_audit('failed', rid=rid, result='error', reason='token-write')
                    return {'ok': False, 'error': '签发失败，请重新申请授权'}
                try:
                    with open(self.elevate_history, 'a', encoding='utf-8') as handle:
                        handle.write(json.dumps({'at': int(now), 'event': 'issued', 'rid': rid,
                                                 'ttl': self.token_ttl,
                                                 'cmd_len': len(cmd),
                                                 'sensitive': True}, ensure_ascii=False) + '\n')
                except OSError:
                    pass
                self.logger.info('控制台签发提权令牌：rid=%s', rid)
                return {'ok': True, 'token': token, 'ttl': self.token_ttl,
                        'cmd': redact(cmd), 'cmd_len': len(cmd)}
        except Exception as error:
            self.logger.warning('签发提权令牌失败（%s）', type(error).__name__)
            self._elevate_audit('failed', rid=rid, result='error', reason='io')
            return {'ok': False, 'error': '签发失败'}

    # ---------- 其他 ----------
    def jargon(self):
        service = self.ctx.get('jargon')
        if service is None:
            return {'items': [], 'groups': [], 'text': '词库插件未启用'}
        known = self._group_names()
        groups = [{'gid': gid, 'name': name} for gid, name in sorted(known.items())]
        return {'items': service.export_items(), 'groups': groups, 'text': ''}

    def _group_names(self):
        base = self.cfg('app.data_dir') or 'data'
        path = os.path.join(base, 'group-names.json')
        names = {}
        updated = 0
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
            names = data.get('names') or {}
            updated = float(data.get('updated') or 0)
        except Exception:
            pass
        if time.time() - updated > 6 * 3600:
            onebot = self.ctx.get('onebot')
            if onebot is not None:
                try:
                    simulated, result = delivery.raw_call_external(
                        self.ctx, 'get_group_list', {}, kind='gateway_read')
                    rows = (result.get('data') if isinstance(result, dict) else result) if not simulated else None
                    if isinstance(rows, list):
                        for row in rows:
                            gid = str(row.get('group_id') or '')
                            name = row.get('group_name') or row.get('name')
                            if gid and name:
                                names[gid] = str(name)
                        tmp = path + '.tmp'
                        with open(tmp, 'w', encoding='utf-8') as handle:
                            json.dump({'updated': time.time(), 'names': names},
                                      handle, ensure_ascii=False, indent=1)
                        os.chmod(tmp, 0o600)
                        os.replace(tmp, path)
                except Exception as error:
                    self.logger.warning('读取群名失败: %s', error)
        return names

    def _chatlog_groups(self):
        now = time.time()
        cached = getattr(self, '_chatlog_cache', None)
        if cached and now - cached[0] < 60:
            return cached[1]
        path = state_path(self.ctx, self.cfg('chatlog.dir'), 'logs',
                          legacy=self.cfg('chatlog.dir') or self.cfg('diary.logs') or '')
        counts = {}
        try:
            names = sorted(n for n in os.listdir(path)
                           if n.startswith('chat-') and n.endswith('.jsonl'))
            for name in names[-30:]:
                try:
                    with open(os.path.join(path, name), encoding='utf-8', errors='replace') as handle:
                        for line in handle:
                            try:
                                item = json.loads(line)
                            except Exception:
                                continue
                            if item.get('kind') != 'group':
                                continue
                            gid = str(item.get('key') or '')
                            if gid.isdigit():
                                counts[gid] = counts.get(gid, 0) + 1
                except OSError:
                    continue
        except OSError:
            pass
        groups = {gid for gid, count in counts.items() if count >= 50}
        self._chatlog_cache = (now, groups)
        return groups

    def _diary_groups(self):
        path = state_path(self.ctx, self.cfg('diary.dir'), 'diary', legacy=self.cfg('diary.dir') or '')
        out = set()
        try:
            for name in os.listdir(path):
                if name.startswith('group-'):
                    gid = name[len('group-'):]
                    if gid.isdigit():
                        out.add(gid)
        except OSError:
            pass
        return out

    def _known_groups(self, active):
        ids = set(active)
        quality = self.ctx.get('quality')
        if quality is not None:
            ids.update(str(g) for g in getattr(quality, 'profiles', {}).keys())
        ctl = self.ctx.get('groupctl')
        if ctl is not None:
            ids.update(ctl.state_groups())
        ids.update(self._chatlog_groups())
        ids.update(self._diary_groups())
        return {gid for gid in ids if gid.isdigit()}

    # ---------- 称呼表 ----------
    def names_list(self):
        service = self.ctx.get('names')
        if service is None:
            return {'ok': False, 'error': 'names 插件未启用'}
        known = self._group_names()
        groups = [{'gid': str(gid), 'name': known.get(str(gid)) or ''}
                  for gid in service.scope()]
        return {'ok': True,
                'owner': str(self.cfg('persona.owner') or ''),
                'groups': groups,
                'aliases': service.rows(),
                'candidates': service.pending(),
                'people': service.people()}

    def names_change(self, action, body):
        service = self.ctx.get('names')
        if service is None:
            return {'ok': False, 'error': 'names 插件未启用'}
        uid = str(body.get('uid') or '').strip()
        gid = body.get('gid')
        if gid in ('', None, 0, '0'):
            gid = None
        else:
            try:
                gid = int(gid)
            except (TypeError, ValueError):
                return {'ok': False, 'error': '群号不对'}
        if action == 'set':
            if not uid:
                return {'ok': False, 'error': '先填 QQ 号'}
            if not str(body.get('name') or '').strip():
                return {'ok': False, 'error': '先填叫法'}
            return service.set(uid, body.get('name'), gid)
        if action == 'delete':
            return service.remove(uid, gid)
        if action == 'confirm':
            return service.confirm(str(body.get('key') or ''), gid)
        if action == 'dismiss':
            return service.dismiss(str(body.get('key') or ''))
        return {'ok': False, 'error': 'unknown'}

    def group_list(self):
        ctl = self.ctx.get('groupctl')
        persona = self.ctx.get('persona')
        active = set()
        if persona is not None:
            try:
                active = set(str(g) for g in persona.active_groups())
            except Exception:
                active = set()
        ids = self._known_groups(active)
        names = self._group_names()
        groups = []
        for gid in ids:
            entry = ctl.get(gid) if ctl is not None else {
                'mode': 'normal', 'frequency': 'medium', 'profile': {}}
            # 没接管的群按“关”显示；选全开/只回艾特后会写进群聊开关文件
            mode = entry['mode'] if gid in active else 'off'
            groups.append({
                'gid': gid,
                'name': names.get(gid) or ('群 ' + gid),
                'mode': mode,
                'frequency': entry['frequency'],
                'bili_enabled': entry.get('bili_enabled') is True,
                'active': gid in active,
            })
        groups.sort(key=lambda item: (not item['active'], item['name'], item['gid']))
        return {'groups': groups}

    def group_change(self, gid, body, ip=''):
        ctl = self.ctx.get('groupctl')
        if ctl is None:
            return {'ok': False, 'error': 'groupctl 插件未启用'}
        gid = str(gid or '').strip('/')
        if not gid.isdigit() or '/' in gid:
            return {'ok': False, 'error': '群号不对'}
        persona = self.ctx.get('persona')
        active = set()
        if persona is not None:
            try:
                active = set(str(g) for g in persona.active_groups())
            except Exception:
                active = set()
        allowed = self._known_groups(active)
        if gid not in allowed:
            return {'ok': False, 'error': '这个群不在已知群列表里'}
        extra = {}
        if 'bili_enabled' in body:
            if type(body['bili_enabled']) is not bool:
                return {'ok': False, 'error': 'B站解析开关必须是布尔值'}
            extra['bili_enabled'] = body['bili_enabled']
        mode = body.get('mode')
        if mode in ('normal', 'mention') and gid not in active:
            ok, error = self._enable_group(gid)
            if not ok:
                return {'ok': False, 'error': error}
            active.add(gid)
        try:
            entry = ctl.set(gid, mode, body.get('frequency'), **extra)
        except (ValueError, OSError) as error:
            return {'ok': False, 'error': str(error) or '群聊设置保存失败'}
        self._audit_group(ip, gid, entry)
        return {'ok': True, 'group': {
            'gid': gid, 'mode': entry['mode'], 'frequency': entry['frequency'],
            'bili_enabled': entry.get('bili_enabled') is True},
            'active': gid in active}

    def _enable_group(self, gid):
        persona = self.ctx.get('persona')
        path = getattr(persona, 'groups_file', '') if persona is not None else ''
        if not path:
            return False, '没有群聊开关文件，无法接管新群'
        try:
            try:
                with open(path, encoding='utf-8') as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            groups = []
            for item in data.get('groups') or []:
                try:
                    groups.append(int(item))
                except (TypeError, ValueError):
                    pass
            if int(gid) not in groups:
                groups.append(int(gid))
            data['groups'] = groups
            data['enabled'] = True
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            self.logger.info('控制台接管群：%s', gid)
            return True, ''
        except Exception as error:
            self.logger.warning('接管群失败（%s）', type(error).__name__)
            return False, '接管群失败'

    def _audit_group(self, ip, gid, entry):
        try:
            base = self.cfg('app.data_dir') or 'data'
            path = os.path.join(base, 'control-audit.jsonl')
            line = json.dumps({'ts': int(time.time()), 'ip': ip, 'action': 'group',
                               'gid': str(gid), 'values': entry}, ensure_ascii=False)
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(line + chr(10))
        except Exception as error:
            self.logger.warning('群聊控制审计写入失败: %s', error)

    def replies_list(self, query):
        service = self.ctx.get('reviews')
        if service is None:
            return {'items': [], 'total': 0, 'stats': {}, 'error': '回复记录插件未启用'}
        def _arg(name, default=''):
            return (query.get(name) or [default])[0]
        data = service.list(limit=_arg('limit', '50'), offset=_arg('offset', '0'),
                            status=_arg('status', 'all'))
        for row in data.get('items') or []:
            row['public_note'] = row.get('public_note') or ''
        tag = _arg('tag', '')
        if tag:
            data['items'] = [item for item in data.get('items') or []
                             if tag in (item.get('tags') or [])]
            data['tag'] = tag
        return data

    def replies_revise(self, body):
        service = self.ctx.get('reviews')
        if service is None:
            return {'ok': False, 'error': '回复记录插件未启用'}
        from plugins.reviews import public_reason
        raw_public = body.get('public', None)
        if raw_public is not None:
            raw_public = (raw_public if isinstance(raw_public, bool)
                          else str(raw_public).strip().lower() in ('1', 'true', 'yes', 'on'))
        raw_public_note = body.get('public_note')
        note_value = None
        if raw_public_note is not None:
            note_value = public_reason(raw_public_note)
            if str(raw_public_note).strip() != '' and note_value == '':
                return {'ok': False, 'error': '公共原因不在受控词表中'}
        ok = service.revise(body.get('id'), body.get('decision'), body.get('correction'),
                            body.get('note'), public=raw_public, public_note=note_value)
        return {'ok': bool(ok), 'error': '' if ok else '记录不存在'}

    def replies_public(self, body):
        service = self.ctx.get('reviews')
        if service is None:
            return {'ok': False, 'error': '回复记录插件未启用'}
        from plugins.reviews import public_reason
        public = body.get('public', True)
        public = public if isinstance(public, bool) else str(public).strip().lower() in ('1', 'true', 'yes', 'on')
        raw_note = body.get('public_note')
        if raw_note is not None and str(raw_note).strip() != '' and public_reason(raw_note) == '':
            return {'ok': False, 'error': '公共原因不在受控词表中'}
        ok = service.set_public(body.get('id'), public=public, public_note=public_reason(raw_note))
        return {'ok': bool(ok), 'error': '' if ok else '记录不存在'}

    def replies_bulk(self, body):
        service = self.ctx.get('reviews')
        if service is None:
            return {'ok': False, 'error': '回复记录插件未启用'}
        count = service.bulk(body.get('ids') or [], body.get('decision'), body.get('note') or '')
        return {'ok': True, 'count': count}

    def replies_export(self):
        service = self.ctx.get('reviews')
        if service is None:
            return ''
        lines = []
        for item in service.export():
            lines.append(json.dumps(item, ensure_ascii=False))
        return (chr(10).join(lines) + chr(10)) if lines else ''

    def meme_list(self):
        service = self.ctx.get('meme')
        if service is None:
            return {'items': [], 'tags': {}, 'total': 0, 'error': '表情插件未启用'}
        tags, _total = service.stats()
        items = service.list_all()
        return {'items': items, 'tags': tags, 'total': len(items), 'error': ''}

    def meme_asset(self, rel):
        service = self.ctx.get('meme')
        if service is None:
            return None
        return service.asset(rel)

    def meme_add(self, body):
        service = self.ctx.get('meme')
        if service is None:
            return {'ok': False, 'error': '表情插件未启用'}
        raw = str(body.get('data') or '')
        if raw.startswith('data:'):
            raw = raw.split(',', 1)[-1]
        try:
            data = base64.b64decode(raw, validate=False)
        except Exception:
            return {'ok': False, 'error': '图片数据不合法'}
        if not data or len(data) > 8 * 1024 * 1024:
            return {'ok': False, 'error': '图片为空或超过 8MB'}
        if not (data.startswith(b'\x89PNG') or data.startswith(b'\xff\xd8\xff')
                or data.startswith(b'GIF8') or data.startswith(b'RIFF')):
            return {'ok': False, 'error': '只支持 PNG/JPG/GIF/WebP'}
        tag = str(body.get('tag') or '默认').strip() or '默认'
        tags = body.get('tags') or [tag]
        path = service.add_image(data, tag, tags)
        if not path:
            return {'ok': False, 'error': '保存失败'}
        rel = os.path.relpath(path, service.root).replace(os.sep, '/')
        return {'ok': True, 'id': rel}

    def meme_delete(self, body):
        service = self.ctx.get('meme')
        if service is None:
            return {'ok': False, 'error': '表情插件未启用'}
        ok = service.delete_id(str(body.get('id') or ''))
        return {'ok': bool(ok), 'error': '' if ok else '删除失败'}

    def meme_tags(self, body):
        service = self.ctx.get('meme')
        if service is None:
            return {'ok': False, 'error': '表情插件未启用'}
        tags = service.set_tags(str(body.get('id') or ''), body.get('tags') or [])
        if tags is None:
            return {'ok': False, 'error': '表情不存在'}
        return {'ok': True, 'tags': tags}

    def diary_groups(self):
        service = self.ctx.get('diary')
        if service is None:
            return {'groups': [], 'error': '日记插件未启用'}
        return {'groups': service.group_list(), 'error': ''}

    def diary_view(self, kind, group_id='', date=''):
        service = self.ctx.get('diary')
        kind = 'group' if str(kind) == 'group' else 'private'
        if service is None:
            return {'text': '日记插件未启用', 'kind': kind, 'key': '', 'date': '',
                    'latest': '', 'dates': []}
        if kind == 'group':
            try:
                key = int(group_id)
            except (TypeError, ValueError):
                return {'text': '请先选择一个群', 'kind': kind, 'key': '', 'date': '',
                        'latest': '', 'dates': []}
        else:
            key = int(self.cfg('persona.owner') or self.cfg('asker.owner') or 0)
        if not key:
            return {'text': '没有配置主人 QQ，无法定位私聊日记', 'kind': kind,
                    'key': '', 'date': '', 'latest': '', 'dates': []}
        dates = service.dates(kind, key)
        date = str(date or '').strip() or (dates[-1] if dates else '')
        text = service.show(kind, key, date) or '（这一天没有日记）'
        return {'text': text, 'kind': kind, 'key': str(key), 'date': date,
                'latest': dates[-1] if dates else '', 'dates': dates}
