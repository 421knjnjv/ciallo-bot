"""沉默标记的生成与发送回归测试。"""
import unittest
from unittest.mock import Mock, patch

import test_cognition
from core import delivery
from plugins.onebot import OneBotPlugin
from plugins.proactive import ProactivePlugin


class SilenceMarkerTests(unittest.TestCase):
    setUp = test_cognition.IntegrationTests.setUp
    p = test_cognition.IntegrationTests.p

    def test_group_silence_variants(self):
        sender = Mock()
        self.ctx.provide('sender', sender)
        for marker, why in (('<SILENT>', 'gates'), ('<silent>', 'batch'),
                            (' <SiLeNt> ', 'followup'), ('\n\t<silent>\r\n', 'at')):
            with self.subTest(marker=marker, why=why):
                self.ctx.provide('llm', Mock(return_value=marker))
                payload = self.p('嗯', message_id=1, at_me=why == 'at')
                if why == 'batch':
                    payload['batch'] = [self.p('好的', user_id=2), payload.copy()]
                self.assertIsNone(self.persona.reply(payload, why))
                self.assertEqual(payload['_reply_outcome'], 'silent')
                self.assertNotIn('_quote_message_id', payload)
        sender.assert_not_called()

    def test_private_retry_rejects_lowercase_marker(self):
        model = Mock(side_effect=['<SILENT>', '<silent>'])
        sender = Mock(return_value=True)
        self.ctx.provide('llm', model)
        self.ctx.provide('sender', sender)
        payload = self.p('帮我解释这个函数', kind='private')
        result = self.persona.reply(payload, 'private')
        self.assertEqual(model.call_count, 2)
        self.assertIn('没能给出有效回答', result)
        self.assertTrue(payload['_delivery_fallback'])
        sender.assert_called_once_with(payload, result)

    def test_private_retry_keeps_marker_mention(self):
        text = '解释 <silent>'
        model = Mock(side_effect=[' <silent> ', text])
        sender = Mock(return_value=True)
        self.ctx.provide('llm', model)
        self.ctx.provide('sender', sender)
        payload = self.p('帮我解释这个函数', kind='private')
        self.assertEqual(self.persona.reply(payload, 'private'), text)
        self.assertEqual(model.call_count, 2)
        self.assertNotIn('_delivery_fallback', payload)
        sender.assert_called_once_with(payload, text)

    def test_media_generation_uses_same_silence_policy(self):
        model = Mock(return_value='<silent>')
        sender = Mock()
        self.ctx.provide('llm', model)
        self.ctx.provide('sender', sender)
        payload = self.p('看看', images=['https://example.com/image.png'])
        with patch.object(self.persona, 'generate') as generate:
            self.assertIsNone(self.persona.reply(payload, 'gates'))
        generate.assert_not_called()
        model.assert_called_once()
        sender.assert_not_called()
        self.assertEqual(payload['_reply_outcome'], 'silent')

    def test_tool_turn_silence_does_not_replay_generation(self):
        model = Mock()
        sender = Mock(return_value=True)
        self.ctx.provide('llm', model)
        self.ctx.provide('sender', sender)
        payload = self.p('帮我解释这个函数', at_me=True)
        trace = [{'tool': 'test', 'result': {'ok': True}}]
        with patch.object(self.persona, 'generate', return_value=('<silent>', trace)) as generate:
            result = self.persona.reply(payload, 'at')
        generate.assert_called_once()
        model.assert_not_called()
        self.assertIn('没能给出有效回答', result)
        sender.assert_called_once_with(payload, result)

    def test_marker_mention_is_sent_as_text(self):
        text = '解释 <silent>'
        sender = Mock(return_value=True)
        self.ctx.provide('llm', Mock(return_value=text))
        self.ctx.provide('sender', sender)
        payload = self.p('这个是什么意思？', message_id=1)
        self.assertEqual(self.persona.reply(payload, 'gates'), text)
        sender.assert_called_once_with(payload, text)

    def test_postprocessed_marker_never_reaches_sender(self):
        sender = Mock()
        guard = Mock()
        guard.sanitize.return_value = ' \t<SiLeNt>\n'
        self.ctx.provide('llm', Mock(return_value='普通回复'))
        self.ctx.provide('guard', guard)
        self.ctx.provide('sender', sender)
        payload = self.p('随便聊聊', message_id=1)
        self.assertIsNone(self.persona.reply(payload, 'gates'))
        guard.sanitize.assert_called_once()
        self.assertEqual(payload['_quote_message_id'], '1')
        self.assertEqual(payload['_reply_outcome'], 'silent')
        self.assertNotIn('_reply_delivery', payload)
        self.assertNotIn(self.key, self.persona.last_reply)
        sender.assert_not_called()

    def test_proactive_marker_before_and_after_guard(self):
        plugin = ProactivePlugin(self.ctx)
        plugin.setup()
        self.addCleanup(plugin.teardown)
        sender = Mock()
        guard = Mock()
        guard.sanitize.return_value = '<silent>'
        self.ctx.provide('sender', sender)
        self.ctx.provide('guard', guard)
        self.ctx.provide('llm', Mock(side_effect=['<silent>', '普通冒泡']))
        self.assertFalse(plugin.speak(7))
        guard.sanitize.assert_not_called()
        self.assertFalse(plugin.speak(7))
        guard.sanitize.assert_called_once_with('普通冒泡')
        sender.assert_not_called()
        self.assertNotIn(self.key, self.persona.last_reply)

    def test_shadow_does_not_record_marker_as_message(self):
        with patch.object(delivery, 'is_shadow', return_value=True), \
                patch.object(delivery, 'record_simulated') as record:
            result = delivery.send(self.ctx, self.p('输入'), '\n<silent> ')
            self.assertEqual(result['delivery'], 'rejected')
            self.assertEqual(result['reason'], 'silent')
            record.assert_not_called()

    def test_direct_onebot_send_checks_text_before_building_segments(self):
        onebot = OneBotPlugin(self.ctx)
        onebot.client = Mock()
        onebot.client.call.return_value = {'status': 'ok', 'retcode': 0}
        group = self.p('输入', _quote_message_id='1')
        self.assertEqual(onebot.send(group, ' <sIlEnT> ')['reason'], 'silent')
        self.assertEqual(onebot.send('<silent>', 1, kind='private')['reason'], 'silent')
        onebot.client.call.assert_not_called()
        self.assertEqual(onebot.send(group, '解释 <silent>')['delivery'], 'confirmed')
        onebot.client.call.assert_called_once_with('send_group_msg', {
            'group_id': 7,
            'message': [
                {'type': 'reply', 'data': {'id': '1'}},
                {'type': 'text', 'data': {'text': '解释 <silent>'}},
            ],
        })

    def test_marker_requires_whole_plain_text(self):
        for text in (None, '', 'silent', '`<silent>`', '<silent>。', '<silent>\n正文'):
            with self.subTest(text=text):
                self.assertFalse(delivery.is_silence_marker(text))


if __name__ == '__main__':
    unittest.main()
