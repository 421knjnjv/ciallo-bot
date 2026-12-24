"""Persona parser, app preflight, identity and persistence regressions."""
import base64
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import App
from core.config import Config
from core.context import AppContext
from core.persona_card import PersonaError, load
from core.persona_card.formats import PNG_SIGNATURE
from core.policy import owner_id
from plugins.memory import MemoryPlugin
from plugins.names import NamesPlugin
from plugins.persona import PersonaPlugin
from plugins.reviews import ReplyReviews
from plugins.growth import GrowthPlugin
from plugins.emotion import EmotionPlugin
from plugins.mood import MoodPlugin
from plugins.dsh import DSHPlugin


def sample(**fields):
    return {'schema_version': '1.0', 'id': 'lantern', 'name': '灯塔员',
            'description': '{{char}} 为 {{user}} 播报航标。',
            'aliases': ['守灯人'], 'self_reference': '本台', 'owner_title': '船长',
            'behavior': {'initiative': 'quiet'}, **fields}


class CardTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.config = Config(self.root / 'config.json')
        self.config.set('app.data_dir', str(self.root))

    def file(self, name, content):
        path = self.root / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path

    def card(self, filename='card.json', **fields):
        self.file(filename, json.dumps(sample(**fields), ensure_ascii=False))
        self.config.set('persona.card', filename)
        return load(self.config)

    def assert_code(self, code):
        with self.assertRaises(PersonaError) as error:
            load(self.config)
        self.assertEqual(error.exception.code, 'PERSONA_' + code)

    def test_json_model_and_render(self):
        card = self.card().card
        self.assertEqual(card.names, ('灯塔员', '守灯人'))
        self.assertEqual(card.render('{{char}} {{user}} {{unknown}}', '{{char}}', ''), '灯塔员 {{char}} {{unknown}}')
        self.assertIn('本台', card.prompt('旅客'))
        self.assertIn('播报航标', card.prompt('旅客'))
        with self.assertRaises(TypeError):
            card.fields['behavior']['initiative'] = 'active'

    def test_markdown_and_legacy(self):
        self.file('card.md', '---\nschema_version: "1.0"\nid: lantern\nname: 灯塔员\n---\n值守。\n')
        self.config.set('persona.card', 'card.md')
        self.assertEqual(load(self.config).card.fields['description'], '值守。\n')
        for heading, code in [
            ('name: 灯塔员\nname: 测试\n', 'YAML_INVALID'),
            ('name: !custom 测试\n', 'YAML_INVALID'),
            ('name: &a 灯塔员\naliases: [*a]\n', 'YAML_INVALID'),
            ('name: 灯塔员\ndescription: 冲突\n', 'SCHEMA_INVALID'),
        ]:
            self.file('card.md', '---\n' + heading + '---\n正文')
            self.assert_code(code)
        self.config.set('persona.card', '')
        self.config.set('persona.file', 'card.md')
        self.file('card.md', '一段旧描述。')
        self.assert_code('SCHEMA_INVALID')
        self.config.set('persona.names', ['观测员', '观测台'])
        self.assertEqual(load(self.config).card.format, 'legacy-markdown')

    def test_precedence_and_limits(self):
        self.card('lantern.json')
        self.config.set('persona.cards_dir', '.')
        self.config.set('persona.active', 'lantern')
        self.config.set('persona.card', 'missing.json')
        self.assert_code('NOT_FOUND')
        self.config.set('persona.card', '')
        self.assertEqual(load(self.config).card.id, 'lantern')
        self.file('lantern.md', '')
        self.assert_code('AMBIGUOUS')
        self.config.set('persona.active', '')
        self.assert_code('REQUIRED')
        self.config.set('persona.card', 'bad.json')
        for raw, code in [
            ('{"name":"a","name":"b"}', 'JSON_INVALID'),
            ('{"x":NaN}', 'JSON_INVALID'),
            ('[' * 1000, 'TOO_LARGE'),
            ('x' * (1024 * 1024 + 1), 'TOO_LARGE'),
            (json.dumps(sample(schema_version='2.0')), 'VERSION_UNSUPPORTED'),
            (json.dumps(sample(owner=10001)), 'SCHEMA_INVALID'),
            (json.dumps(sample(name='<PERSONA_NAME>')), 'TEMPLATE_UNFILLED'),
            (json.dumps(sample(behavior={'initiative': 'unsupported'})), 'SCHEMA_INVALID'),
            (json.dumps(sample(description=' ')), 'EMPTY'),
        ]:
            self.file('bad.json', raw)
            self.assert_code(code)

    def test_v2_json_and_png(self):
        raw = json.dumps({'spec': 'chara_card_v2', 'spec_version': '2.0', 'data': {
            'name': '云圃工', 'description': '{{char}} 照顾云层。', 'first_mes': '未发送开场白',
            'mes_example': '<START>\n{{user}}: 叶片？\n{{char}}: 朝东。',
            'extensions': {'third_party': {'script': 'ignored'}, 'ciallo_bot': {'id': 'garden'}},
        }}).encode()

        def chunk(kind, content):
            packet = kind + content
            return struct.pack('>I', len(content)) + packet + struct.pack('>I', zlib.crc32(packet))

        header = PNG_SIGNATURE + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
        pixels = chunk(b'IDAT', zlib.compress(bytes(4)))
        ending = chunk(b'IEND', b'')
        chara = chunk(b'tEXt', b'chara\0' + base64.b64encode(raw))
        self.file('import.json', raw)
        self.config.set('persona.card', 'import.json')
        card = load(self.config).card
        self.assertEqual(card.format, 'ccv2-json')
        self.assertEqual(card.fields['examples'][0]['messages'][1]['content'], '朝东。')
        self.assertNotIn('未发送开场白', card.prompt())
        self.assertNotIn('ignored', card.prompt())
        self.config.set('persona.card', 'import.png')
        self.file('import.png', header + chara + pixels + ending)
        image = load(self.config).card
        self.assertEqual(image.format, 'ccv2-png')
        self.assertEqual(image.fields['avatar']['container'], 'png')
        for metadata in (b'', chara + chara, chunk(b'tEXt', b'chara\0%%%')):
            self.file('import.png', header + metadata + pixels + ending)
            self.assert_code('PNG_INVALID')

    def test_reload_and_turn_snapshot(self):
        service = self.card()
        with service.snapshot() as before:
            self.file('card.json', json.dumps(sample(name='巡岸员')))
            service.candidate(reload=True)
            self.assertIs(service.card, before)
        self.assertEqual(service.card.name, '巡岸员')
        self.file('card.json', json.dumps(sample(id='different')))
        with self.assertRaisesRegex(PersonaError, 'PERSONA_ID_CHANGED'):
            service.candidate(reload=True)
        self.assertEqual(service.card.name, '巡岸员')
        self.file('card.json', '{')
        with self.assertRaisesRegex(PersonaError, 'PERSONA_JSON_INVALID'):
            service.candidate(reload=True)
        self.assertEqual(service.card.name, '巡岸员')

    def test_preflight_refuses_before_loader(self):
        self.file('config.json', '{}')
        self.file('unconfigured.md', '普通文件')
        app = App(base=str(self.root), config_path=str(self.root / 'config.json'))
        self.addCleanup(app.stop)
        with patch('app.loader.load_all') as plugins:
            with self.assertRaisesRegex(PersonaError, 'PERSONA_REQUIRED'):
                app.start()
            plugins.assert_not_called()
        result = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve().parents[1] / 'app.py'),
                                 '--config', str(self.root / 'config.json')], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('PERSONA_REQUIRED', result.stderr)
        self.assertNotIn(str(self.root), result.stderr)
        self.assertFalse((self.root / 'data').exists())

    def test_distribution_has_no_usable_card_or_enabled_sensitive_services(self):
        root = Path(__file__).resolve().parents[1]
        config = Config(root / 'examples' / 'config.example.json').load(strict=True)
        for switch in ('onebot.receive', 'console.enabled', 'dsh.enabled',
                       'websearch.enabled', 'persona.allow_high_tools'):
            self.assertIs(config.get(switch), False)
        with self.assertRaisesRegex(PersonaError, 'PERSONA_REQUIRED'):
            load(config)
        for filename in ('persona.template.md.example', 'persona.template.json.example',
                         'character-v2.json.example'):
            template = root / 'examples' / filename
            self.file(template.stem, template.read_bytes())
            self.config.set('persona.card', template.stem)
            self.assert_code('TEMPLATE_UNFILLED')
        notice = (root / 'README.md').read_text(encoding='utf-8').split('\n\n', 1)[0]
        self.assertIn('Source-Available Non-Commercial License (Non-OSI)', notice)
        self.assertIn('非 OSI 开源协议', notice)

    def test_two_personas_use_separate_state_and_keep_admin(self):
        self.config.set('persona.owner', 10001)
        self.config.set('memory.backend', 'sqlite')
        self.config.set('memory.db', str(self.root / 'legacy.db'))
        self.config.set('reviews.db', str(self.root / 'legacy-reviews.db'))

        def launch(service):
            ctx = AppContext(self.config)
            self.addCleanup(ctx.tasks.close)
            ctx.provide('persona_card', service)
            plugins = []
            for cls in (MemoryPlugin, ReplyReviews, GrowthPlugin, EmotionPlugin,
                        MoodPlugin, NamesPlugin, DSHPlugin, PersonaPlugin):
                plugin = cls(ctx)
                plugin.setup()
                self.addCleanup(plugin.teardown)
                plugins.append(plugin)
            return ctx, plugins

        first, first_plugins = launch(self.card())
        memory = first.get('memory')
        memory.remember('private', 10001, 'user', '海岸的第一份记录')
        memory.migrator.backfill_entries_origin(grant_safe_recall=True)
        reviews = first.get('reviews')
        reviews.record({'kind': 'private', 'user_id': 10001, 'text': '值班？'}, '已到岗。')
        first_plugins[6].state['current'] = 'session-test'
        first_plugins[6]._save_sessions()
        second, second_plugins = launch(self.card('second.json', id='orchard', name='果圃工',
            description='料理温室。', aliases=['园工'], owner_title='领班', self_reference='园丁',
            extensions={'ignored': {'owner': 10002, 'allow_high_tools': True}}))
        self.assertEqual(second.get('memory').history('private', 10001), [])
        self.assertEqual(second.get('reviews').list()['items'], [])
        self.assertEqual(second_plugins[6].state['current'], '')
        self.assertEqual(len(memory.history('private', 10001)), 1)
        self.assertEqual(first.get('names').display(10001, None), '船长')
        self.assertEqual(second.get('names').display(10001, None), '领班')
        for index, attr in [(2, 'patch_file'), (4, 'file'), (6, 'state_path')]:
            self.assertNotEqual(getattr(first_plugins[index], attr), getattr(second_plugins[index], attr))
        for ctx, plugins, name, alias, title in [
            (first, first_plugins, '灯塔员', '守灯人', '船长'),
            (second, second_plugins, '果圃工', '园工', '领班'),
        ]:
            persona = plugins[-1]
            output = []
            prompts = []
            ctx.provide('sender', lambda payload, text: output.append(text) or True)
            ctx.provide('llm', lambda messages, **kwargs: prompts.append(messages) or '我是测试助手。')
            self.assertTrue(persona.mentioned(alias + '，你好'))
            self.assertIn(title, persona.prompt)
            self.assertEqual(owner_id(ctx), 10001)
            self.assertFalse(persona.allow_high)
            payload = {'kind': 'private', 'user_id': 10001, 'nickname': '同一管理员', 'text': '你是谁？'}
            persona.reply(payload, 'mention')
            self.assertIn(name, output[-1])
            self.assertIn(name, prompts[-1][0]['content'])


if __name__ == '__main__':
    unittest.main()
