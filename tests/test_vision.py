# -*- coding: utf-8 -*-
"""识图插件自检：取图、预处理、分类、失败兜底。"""
import base64
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import loader
from core.config import Config
from core.context import AppContext

FAILS = []
SEEN = []

PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')


def check(name, cond, extra=''):
    print(('  PASS ' if cond else '  FAIL ') + name + ((' -> ' + str(extra)) if extra and not cond else ''))
    if not cond:
        FAILS.append(name)


def main():
    config = Config('/tmp/vision-cfg.json', {})
    config.set('app.data_dir', '/tmp')
    config.set('llm.model', 'deepseek-chat')
    ctx = AppContext(config)

    def fake_raw(payload):
        SEEN.append(payload)
        content = json.dumps({'kind': 'photo', 'confidence': 0.9,
                              'text': '', 'brief': '一张红色的图', 'sensitive': False},
                             ensure_ascii=False)
        return {'choices': [{'message': {'content': content}}]}

    ctx.provide('llm:raw', fake_raw)
    loaded = loader.load_all(ctx, os.path.join(BASE, 'plugins'), only={'vision'})
    check('加载 vision 插件', [p.name for p in loaded] == ['vision'], [p.name for p in loaded])

    vision = ctx.get('vision')
    got = vision.describe('base64://' + base64.b64encode(PNG).decode())
    check('识图返回结构', isinstance(got, dict) and got.get('kind') == 'photo', got)
    check('识图返回描述', got.get('brief') == '一张红色的图', got)
    check('带 image_url', SEEN and 'image_url' in json.dumps(SEEN[-1], ensure_ascii=False), SEEN[:1])
    check('图片被预处理成 jpeg', 'data:image/jpeg;base64,' in json.dumps(SEEN[-1]), '内容类型')

    before = len(SEEN)
    sticker = vision.describe('base64://' + base64.b64encode(PNG).decode(),
                              meta={'kind': 'sticker'})
    check('表情包不调用模型', len(SEEN) == before and sticker.get('kind') == 'sticker', sticker)

    art = vision._parse('{"kind":"artwork","confidence":0.9,"brief":"一个女孩","text":""}')
    check('美术图保留可见描述', art.get('kind') == 'artwork' and art.get('brief') == '一个女孩', art)
    unknown = vision._parse('{"kind":"unknown","confidence":0.2,"brief":"可能是一个人"}')
    check('低置信度回 unknown', unknown.get('kind') == 'unknown' and not unknown.get('brief'), unknown)
    shot = vision._parse('{"kind":"screenshot","confidence":0.9,"text":"sk-FakeTest0000","brief":"","sensitive":false}')
    check('截图 key 打码', 'sk-***' in shot.get('text') and shot.get('sensitive') is True, shot)
    token = vision._parse('{"kind":"screenshot","confidence":0.9,"text":"token: abcdef123456","brief":"","sensitive":false}')
    check('截图 token 打码', 'abcdef123456' not in token.get('text') and token.get('sensitive') is True, token)

    bad = vision.describe('http://127.0.0.1:1/none.png')
    check('取图失败返回 unknown', bad.get('kind') == 'unknown', bad)

    loader.unload_all(ctx)
    print('\n结果：%s' % ('全部通过' if not FAILS else '失败 %d 项: %s' % (len(FAILS), FAILS)))
    return 1 if FAILS else 0


if __name__ == '__main__':
    raise SystemExit(main())
