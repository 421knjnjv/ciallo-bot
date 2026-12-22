# -*- coding: utf-8 -*-
"""控制台 v2 自检：登录、静态资源、JSON 接口、目录穿越、响应头。"""
import base64
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []
BASEURL = 'http://127.0.0.1:5713'
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


class FakeOneBot:
    def call(self, action, payload=None):
        return {'status': 'ok', 'data': []}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def call(path, data=None, headers=None):
    request = urllib.request.Request(BASEURL + path, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as error:
        body = error.read() if error.fp else b''
        return error.code, dict(error.headers or {}), body


def main():
    tmp = tempfile.mkdtemp()
    cfg = Config(os.path.join(tmp, 'c.json'), {})
    cfg.set('app.data_dir', tmp)
    cfg.set('app.log_file', 'app.log')
    cfg.set('console.port', 5713)
    cfg.set('console.password', 'test-pass')
    cfg.set('memory.backend', 'sqlite')
    cfg.set('memory.db', 'memory.db')
    ctx = AppContext(cfg)
    ctx.provide('llm', lambda m, **k: 'hi')
    ctx.provide('sender', lambda p, t: True)
    ctx.provide('onebot', FakeOneBot())
    cfg.set('meme.dir', os.path.join(tmp, 'memes'))
    cfg.set('reviews.db', os.path.join(tmp, 'reviews.db'))
    loader.load_all(ctx, os.path.join(BASE, 'plugins'),
                    only={'memory', 'console', 'observer', 'groupctl', 'meme', 'reviews'})
    time.sleep(0.4)
    with open(os.path.join(tmp, 'app.log'), 'w', encoding='utf-8') as handle:
        handle.write('2026-11-08 12:00:00 INFO  ciallo.app: 自检日志\n')

    status, headers, body = call('/')
    check('未登录被拦（302）', status == 302 and headers.get('Location') == '/login', status)

    status, headers, body = call('/login')
    check('登录页可访问', status == 200 and '口令'.encode() in body, status)

    data = urllib.parse.urlencode({'password': 'wrong'}).encode()
    status, headers, body = call('/login', data=data)
    check('错误口令被拒（401）', status == 401, status)

    data = urllib.parse.urlencode({'password': 'test-pass'}).encode()
    status, headers, body = call('/login', data=data)
    cookie = headers.get('Set-Cookie') or ''
    check('登录成功下发 cookie', status == 302 and 'ciallo_sid=' in cookie, (status, cookie))
    sid = cookie.split(';')[0]

    status, headers, body = call('/', headers={'Cookie': sid})
    check('首页可访问', status == 200 and '控制台'.encode() in body, status)
    check('CSP 响应头存在', 'Content-Security-Policy' in headers, list(headers))

    status, headers, body = call('/assets/js/app.js', headers={'Cookie': sid})
    check('静态 JS 可访问', status == 200 and b'import' in body, status)
    check('JS MIME 正确', (headers.get('Content-Type') or '').startswith('text/javascript'), headers.get('Content-Type'))
    etag = headers.get('ETag')
    check('静态资源带 ETag', bool(etag), headers.get('ETag'))

    status2, headers2, body2 = call('/assets/js/app.js', headers={'Cookie': sid, 'If-None-Match': etag})
    check('命中 ETag 返回 304', status2 == 304 and not body2, (status2, len(body2)))

    status_gz, headers_gz, body_gz = call('/assets/js/app.js',
                                          headers={'Cookie': sid, 'Accept-Encoding': 'gzip'})
    check('支持 gzip', (headers_gz.get('Content-Encoding') or '') == 'gzip', headers_gz.get('Content-Encoding'))
    check('gzip 后更小', 0 < len(body_gz) < len(body), (len(body_gz), len(body)))

    status, headers, body = call('/assets/../../etc/passwd', headers={'Cookie': sid})
    check('目录穿越被拒（404）', status == 404, status)

    status, headers, body = call('/api/overview', headers={'Cookie': sid})
    data = json.loads(body.decode('utf-8'))
    check('overview 返回插件', status == 200 and any(p['name'] == 'console' for p in data['plugins']), status)

    status, headers, body = call('/api/memory', headers={'Cookie': sid})
    data = json.loads(body.decode('utf-8'))
    check('记忆接口返回后端', status == 200 and data.get('backend') == 'sqlite', status)

    status, headers, body = call('/api/logs?n=10', headers={'Cookie': sid})
    data = json.loads(body.decode('utf-8'))
    check('日志接口有内容', status == 200 and data['lines'], status)

    payload = json.dumps({'word': '测试用词'}).encode()
    status, headers, body = call('/api/safety/add', data=payload,
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    data = json.loads(body.decode('utf-8'))
    check('敏感词可添加', status == 200 and data.get('ok'), data)

    status, headers, body = call('/api/safety', headers={'Cookie': sid})
    data = json.loads(body.decode('utf-8'))
    check('敏感词列表可见', any(item['w'] == '测试用词' for item in data['words']), data)

    status, headers, body = call('/api/safety/del',
                                 data=json.dumps({'kind': 'word', 'index': 0}).encode(),
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    check('敏感词可删除', json.loads(body.decode('utf-8')).get('ok'), body[:80])

    status, headers, body = call('/api/overview')
    check('未登录接口返回 401', status == 401, status)

    # ---------- 插件面板 ----------
    status, headers, body = call('/api/overview', headers={'Cookie': sid})
    overview = json.loads(body.decode('utf-8'))
    observer = [item for item in overview['plugins'] if item['key'] == 'observer']
    check('overview 标出可配置插件', bool(observer) and observer[0]['panel'], overview['plugins'])

    status, headers, body = call('/api/plugins/observer/panel', headers={'Cookie': sid})
    meta = json.loads(body.decode('utf-8'))
    check('面板元信息含字段', status == 200 and len(meta.get('fields') or []) >= 5, meta)

    status, headers, body = call('/api/plugins/observer/panel/asset/panel.json', headers={'Cookie': sid})
    check('面板资源可访问', status == 200 and 'threshold'.encode() in body, status)

    status, headers, body = call('/api/plugins/observer/panel/asset/__init__.py', headers={'Cookie': sid})
    check('面板资源白名单生效', status == 404, status)

    status, headers, body = call('/api/plugins/observer/settings', headers={'Cookie': sid})
    values = json.loads(body.decode('utf-8'))
    check('读取插件配置', status == 200 and values.get('ok'), values)

    status, headers, body = call('/api/plugins/observer/settings',
                                 data=json.dumps({'values': {'threshold': 5, 'enabled': False,
                                                             'whitelist_groups': ['123']}}).encode(),
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    saved = json.loads(body.decode('utf-8'))
    check('保存插件配置', status == 200 and saved.get('ok'), saved)

    instance = ctx.plugins.get('observer')
    check('on_settings 立即生效', getattr(instance, 'threshold', None) == 5,
          getattr(instance, 'threshold', None))

    status, headers, body = call('/api/plugins/observer/settings', headers={'Cookie': sid})
    check('配置已落盘', json.loads(body.decode('utf-8'))['values'].get('threshold') == 5, body[:120])

    status, headers, body = call('/api/plugins/nope/settings', headers={'Cookie': sid})
    check('未知插件返回 ok=false', json.loads(body.decode('utf-8')).get('ok') is False, body[:80])

    # ---------- 群聊开关 ----------
    class FakePersona:
        groups_file = os.path.join(tmp, 'group-chat.json')

        def active_groups(self):
            return set()

    ctx.provide('persona', FakePersona())
    ctx.get('groupctl').set('1001', 'normal', 'high')
    status, headers, body = call('/api/groups', headers={'Cookie': sid})
    groups = json.loads(body.decode('utf-8')).get('groups') or []
    item = next((g for g in groups if g['gid'] == '1001'), None)
    check('未接管群按关显示', status == 200 and item and item['mode'] == 'off', item)
    check('群聊列表返回频率', bool(item) and item['frequency'] == 'high', item)

    status, headers, body = call('/api/groups/1001',
                                 data=json.dumps({'mode': 'mention', 'frequency': 'low'}).encode(),
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    saved = json.loads(body.decode('utf-8'))
    check('群聊开关可保存', status == 200 and saved.get('ok'), saved)
    check('开启后自动接管', saved.get('active') is True, saved)
    check('群聊状态立即生效', ctx.get('groupctl').mode('1001') == 'mention',
          ctx.get('groupctl').get('1001'))
    with open(os.path.join(tmp, 'group-chat.json'), encoding='utf-8') as handle:
        joined = json.load(handle)
    check('接管写进群聊开关文件', 1001 in joined.get('groups', []), joined)

    status, headers, body = call('/api/groups/9999',
                                 data=json.dumps({'mode': 'off'}).encode(),
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    check('未接管群被拒', json.loads(body.decode('utf-8')).get('ok') is False, body[:80])

    # ---------- 表情管理 ----------
    status, headers, body = call('/api/memes', headers={'Cookie': sid})
    memes = json.loads(body.decode('utf-8'))
    check('表情列表可读', status == 200 and memes.get('total') == 0, memes)

    payload = json.dumps({'data': 'data:image/png;base64,' + base64.b64encode(PNG).decode(),
                          'tag': '开心', 'tags': ['开心', '测试']}).encode()
    status, headers, body = call('/api/memes/add', data=payload,
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    added = json.loads(body.decode('utf-8'))
    check('表情可上传', status == 200 and added.get('ok'), added)
    mid = added.get('id') or ''

    status, headers, body = call('/api/memes', headers={'Cookie': sid})
    memes = json.loads(body.decode('utf-8'))
    check('表情入库', memes.get('total') == 1 and memes['items'][0]['tags'], memes)

    status, headers, body = call('/api/memes/asset?path=' + urllib.parse.quote(mid),
                                 headers={'Cookie': sid})
    check('表情图片可读', status == 200 and body[:4] == b'\x89PNG', status)

    payload = json.dumps({'id': mid, 'tags': ['开心', '新标签']}).encode()
    status, headers, body = call('/api/memes/tags', data=payload,
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    saved = json.loads(body.decode('utf-8'))
    check('表情标签可改', status == 200 and '新标签' in (saved.get('tags') or []), saved)

    payload = json.dumps({'id': mid}).encode()
    status, headers, body = call('/api/memes/delete', data=payload,
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    check('表情可删除', status == 200 and json.loads(body.decode('utf-8')).get('ok'), body[:80])

    status, headers, body = call('/api/memes', headers={'Cookie': sid})
    check('删除后列表为空', json.loads(body.decode('utf-8')).get('total') == 0, body[:80])

    # ---------- 回复记录 ----------
    service = ctx.get('reviews')
    rid = service.record({'kind': 'group', 'group_id': 100, 'nickname': '测试管理员'},
                         '嗯，确实', why='at',
                         context=[{'role': 'user', 'name': '测试管理员', 'text': '这个好好笑'}])
    status, headers, body = call('/api/replies?status=pending', headers={'Cookie': sid})
    replies = json.loads(body.decode('utf-8'))
    check('回复记录可读', status == 200 and replies.get('total') == 1, replies)

    payload = json.dumps({'id': rid, 'decision': 'speak',
                          'correction': '笑死，这也太真实了'}).encode()
    status, headers, body = call('/api/replies/revise', data=payload,
                                 headers={'Cookie': sid, 'Content-Type': 'application/json'})
    check('回复修正可保存', status == 200 and json.loads(body.decode('utf-8')).get('ok'), body[:80])

    status, headers, body = call('/api/replies?status=speak', headers={'Cookie': sid})
    replies = json.loads(body.decode('utf-8'))
    check('该接状态', replies.get('total') == 1 and replies['items'][0]['correction'] == '笑死，这也太真实了', replies)

    status, headers, body = call('/api/replies/export', headers={'Cookie': sid})
    check('配对语料可导出', status == 200 and '笑死，这也太真实了' in body.decode('utf-8'), body[:100])

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
