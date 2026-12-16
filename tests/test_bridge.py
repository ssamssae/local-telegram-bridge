import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

spec = importlib.util.spec_from_file_location('local_bridge', Path(__file__).parents[1] / 'local_bridge.py')
lb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lb)


class FakeTelegram:
    def __init__(self):
        self.sent = []
        self.sent_payloads = []
        self.callbacks = []
        self.fail = False

    def call(self, method, **payload):
        if method == 'sendChatAction':
            return True
        if self.fail:
            raise lb.BridgeError('HTTP 503')
        if method == 'answerCallbackQuery':
            self.callbacks.append(payload)
            return True
        self.sent.append(payload['text'])
        self.sent_payloads.append(payload)
        return {'message_id': len(self.sent)}


class FakeModels:
    def __init__(self):
        self.calls = []
        self.fail = False

    def chat(self, name, messages):
        self.calls.append((name, messages))
        if self.fail:
            raise lb.BridgeError('HTTP 500')
        return '응답: ' + messages[-1]['content']


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = {'owner_id': 42, 'default_profile': '20b', 'history_turns': 2,
                       'max_tokens': 64, 'unload_other_profiles': True,
                       'state_file': str(Path(self.tmp.name) / 'state.json'),
                       'profiles': {
                           '20b': {'label': '20B', 'provider': 'ollama', 'model': 'test-20b', 'base_url': 'http://127.0.0.1:11434'},
                           'qwen': {'label': 'Qwen', 'provider': 'lmstudio', 'model': 'test-qwen', 'base_url': 'http://127.0.0.1:1234'}}}
        self.telegram, self.models = FakeTelegram(), FakeModels()
        self.bridge = lb.Bridge(self.config, self.telegram, self.models)

    def update(self, number, text, sender=42, chat=42, kind='private'):
        return {'update_id': number, 'message': {'text': text, 'from': {'id': sender},
                                                'chat': {'id': chat, 'type': kind}}}

    def submit(self, number, text):
        self.bridge.handle(self.update(number, text))
        self.bridge.flush()

    def callback(self, number, data='model:qwen', sender=42, chat=42, kind='private'):
        return {'update_id': number, 'callback_query': {
            'id': 'callback-' + str(number), 'data': data, 'from': {'id': sender},
            'message': {'message_id': 100, 'from': {'id': 777, 'is_bot': True},
                        'chat': {'id': chat, 'type': kind}}}}

    def test_shared_inference_lock_serializes_clients_and_releases_after_failure(self):
        self.config['inference_lock_file'] = str(Path(self.tmp.name) / 'inference.lock')
        first, second = lb.LocalModels(self.config), lb.LocalModels(self.config)
        entered, release, waiting, second_entered = [threading.Event() for _ in range(4)]
        errors = []

        def first_inference(*args):
            entered.set()
            if not release.wait(3):
                raise AssertionError('Test did not release first inference')
            raise lb.BridgeError('Simulated backend failure')

        def second_inference(*args):
            second_entered.set()
            return 'answer'

        first._chat, second._chat = first_inference, second_inference

        def run_first():
            try:
                first.chat('20b', [])
            except lb.BridgeError as error:
                errors.append(str(error))

        def run_second():
            waiting.set()
            second.chat('qwen', [])

        a, b = threading.Thread(target=run_first), threading.Thread(target=run_second)
        a.start()
        try:
            self.assertTrue(entered.wait(2))
            b.start()
            self.assertTrue(waiting.wait(2))
            self.assertFalse(second_entered.wait(0.1))
        finally:
            release.set()
            a.join(3)
            if b.ident is not None:
                b.join(3)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertTrue(second_entered.is_set())
        self.assertEqual(['Simulated backend failure'], errors)
        if os.name == 'posix':
            self.assertEqual(0o600, Path(self.config['inference_lock_file']).stat().st_mode & 0o777)

    def test_model_command_sends_buttons_without_switching_or_loading(self):
        self.submit(1, '/model')
        markup = self.telegram.sent_payloads[-1]['reply_markup']['inline_keyboard']
        self.assertEqual(['model:20b', 'model:qwen'], [row[0]['callback_data'] for row in markup])
        self.assertTrue(markup[0][0]['text'].startswith('✅'))
        self.assertEqual('20b', self.bridge.state['selected'])
        self.assertEqual([], self.models.calls)

    def test_fixed_bot_ignores_saved_selection_and_removed_commands(self):
        self.submit(1, '/qwen')
        self.submit(2, 'keep Qwen history')
        self.config['fixed_profile'] = '20b'
        self.bridge = lb.Bridge(self.config, self.telegram, self.models)
        for number, command in enumerate(['/model', '/models', '/qwen@example_bot', '/20b'], 3):
            self.submit(number, command)
            self.assertNotIn('reply_markup', self.telegram.sent_payloads[-1])
            self.assertEqual('20b', self.bridge.state['selected'])
        self.submit(7, '20B only')
        self.assertEqual('20b', self.models.calls[-1][0])
        self.assertNotIn('keep Qwen history', json.dumps(self.models.calls[-1][1]))
        self.assertEqual(2, len(self.bridge.store.history('qwen')))
        self.assertEqual('20b', lb.Bridge(self.config, self.telegram, self.models).state['selected'])

    def test_fixed_bot_old_buttons_cannot_change_binding(self):
        self.config['fixed_profile'] = '20b'
        self.bridge = lb.Bridge(self.config, self.telegram, self.models)
        self.bridge.handle(self.callback(1))
        self.bridge.flush()
        self.assertEqual('20b', self.bridge.state['selected'])
        self.assertEqual([], self.models.calls)
        self.assertNotIn('reply_markup', self.telegram.sent_payloads[-1])
        self.assertEqual(1, len(self.telegram.callbacks))

    def test_fixed_bot_menu_help_and_status_do_not_offer_model_selection(self):
        self.config['fixed_profile'] = '20b'
        self.assertEqual(['clear', 'status', 'help'],
                         [item['command'] for item in lb.bot_commands(self.config)])
        for number, command in enumerate(['/start', '/help', '/status'], 1):
            self.submit(number, command)
            self.assertNotIn('/model', self.telegram.sent[-1])

    def test_separate_fixed_bots_keep_clear_and_restart_isolated(self):
        self.config['fixed_profile'] = '20b'
        qwen_config = copy.deepcopy(self.config)
        qwen_config.update(fixed_profile='qwen', default_profile='qwen',
                           state_file=str(Path(self.tmp.name) / 'qwen.json'))
        qwen = lb.Bridge(qwen_config, self.telegram, self.models)
        self.submit(1, '20B history')
        qwen.handle(self.update(1, 'Qwen history'))
        qwen.flush()
        qwen.handle(self.update(2, '/clear'))
        qwen.flush()
        restored = lb.Bridge(qwen_config, self.telegram, self.models)
        self.assertEqual([], restored.state['histories']['qwen'])
        self.assertEqual(2, len(self.bridge.state['histories']['20b']))
        self.assertEqual('qwen', restored.state['selected'])

    def test_unknown_fixed_profile_rejected(self):
        config = copy.deepcopy(self.config)
        config['fixed_profile'] = 'missing'
        path = Path(self.tmp.name) / 'config.json'
        path.write_text(json.dumps(config))
        with self.assertRaises(lb.BridgeError):
            lb.read_config(path)

    def test_button_switch_persists_and_routes_next_question(self):
        self.submit(1, '20B history')
        self.bridge.handle(self.callback(2))
        self.bridge.flush()
        self.assertEqual('callback-2', self.telegram.callbacks[-1]['callback_query_id'])
        self.bridge = lb.Bridge(self.config, self.telegram, self.models)
        self.assertEqual('qwen', self.bridge.state['selected'])
        self.submit(3, 'Qwen question')
        self.assertEqual('qwen', self.models.calls[-1][0])
        self.assertNotIn('20B history', json.dumps(self.models.calls[-1][1]))
        self.assertEqual(2, len(self.bridge.state['histories']['20b']))

    def test_unauthorized_callbacks_cannot_switch_models(self):
        for number, args in enumerate([{'sender': 1}, {'chat': 1}, {'kind': 'group'}]):
            self.bridge.handle(self.callback(number, **args))
        self.assertEqual('20b', self.bridge.state['selected'])
        self.assertEqual([], self.telegram.callbacks)
        self.assertEqual([], self.telegram.sent)

    def test_stale_model_button_leaves_current_model_and_offers_picker(self):
        self.bridge.handle(self.callback(1, data='model:removed'))
        self.bridge.flush()
        self.assertEqual('20b', self.bridge.state['selected'])
        self.assertIn('다시 선택', self.telegram.sent[-1])
        self.assertIn('reply_markup', self.telegram.sent_payloads[-1])
        self.assertEqual(1, len(self.telegram.callbacks))

    def test_picker_keyboard_survives_delivery_failure_and_restart(self):
        self.bridge.handle(self.update(1, '/model'))
        self.telegram.fail = True
        with self.assertRaises(lb.BridgeError):
            self.bridge.flush()
        restored = lb.Bridge(self.config, self.telegram, self.models)
        self.telegram.fail = False
        restored.flush()
        buttons = self.telegram.sent_payloads[-1]['reply_markup']['inline_keyboard']
        self.assertEqual('model:qwen', buttons[1][0]['callback_data'])

    def test_callback_ack_failure_does_not_lose_selection_or_reply(self):
        self.telegram.fail = True
        self.bridge.handle(self.callback(1))
        self.assertEqual('qwen', self.bridge.state['selected'])
        self.telegram.fail = False
        self.bridge.flush()
        self.assertIn('Qwen', self.telegram.sent[-1])

    def test_old_new_command_explains_clear_without_erasing_history(self):
        self.submit(1, 'keep this')
        self.submit(2, '/new')
        self.assertEqual(2, len(self.bridge.state['histories']['20b']))
        self.assertIn('/clear', self.telegram.sent[-1])

    def test_polling_subscribes_to_button_clicks(self):
        with patch.object(self.telegram, 'call', side_effect=KeyboardInterrupt) as call:
            with self.assertRaises(KeyboardInterrupt):
                self.bridge.run()
        self.assertIn('callback_query', call.call_args.kwargs['allowed_updates'])

    def test_unauthorized_sender_and_groups_cannot_call_models(self):
        for index, args in enumerate([{'sender': 1}, {'chat': 1}, {'kind': 'group'}]):
            self.bridge.handle(self.update(index, 'hello', **args))
        self.assertEqual([], self.models.calls)
        self.assertEqual([], self.telegram.sent)
        self.assertEqual(3, self.bridge.state['offset'])

    def test_profile_selection_and_histories_survive_restart(self):
        self.submit(1, '20B 전용')
        self.submit(2, '/qwen')
        self.submit(3, '퀜 전용')
        restored = lb.Bridge(self.config, self.telegram, self.models)
        self.assertEqual('qwen', restored.state['selected'])
        self.assertEqual('20B 전용', restored.state['histories']['20b'][0]['content'])
        qwen_prompt = self.models.calls[-1][1]
        self.assertNotIn('20B 전용', json.dumps(qwen_prompt, ensure_ascii=False))

    def test_clear_only_resets_current_model(self):
        self.submit(1, 'old')
        self.submit(2, '/qwen')
        self.submit(3, 'new')
        self.submit(4, '/clear')
        self.assertEqual([], self.bridge.state['histories']['qwen'])
        self.assertEqual(2, len(self.bridge.state['histories']['20b']))

    def test_failed_inference_does_not_pollute_history(self):
        self.models.fail = True
        self.submit(1, 'fail')
        self.assertTrue(all(not rows for rows in self.bridge.state['histories'].values()))
        self.assertIn('응답 실패', self.telegram.sent[0])

    def test_outbox_recovers_without_regenerating_reply(self):
        self.bridge.handle(self.update(1, 'hello'))
        self.telegram.fail = True
        with self.assertRaises(lb.BridgeError):
            self.bridge.flush()
        restored = lb.Bridge(self.config, self.telegram, self.models)
        self.assertEqual(2, restored.state['offset'])
        self.telegram.fail = False
        restored.flush()
        self.assertEqual(1, len(self.models.calls))
        self.assertEqual(1, len(self.telegram.sent))
        self.assertEqual([], restored.state['outbox'])

    def test_unconfirmed_delivery_is_not_removed_from_outbox(self):
        self.bridge.handle(self.update(1, 'hello'))
        with patch.object(self.telegram, 'call', return_value={}):
            with self.assertRaises(lb.BridgeError):
                self.bridge.flush()
        self.assertIsNotNone(self.bridge.store.pending_outbox(self.bridge.profiles))

    def test_duplicate_update_is_not_processed_again(self):
        self.submit(10, 'hello')
        self.bridge.handle(self.update(10, 'hello'))
        self.assertEqual(1, len(self.models.calls))

    def test_pending_reply_must_be_flushed_before_next_update(self):
        self.bridge.handle(self.update(1, 'hello'))
        with self.assertRaises(lb.BridgeError):
            self.bridge.handle(self.update(2, 'next'))

    def test_history_bound_preserves_complete_turns(self):
        for index in range(8):
            self.submit(index, str(index))
        self.assertEqual(['user', 'assistant'] * 2,
                         [x['role'] for x in self.bridge.state['histories']['20b']])
        self.assertEqual('6', self.bridge.state['histories']['20b'][0]['content'])

    def test_state_file_is_private(self):
        self.submit(1, '/status')
        self.assertTrue(Path(self.config['state_file']).is_file())
        if os.name == 'posix':
            self.assertEqual(0o600, Path(self.config['state_file']).stat().st_mode & 0o777)

    def test_bot_command_suffix(self):
        self.submit(1, '/qwen@example_bot')
        self.assertEqual('qwen', self.bridge.state['selected'])

    def test_unsupported_media_gets_explanation(self):
        self.submit(1, '')
        self.assertIn('텍스트', self.telegram.sent[0])
        self.assertEqual([], self.models.calls)

    def test_chunks_roundtrip_emoji_within_utf16_limit(self):
        text = '가😀' * 4000
        parts = lb.split_message(text)
        self.assertEqual(text, ''.join(parts))
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 3800 for p in parts))

    def test_remote_backend_rejected(self):
        config = copy.deepcopy(self.config)
        config['profiles']['qwen']['base_url'] = 'https://example.com'
        path = Path(self.tmp.name) / 'config.json'
        path.write_text(json.dumps(config))
        with self.assertRaises(lb.BridgeError):
            lb.read_config(path)

    def test_request_errors_do_not_leak_token_url(self):
        token = '123:example_secret'
        with patch.object(lb.urllib.request, 'urlopen', side_effect=urllib.error.URLError(token)):
            with self.assertRaises(lb.BridgeError) as caught:
                lb.json_request('https://api.telegram.org/bot' + token + '/getMe')
        self.assertNotIn(token, str(caught.exception))

    def test_model_release_precedes_loading_other_model(self):
        models = lb.LocalModels(self.config)
        events = []
        with patch.object(models, 'release', side_effect=lambda p: events.append(('release', p['model']))), \
             patch.object(models, 'ensure_lmstudio', side_effect=lambda p: events.append(('load', p['model']))), \
             patch.object(lb, 'json_request', return_value={'choices': [{'message': {'content': 'OK'}}]}):
            self.assertEqual('OK', models.chat('qwen', []))
        self.assertEqual([('release', 'test-20b'), ('load', 'test-qwen')], events)

    def test_mask_secrets_keeps_filename_hides_assignment(self):
        out = lb.mask_secrets('see token.json token=abc')
        self.assertIn('token.json', out)
        self.assertNotIn('token=abc', out)
        self.assertIn('token=<redacted>', out)

    def test_terminal_delivery_masks_password_keeps_prefix_and_reply(self):
        dummy = type('B', (), {})()
        dummy._request_deliveries = lb.Bridge._request_deliveries.__get__(dummy, lb.Bridge)
        rows = dummy._request_deliveries(
            {'source': 'terminal', 'kind': 'user', 'content': 'password="two words"'},
            'ok',
        )
        self.assertTrue(rows[0].startswith('[Terminal]\n'))
        self.assertNotIn('two words', rows[0])
        self.assertEqual(rows[-1], 'ok')

    def test_lms_returns_utf8_text_without_a_windows_console(self):
        script = Path(self.tmp.name) / 'fake_lms.py'
        script.write_text(
            'import sys\n'
            'sys.stdout.buffer.write("가나다".encode("utf-8") + bytes([255]) + b"\\n")\n',
            encoding='utf-8')
        seen = {}
        real_run = lb.subprocess.run

        def spy(command, **kwargs):
            seen['encoding'] = kwargs.get('encoding')
            seen['errors'] = kwargs.get('errors')
            seen['creationflags'] = kwargs.get('creationflags')
            return real_run(command, **kwargs)

        with patch.object(lb.subprocess, 'run', side_effect=spy):
            text = lb.LocalModels(self.config).lms(
                {'lms_bin': lb.sys.executable}, str(script), timeout=15)
        self.assertIsInstance(text, str)
        self.assertIn('가나다', text)
        self.assertIn('\ufffd', text)
        self.assertEqual('utf-8', seen['encoding'])
        self.assertEqual('replace', seen['errors'])
        if os.name == 'nt':
            self.assertEqual(lb.subprocess.CREATE_NO_WINDOW, seen['creationflags'])
        else:
            self.assertIsNone(seen['creationflags'])


if __name__ == '__main__':
    unittest.main()
