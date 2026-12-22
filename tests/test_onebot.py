# -*- coding: utf-8 -*-
"""OneBot 通道自检：收上报 -> 发 message 事件；发送 -> 打到 API。"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from app import App

FAILS = []
RECEIVED = []


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def mock_api():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b'{}'
            action = self.path.strip('/')
            calls.append((action, json.loads(raw.decode() or '{}')))
            data = None
            if action == 'get_login_info':
                data = {'nickname': '测试角色甲', 'user_id': 1000000001}
            elif action == 'get_group_member_info':
                data = {'card': '路人', 'nickname': '路人'}
            elif action == 'get_msg':
                data = {'message': [{'type': 'image', 'data': {
                    'url': 'http://example.com/quoted.png', 'sub_type': 0, 'summary': ''}}]}
            body = json.dumps({'status': 'ok', 'retcode': 0, 'data': data}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(('127.0.0.1', 3910), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, calls


def main():
    api, calls = mock_api()
    tmp = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp, 'config.json')
    with open(os.path.join(tmp, 'card.json'), 'w', encoding='utf-8') as handle:
        json.dump({'schema_version': '1.0', 'id': 'onebot-fixture', 'name': '测试角色甲',
                   'description': '验证消息通道的模拟角色。'}, handle)
    with open(cfg_path, 'w', encoding='utf-8') as handle:
        json.dump({'app': {'data_dir': tmp,
                           'log_file': os.path.join(tmp, 'app.log'),
                           'log_level': 'INFO'}, 'persona': {'card': 'card.json'}}, handle)
    app = App(BASE, config_path=cfg_path)
    app.config.set('onebot.api', 'http://127.0.0.1:3910')
    app.config.set('onebot.listen_host', '127.0.0.1')
    app.config.set('onebot.listen_port', 5702)
    app.config.set('onebot.token', 'demo-outbound')
    app.config.set('onebot.receive_token', 'demo-inbound')
    app.config.set('onebot.self_id', 1000000001)
    app.config.set('plugins.enabled', ['onebot', 'demo'])
    app.start()
    app.ctx.bus.on('message', lambda p: RECEIVED.append(p) or None)
    time.sleep(0.5)

    event = {
        'post_type': 'message', 'message_type': 'group', 'group_id': 2000000005,
        'user_id': 1000000002, 'self_id': 1000000001, 'message_id': 1,
        'sender': {'user_id': 1000000002, 'nickname': '测试管理员', 'card': '主人'},
        'message': [{'type': 'at', 'data': {'qq': '1000000001'}},
                    {'type': 'text', 'data': {'text': ' 在吗'}}],
    }
    body = json.dumps(event).encode()
    unauthenticated = urllib.request.Request('http://127.0.0.1:5702/', data=body)
    try:
        with urllib.request.urlopen(unauthenticated, timeout=5):
            check('拒绝缺少令牌的上报', False)
    except urllib.error.HTTPError as error:
        check('拒绝缺少令牌的上报', error.code == 401 and not RECEIVED)
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer demo-inbound'}
    request = urllib.request.Request('http://127.0.0.1:5702/', data=body,
                                     headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        json.loads(response.read().decode())

    check('收到上报事件', len(RECEIVED) == 1, len(RECEIVED))
    if RECEIVED:
        item = RECEIVED[0]
        check('归一化-@换昵称', item['text'] == '@测试角色甲 在吗', item.get('text'))
        check('归一化-at_me', item['at_me'] is True, item.get('at_me'))
        check('归一化-群号', item['group_id'] == 2000000005, item.get('group_id'))
        check('归一化-用群名片', item['nickname'] == '主人', item.get('nickname'))
        check('归一化-at_other（@ 的是自己时是 False）', item['at_other'] is False, item.get('at_other'))

    event2 = dict(event, message_id=2)
    event2['message'] = [{'type': 'at', 'data': {'qq': '10003'}},
                         {'type': 'text', 'data': {'text': ' 你来回答'}}]
    request = urllib.request.Request('http://127.0.0.1:5702/', data=json.dumps(event2).encode(),
                                     headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        json.loads(response.read().decode())
    time.sleep(0.3)
    if len(RECEIVED) >= 2:
        item2 = RECEIVED[1]
        check('归一化-at_other（@ 别人时是 True）', item2['at_other'] is True, item2.get('at_other'))
        check('归一化-at_other 时 at_me 为 False', item2['at_me'] is False, item2.get('at_me'))

    event3 = dict(event, message_id=3)
    event3['message'] = [{'type': 'reply', 'data': {'id': '4600001'}},
                         {'type': 'at', 'data': {'qq': '1000000001'}},
                         {'type': 'text', 'data': {'text': ' 看下这个图'}}]
    request = urllib.request.Request('http://127.0.0.1:5702/', data=json.dumps(event3).encode(),
                                     headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        json.loads(response.read().decode())
    time.sleep(0.3)
    if len(RECEIVED) >= 3:
        item3 = RECEIVED[2]
        check('回复图片时带出被回复图片', item3.get('images') == ['http://example.com/quoted.png'],
              item3.get('images'))
        check('回复图片时保留 reply_to', item3.get('reply_to') == '4600001', item3.get('reply_to'))

    app.ctx.get('sender')({'kind': 'group', 'group_id': 2000000005}, '测试一句')
    time.sleep(0.3)
    check('发送群消息', any(path == 'send_group_msg' for path, _ in calls), calls[-1:] if calls else [])
    if calls:
        action, payload = calls[-1]
        check('发送内容正确', payload['message'][0]['data']['text'] == '测试一句', payload)

    app.ctx.get('sender')({'kind': 'private', 'user_id': 1000000002}, '私聊一句')
    time.sleep(0.3)
    check('发送私聊消息', any(path == 'send_private_msg' for path, _ in calls), calls[-1:] if calls else [])

    app.stop()
    api.shutdown()
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
