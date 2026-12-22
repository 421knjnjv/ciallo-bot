# -*- coding: utf-8 -*-
"""控制台内置页面模板（登录 / 密钥说明 / 动态码 / 链接失效）。

从 plugins/console/__init__.py 拆出（V10 F2-02），模板内容保持原样兼容。
"""

LOGIN = """<!doctype html><html lang="zh-CN" data-theme="dark"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · ciallo-bot</title>
<style>
:root{--bg:#101318;--surface:#171b22;--border:#262c36;--text:#e9edf3;--muted:#8d97a6;
--accent:#74b9ff;--red:#ef7f8a;font:14px/1.6 system-ui,"PingFang SC",sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}
form{background:var(--surface);border:1px solid var(--border);border-radius:16px;
padding:30px 28px;width:min(340px,100%);box-shadow:0 24px 80px #0006}
.mark{width:40px;height:40px;border-radius:12px;background:var(--accent);color:#12151a;
display:grid;place-items:center;font-weight:700;margin-bottom:16px}
h1{font-size:17px;margin:0 0 4px}p.sub{color:var(--muted);font-size:12px;margin:0 0 20px}
input{width:100%;padding:10px 12px;border-radius:9px;border:1px solid var(--border);
background:#0c0f13;color:var(--text);margin-bottom:12px;font:inherit}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
button{width:100%;padding:10px;border:0;border-radius:9px;background:var(--accent);
color:#12151a;font-weight:600;cursor:pointer;font:inherit}
.err{color:var(--red);font-size:12px;height:18px;margin:0 0 8px}
.note{color:var(--muted);font-size:11px;text-align:center;margin:16px 0 0}
</style></head><body>
<form method="post" action="/login">
<div class="mark">C</div><h1>ciallo-bot · 控制台</h1>
<p class="sub">输入口令继续</p><p class="err" id="e"></p>
<input name="password" type="password" placeholder="口令" autofocus autocomplete="current-password">
<button>进入</button>
<p class="note">本地实例 · 仅监听 127.0.0.1</p>
</form></body></html>"""

KEY_LOGIN = """<!doctype html><html lang="zh-CN" data-theme="dark"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>访问 · ciallo-bot</title>
<style>
:root{--bg:#101318;--surface:#171b22;--border:#262c36;--text:#e9edf3;--muted:#8d97a6;
--accent:#74b9ff;--mono:"SFMono-Regular",Consolas,monospace;font:14px/1.7 system-ui,"PingFang SC",sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:16px;
padding:30px 28px;width:min(420px,100%);box-shadow:0 24px 80px #0006}
.mark{width:40px;height:40px;border-radius:12px;background:var(--accent);color:#12151a;
display:grid;place-items:center;font-weight:700;margin-bottom:16px}
h1{font-size:17px;margin:0 0 6px}p{color:var(--muted);font-size:12px;margin:0 0 14px}
code{display:block;background:#0c0f13;border:1px solid var(--border);border-radius:8px;
padding:10px 12px;font:12px/1.7 var(--mono);color:#cfe3ff;word-break:break-all;margin:0 0 12px}
.note{font-size:11px;color:#5f6875;margin:14px 0 0}
</style></head><body><div class="card">
<div class="mark">C</div><h1>ciallo-bot · 密钥访问</h1>
<p>这个控制台只认密钥文件签发的访问链接，没有口令可输。</p>
<p>在服务器上执行：</p>
<code>python3 tools/console-link.py</code>
<p>把输出的链接在浏览器里打开即可（一次性，默认 10 分钟有效）。</p>
<p class="note">密钥文件位于 data/console.key，权限 0600。删掉它会让所有会话和链接立即失效。</p>
</div></body></html>"""

TOTP_LOGIN = """<!doctype html><html lang="zh-CN" data-theme="dark"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>动态码 · ciallo-bot</title>
<style>
:root{--bg:#101318;--surface:#171b22;--border:#262c36;--text:#e9edf3;--muted:#8d97a6;
--accent:#74b9ff;--red:#ef7f8a;font:14px/1.7 system-ui,"PingFang SC",sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}
form{background:var(--surface);border:1px solid var(--border);border-radius:16px;
padding:30px 28px;width:min(340px,100%);box-shadow:0 24px 80px #0006}
.mark{width:40px;height:40px;border-radius:12px;background:var(--accent);color:#12151a;
display:grid;place-items:center;font-weight:700;margin-bottom:16px}
h1{font-size:17px;margin:0 0 4px}p.sub{color:var(--muted);font-size:12px;margin:0 0 20px}
input{width:100%;padding:12px;border-radius:9px;border:1px solid var(--border);background:#0c0f13;
color:var(--text);margin-bottom:12px;font:22px/1.2 "SFMono-Regular",Consolas,monospace;
letter-spacing:.35em;text-align:center}
input:focus{outline:2px solid var(--accent);outline-offset:1px}
button{width:100%;padding:10px;border:0;border-radius:9px;background:var(--accent);
color:#12151a;font-weight:600;cursor:pointer;font:inherit}
.err{color:var(--red);font-size:12px;height:18px;margin:0 0 8px}
.note{color:var(--muted);font-size:11px;text-align:center;margin:16px 0 0}
</style></head><body>
<form method="post" action="/login">
<div class="mark">C</div><h1>ciallo-bot · 动态码</h1>
<p class="sub">打开认证器，输入当前 6 位动态码。</p>
<p class="err" id="e">{error}</p>
<input name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="000000" autofocus>
<button>进入</button>
<p class="note">动态码每 30 秒变化 · 登录后保持 30 天</p>
</form></body></html>"""

TOTP_PASSWORD_LOGIN = TOTP_LOGIN.replace(
    '<input name="code"',
    '<input name="password" type="password" placeholder="口令" autocomplete="current-password" '
    'style="font:inherit;font-size:14px;letter-spacing:normal;text-align:left">'
    '<input name="code"',
)

AUTH_FAIL = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>链接无效</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#101318;color:#e9edf3;font:14px/1.7 system-ui,"PingFang SC",sans-serif;padding:20px}
.card{background:#171b22;border:1px solid #262c36;border-radius:14px;padding:26px;width:min(380px,100%)}
h1{font-size:16px;margin:0 0 8px}p{color:#8d97a6;font-size:12px;margin:0}a{color:#74b9ff;font-size:12px}
</style></head><body><div class="card"><h1>链接无效或已过期</h1>
<p>访问链接是一次性的，默认 10 分钟内有效。</p>
<p style="margin-top:12px"><a href="/login">回到入口</a></p></div></body></html>"""
