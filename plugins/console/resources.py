# -*- coding: utf-8 -*-
"""控制台静态资源与插件面板资源（V10 F2-02）。

负责 MIME 表、assets/ 与 PWA otp/ 目录的安全读取、插件 frontend 面板资源，
以及插件面板元信息。对外路由仍由 plugins/console/server.py 统一鉴权后调用。
"""
import json
import os

BASE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(BASE, 'assets')
MIME = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.json': 'application/json; charset=utf-8',
    '.png': 'image/png',
    '.woff2': 'font/woff2',
    '.webmanifest': 'application/manifest+json; charset=utf-8',
}
PANEL_FILES = ('panel.html', 'panel.css', 'panel.js', 'panel.json')
OTP_EXTS = ('.html', '.js', '.css', '.webmanifest', '.png', '.svg')


def _inside(base, rel):
    """在 base 目录内解析 rel；越界或非普通文件返回 None。"""
    root = os.path.realpath(base)
    path = os.path.realpath(os.path.join(root, rel))
    if not path.startswith(root + os.sep) or not os.path.isfile(path):
        return None
    return path


def content_type(name):
    return MIME.get(os.path.splitext(name)[1].lower(), 'application/octet-stream')


def read_asset(rel):
    """读取 assets/ 下的静态文件，返回 (body, ctype) 或 None。"""
    path = _inside(ASSETS, rel)
    if path is None:
        return None
    with open(path, 'rb') as handle:
        return handle.read(), content_type(path)


def read_index():
    """读取控制台首页 index.html（文本）。"""
    path = _inside(ASSETS, 'index.html')
    if path is None:
        raise FileNotFoundError('index.html')
    with open(path, encoding='utf-8') as handle:
        return handle.read()


def read_otp(rel):
    """读取 PWA 动态码页资源，返回 (body, ctype, volatile) 或 None。"""
    base = os.path.join(ASSETS, 'otp')
    path = _inside(base, rel)
    if path is None:
        return None
    ext = os.path.splitext(path)[1].lower()
    if ext not in OTP_EXTS:
        return None
    with open(path, 'rb') as handle:
        body = handle.read()
    return body, MIME.get(ext, 'application/octet-stream'), rel in ('index.html', 'sw.js')


def read_panel(plugins_root, key, name):
    """读取插件前端面板白名单文件，返回 (body, ctype) 或 None。"""
    if name not in PANEL_FILES:
        return None
    folder = os.path.join(plugins_root, key, 'frontend')
    path = os.path.join(folder, name)
    if not os.path.isfile(path):
        return None
    ctype = MIME.get(os.path.splitext(name)[1].lower(), 'application/octet-stream')
    with open(path, 'rb') as handle:
        return handle.read(), ctype


class ResourceMixin:
    """静态资源与插件面板（元信息 / 资源读取）。"""

    def plugins_root(self):
        app = self.ctx.get('app')
        if app is not None and hasattr(app, 'plugins_root'):
            return app.plugins_root()
        return os.path.dirname(BASE)

    def panel_dir(self, key):
        return os.path.join(self.plugins_root(), key, 'frontend')

    def panel_meta(self, key):
        """插件配置面板的三种形态：panel.json（声明式）/panel.js（自定义）/panel.html（静态）。"""
        if key not in self.ctx.plugins:
            return None
        folder = self.panel_dir(key)
        html_path = os.path.join(folder, 'panel.html')
        js_path = os.path.join(folder, 'panel.js')
        json_path = os.path.join(folder, 'panel.json')
        has_html, has_js, has_json = os.path.isfile(html_path), os.path.isfile(js_path), os.path.isfile(json_path)
        if not (has_html or has_js or has_json):
            return None
        title = getattr(self.ctx.plugins[key], 'name', key)
        description = ''
        if has_json:
            try:
                with open(json_path, encoding='utf-8') as handle:
                    schema = json.load(handle)
                title = schema.get('title') or title
                description = schema.get('description') or ''
                fields = schema.get('fields') or []
            except (OSError, ValueError) as error:
                self.logger.warning('插件 %s 的 panel.json 解析失败: %s', key, error)
                fields = []
                has_json = False
        else:
            fields = []
        return {
            'key': key,
            'title': title,
            'description': description,
            'fields': fields,
            'html': has_html,
            'css': os.path.isfile(os.path.join(folder, 'panel.css')),
            'js': has_js,
            'json': has_json,
        }

    def panel_asset(self, key, name):
        """只允许取这几个固定文件名，避免任何路径拼接风险。"""
        if key not in self.ctx.plugins:
            return None
        return read_panel(self.plugins_root(), key, name)
