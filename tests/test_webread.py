# -*- coding: utf-8 -*-
"""网页阅读自检：取正文、去垃圾、认链接、拦内网、按预算截断。"""
import os
import sys
import threading

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from plugins.webread import WebReadPlugin, _PageText, clean_text, drop_junk  # noqa: E402

FAILS = []


def check(name, got, want):
    ok = got == want
    print(('  PASS ' if ok else '  FAIL ') + name + ('' if ok else ' -> %r（期望 %r）' % (got, want)))
    if not ok:
        FAILS.append(name)


class Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def error(self, *a, **k): pass


def make_plugin():
    p = object.__new__(WebReadPlugin)
    p.logger = Log()
    p.timeout = 15
    p.max_chars = 6000
    p.auto_chars = 900
    p.allow_hosts = []
    p.allow_private = False
    p.cache = {}
    p.hits = {}
    p.lock = threading.Lock()
    p.enabled = True
    p.hourly_cap = 20
    p.daily_cap = 60
    p._active = threading.local()
    p._active.payload = {'kind': 'group', 'group_id': 1}
    return p


def main():
    html = ('<html><head><title>测试页</title>'
            '<meta name="description" content="这是描述">'
            '<style>.a{color:red}</style><script>var x=1;</script></head>'
            '<body><p>第一段</p><div>第二段</div></body></html>')
    parser = _PageText()
    parser.feed(html)
    check('标题', clean_text(' '.join(parser.title)), '测试页')
    check('描述', parser.description, '这是描述')
    check('正文不含脚本样式', clean_text(''.join(parser.parts)), '第一段\n\n第二段')

    check('去 CSS 行', drop_junk('.a{color:red}\n正常文字'), '正常文字')
    check('留正常标点', drop_junk('第一，第二。'), '第一，第二。')

    p = make_plugin()
    check('识别链接', p.urls_in('看这个 https://example.com/a?b=1，谢谢'),
          ['https://example.com/a?b=1'])
    check('去掉尾随标点', p.urls_in('https://example.com/x).'), ['https://example.com/x'])
    check('多个链接', len(p.urls_in('https://a.com 和 https://b.com')), 2)

    check('拦回环', p.safe_url('http://127.0.0.1/'), False)
    check('拦内网', p.safe_url('http://10.1.2.3/x'), False)
    check('拦元数据地址', p.safe_url('http://169.254.169.254/'), False)
    check('拦非 http', p.safe_url('file:///etc/passwd'), False)
    from unittest.mock import patch
    import socket
    def dns_result(ip):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443))]
    with patch('core.net.socket.getaddrinfo', return_value=dns_result('93.184.216.34')):
        check('放行模拟公网DNS', p.safe_url('https://example.com/'), True)
    with patch('core.net.socket.getaddrinfo', return_value=dns_result('10.0.0.7')):
        check('域名解析到内网时拒绝', p.safe_url('https://example.com/'), False)
    with patch('core.net.socket.getaddrinfo', side_effect=socket.gaierror('fixture')):
        check('解析失败时拒绝', p.safe_url('https://example.com/'), False)
    trust = type('X', (), {'allow_hosts': ['127.0.0.1'], 'allow_private': False})()
    check('显式信任例外', WebReadPlugin.safe_url(trust, 'http://127.0.0.1/'), True)

    page = {'url': 'https://example.com/', 'title': 'T', 'text': '正' * 2000, 'truncated': True}
    block = p.block(page, 900)
    check('按预算截断', len(block.split('正文：', 1)[1]) <= 900 + 20, True)
    check('带标题', block.startswith('标题：T'), True)

    # note_block 用假 read，避免测试联网
    p.read = lambda url: {'url': url, 'title': '假页面', 'text': '正文内容', 'truncated': False}
    block = p.note_block({'kind': 'group', 'group_id': 1, 'at_me': True,
                          'text': '看看这个 https://example.com/ 讲了啥'})
    check('点名带链接会读', '假页面' in block and '正文内容' in block, True)
    check('没点名也不问就不读',
          p.note_block({'kind': 'group', 'group_id': 1, 'text': 'https://example.com/'}), '')
    p.read = lambda url: {'error': '网页打不开（HTTPError 403）'}
    check('失败给明确提示',
          p.note_block({'kind': 'group', 'group_id': 1, 'at_me': True,
                        'text': 'https://example.com/ 看看'}), '【网页读取】网页打不开（HTTPError 403）')

    print('')
    if FAILS:
        print('失败 %d 项：%s' % (len(FAILS), '，'.join(FAILS)))
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
