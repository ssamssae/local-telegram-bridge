"""Photos, text files, voice messages and the typing indicator.

A fake Telegram server and a fake model server listen on 127.0.0.1. The bridge talks to them over
real HTTP, so the request that reaches the model is the one checked. No real bot, no real model.
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('local_bridge', ROOT / 'local_bridge.py')
lb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lb)

TOKEN = '0:demo'
PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')
JPEG = b'\xff\xd8\xff\xe0' + b'not a real picture, only the first bytes matter'


def b64(data):
    return base64.b64encode(data).decode('ascii')


class Broken:
    """A reply that stops early: fewer bytes than promised, or a chunked body without its end."""

    def __init__(self, data, chunked=False):
        self.data, self.chunked = data, chunked


class Server:
    def __init__(self, handle):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def serve(self):
                length = int(self.headers.get('Content-Length') or 0)
                status, body = handle(self.path, self.rfile.read(length) if length else b'')
                if isinstance(body, Broken):
                    self.send_response(status)
                    if body.chunked:
                        self.send_header('Transfer-Encoding', 'chunked')
                        self.end_headers()
                        self.wfile.write(b'%x\r\n%s' % (len(body.data) + 980, body.data))
                    else:
                        self.send_header('Content-Length', str(len(body.data) + 980))
                        self.end_headers()
                        self.wfile.write(body.data)
                    self.close_connection = True
                    return
                if not isinstance(body, bytes):
                    body = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = serve

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.url = 'http://127.0.0.1:' + str(self.httpd.server_address[1])
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeTelegram:
    def __init__(self):
        self.files = {}  # file_id -> (file_path, bytes)
        self.log = []  # (what, detail, when) in arrival order
        self.sent = []
        self.download_delay = 0
        self.broken = ''  # 'short', 'chunked' or 'getFile': which reply stops early
        self.server = Server(self.handle)

    def handle(self, path, raw):
        prefix = '/file/bot' + TOKEN + '/'
        if path.startswith(prefix):
            self.log.append(('download', path[len(prefix):], time.monotonic()))
            time.sleep(self.download_delay)
            for file_path, data in self.files.values():
                if file_path == path[len(prefix):]:
                    if self.broken in ('short', 'chunked'):
                        return 200, Broken(data[:20], chunked=self.broken == 'chunked')
                    return 200, data
            return 404, b''
        method, fields = path.rsplit('/', 1)[1], json.loads(raw or b'{}')
        self.log.append((method, fields, time.monotonic()))
        if method == 'getFile':
            if self.broken == 'getFile':
                return 200, Broken(b'{"ok": true, "result": {"file_', chunked=True)
            file_path, data = self.files[fields['file_id']]
            return 200, {'ok': True, 'result': {'file_path': file_path, 'file_size': len(data)}}
        if method == 'sendMessage':
            self.sent.append(fields['text'])
            return 200, {'ok': True, 'result': {'message_id': len(self.sent)}}
        return 200, {'ok': True, 'result': True}

    def names(self):
        return [name for name, _, _ in self.log]

    def times(self, wanted):
        return [when for name, _, when in self.log if name == wanted]


class FakeModel:
    def __init__(self):
        self.capabilities = ['completion', 'vision']
        self.lmstudio_rows = [{'id': 'test-qwen', 'type': 'vlm'}]
        self.chats = []  # (path, request body)
        self.delay = 0
        self.refusal = None  # (status, body) sent instead of an answer
        self.server = Server(self.handle)

    def handle(self, path, raw):
        if path == '/api/show':
            return 200, {} if self.capabilities is None else {'capabilities': self.capabilities}
        if path == '/api/v0/models':
            return 200, {'data': self.lmstudio_rows}
        if path in ('/api/chat', '/v1/chat/completions'):
            self.chats.append((path, json.loads(raw)))
            time.sleep(self.delay)
            if self.refusal:
                return self.refusal
            if path == '/api/chat':
                return 200, {'message': {'content': '가짜 답'}}
            return 200, {'choices': [{'message': {'content': '가짜 답'}}]}
        return 404, {}

    def last(self):
        return self.chats[-1][1]['messages'][-1]


class Case(unittest.TestCase):
    profile = 'eye'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.telegram, self.model = FakeTelegram(), FakeModel()
        self.addCleanup(self.telegram.server.close)
        self.addCleanup(self.model.server.close)
        for target, name, value in ((lb.Telegram, 'API', self.telegram.server.url),
                                    (lb.LocalModels, 'ensure_lmstudio', lambda models, profile: None)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config = {
            'owner_id': 42, 'default_profile': self.profile, 'fixed_profile': self.profile,
            'history_turns': 2, 'max_tokens': 64, 'unload_other_profiles': False,
            'state_file': str(Path(self.tmp.name) / 'state.json'),
            'profiles': {
                'eye': {'label': 'Eye', 'provider': 'ollama', 'model': 'test-eye',
                        'base_url': self.model.server.url},
                'qwen': {'label': 'Qwen', 'provider': 'lmstudio', 'model': 'test-qwen',
                         'base_url': self.model.server.url}}}
        self.bridge = self.open()
        # Voice tools are looked up in an empty folder unless a test puts stand-ins there.
        self.tools = Path(self.tmp.name) / 'bin'
        self.tools.mkdir()
        self.bridge.transcriber = lb.attachments.Transcriber(home=self.tmp.name)
        patcher = patch.dict(os.environ, {'PATH': str(self.tools)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def open(self):
        return lb.Bridge(self.config, lb.Telegram(TOKEN), lb.LocalModels(self.config))

    def send(self, number, **message):
        message.update({'from': {'id': 42}, 'chat': {'id': 42, 'type': 'private'}})
        self.bridge.handle({'update_id': number, 'message': message})
        self.bridge.flush()

    def photo(self, number, data=JPEG, **message):
        self.telegram.files['small'] = ('photos/small.jpg', b'\xff\xd8\xff tiny')
        self.telegram.files['large'] = ('photos/large.jpg', data)
        self.send(number, photo=[
            {'file_id': 'small', 'width': 90, 'height': 90, 'file_size': 10},
            {'file_id': 'large', 'width': 1280, 'height': 960, 'file_size': len(data)}], **message)

    def document(self, number, name, data, mime='text/plain', size=None, **message):
        self.telegram.files['doc'] = ('documents/' + name, data)
        self.send(number, document={'file_id': 'doc', 'file_name': name, 'mime_type': mime,
                                    'file_size': len(data) if size is None else size}, **message)

    def voice(self, number, **message):
        self.telegram.files['voice'] = ('voice/note.oga', b'OggS fake voice')
        self.send(number, voice={'file_id': 'voice', 'mime_type': 'audio/ogg', 'duration': 2,
                                 'file_size': 15}, **message)

    def history(self):
        return self.bridge.store.history(self.profile)


class PhotoTests(Case):
    def test_photo_reaches_ollama_as_an_image(self):
        self.photo(1, caption='뭐가 보여?')
        path, body = self.model.chats[0]
        self.assertEqual('/api/chat', path)
        self.assertEqual({'role': 'user', 'content': '뭐가 보여?', 'images': [b64(JPEG)]},
                         body['messages'][-1])
        self.assertIn({'file_id': 'large'}, [detail for _, detail, _ in self.telegram.log])
        self.assertEqual(['[Eye]\n가짜 답'], self.telegram.sent)

    def test_photo_without_words_asks_what_is_in_it(self):
        self.photo(1)
        self.assertTrue(self.model.last()['content'].strip())
        self.assertEqual([b64(JPEG)], self.model.last()['images'])

    def test_history_keeps_a_short_note_instead_of_the_picture(self):
        self.photo(1, caption='뭐가 보여?')
        self.send(2, text='그럼 색은?')
        earlier = self.model.chats[1][1]['messages'][1]
        self.assertIn('뭐가 보여?', earlier['content'])
        self.assertIn('사진', earlier['content'])
        self.assertNotIn('images', earlier)
        self.assertNotIn(b64(JPEG), json.dumps(self.history()))

    def test_picture_sent_as_a_file_is_still_a_picture(self):
        self.document(1, 'shot.png', PNG, mime='image/png')
        self.assertEqual([b64(PNG)], self.model.last()['images'])

    def test_model_that_cannot_see_gets_a_notice(self):
        self.model.capabilities = ['completion']
        self.photo(1, caption='뭐가 보여?')
        self.assertEqual([], self.model.chats)
        self.assertIn('사진을 볼 수 없습니다', self.telegram.sent[0])
        self.assertEqual([], self.history())
        self.send(2, text='글 질문')  # a refused photo does not block the next question
        self.assertEqual('글 질문', self.model.last()['content'])

    def test_server_that_does_not_say_gets_a_notice(self):
        self.model.capabilities = None
        self.photo(1)
        self.assertEqual([], self.model.chats)
        self.assertIn('"vision"', self.telegram.sent[0])

    def test_profile_setting_overrides_the_server(self):
        self.model.capabilities = None
        self.config['profiles']['eye']['vision'] = True
        self.photo(1)
        self.assertEqual([b64(JPEG)], self.model.last()['images'])

    def test_unreadable_picture_format_gets_a_notice(self):
        self.photo(1, data=b'GIF89a moving picture')
        self.assertEqual([], self.model.chats)
        self.assertIn('JPG', self.telegram.sent[0])

    def test_photo_waiting_in_the_queue_survives_a_restart(self):
        with patch.object(lb.Bridge, 'process_pending', lambda bridge: False):
            self.photo(1, caption='뭐가 보여?')
        self.assertEqual([], self.model.chats)
        self.bridge = self.open()
        self.assertTrue(self.bridge.process_pending())
        self.bridge.flush()
        self.assertEqual([b64(JPEG)], self.model.last()['images'])
        self.assertEqual({}, self.bridge.state['media'])
        self.assertEqual(['[Eye]\n가짜 답'], self.telegram.sent)


class LMStudioPhotoTests(Case):
    profile = 'qwen'

    def test_photo_reaches_lmstudio_as_an_image_url(self):
        self.photo(1, data=PNG, caption='뭐가 보여?')
        path, body = self.model.chats[0]
        self.assertEqual('/v1/chat/completions', path)
        self.assertEqual([
            {'type': 'text', 'text': '뭐가 보여?'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + b64(PNG)}}],
            body['messages'][-1]['content'])

    def test_text_only_lmstudio_model_gets_a_notice(self):
        self.model.lmstudio_rows = [{'id': 'test-qwen', 'type': 'llm'}]
        self.photo(1)
        self.assertEqual([], self.model.chats)
        self.assertIn('사진을 볼 수 없습니다', self.telegram.sent[0])

    def test_newer_lmstudio_list_is_read_too(self):
        rows = {'models': [{'key': 'other', 'capabilities': {'vision': False}},
                           {'key': 'qwen-key', 'capabilities': {'vision': True},
                            'loaded_instances': [{'id': 'test-qwen'}]}]}
        self.assertIs(True, lb.lmstudio_vision(rows, {'test-qwen'}))
        self.assertIs(False, lb.lmstudio_vision(rows, {'other'}))
        self.assertIsNone(lb.lmstudio_vision(rows, {'missing'}))


class FileTests(Case):
    def test_text_file_content_reaches_the_model(self):
        self.document(1, 'notes.md', '# 회의\n- 내일 3시\n'.encode(), caption='정리해 줘')
        content = self.model.last()['content']
        self.assertIn('정리해 줘', content)
        self.assertIn('notes.md', content)
        self.assertIn('# 회의\n- 내일 3시', content)
        self.assertNotIn('images', self.model.last())
        stored = self.history()[0]['content']
        self.assertIn('notes.md', stored)
        self.assertNotIn('내일 3시', stored)

    def test_korean_windows_text_file_is_read(self):
        self.document(1, 'memo.txt', '한글 메모'.encode('cp949'))
        self.assertIn('한글 메모', self.model.last()['content'])

    def test_long_text_file_is_cut_and_the_user_is_told(self):
        self.config['file_chars'] = 50
        self.document(1, 'long.csv', ('가' * 49 + '끝' + '나' * 500).encode())
        content = self.model.last()['content']
        self.assertIn('가' * 49 + '끝', content)
        self.assertNotIn('나', content)
        self.assertIn('50', self.telegram.sent[0])
        self.assertIn('550', self.telegram.sent[0])

    def test_big_text_file_gets_a_notice_without_a_download(self):
        cases = (('huge.log', 'text/plain'), ('rows.csv', 'text/csv'), ('book.txt', ''),
                 ('notes', 'text/markdown'))
        for number, (name, mime) in enumerate(cases, 1):
            with self.subTest(name=name):
                self.document(number, name, b'x', mime=mime, size=lb.attachments.MAX_TEXT_BYTES + 1)
                self.assertTrue(self.telegram.sent[-1].startswith(
                    '글 파일은 512KB까지만 읽습니다. 필요한 부분만 잘라서 보내주세요.'))
        self.assertEqual([], self.model.chats)
        self.assertNotIn('getFile', self.telegram.names())

    def test_big_files_that_are_not_text_get_their_own_notice_without_a_download(self):
        sheet = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        cases = (('report.pdf', 'application/pdf', 3 << 20, 'PDF는 읽지 못합니다'),
                 ('sheet.xlsx', sheet, 2 << 20, '글로 된 파일'),
                 ('movie.mp4', 'video/mp4', 9 << 20, '글로 된 파일'),
                 ('big.zip', 'application/zip', 30 << 20, '글로 된 파일'),
                 ('song.mp3', 'audio/mpeg', 5 << 20, '글로 된 파일'))
        for number, (name, mime, size, word) in enumerate(cases, 1):
            with self.subTest(name=name):
                self.document(number, name, b'x', mime=mime, size=size)
                self.assertIn(word, self.telegram.sent[-1])
                self.assertNotIn('KB', self.telegram.sent[-1])
                self.assertNotIn('20MB', self.telegram.sent[-1])
        self.assertEqual(5, len(self.telegram.sent))
        self.assertEqual([], self.model.chats)
        self.assertNotIn('getFile', self.telegram.names())
        self.assertEqual([], self.history())

    def test_the_name_or_the_type_alone_shows_a_file_is_not_text(self):
        cases = (('report.PDF', 'application/octet-stream', 'PDF는 읽지 못합니다'),
                 ('scan', 'application/pdf', 'PDF는 읽지 못합니다'),
                 ('slides.pptx', '', '글로 된 파일'),
                 ('clip', 'video/quicktime', '글로 된 파일'))
        for number, (name, mime, word) in enumerate(cases, 1):
            with self.subTest(name=name):
                self.document(number, name, b'x', mime=mime, size=4 << 20)
                self.assertIn(word, self.telegram.sent[-1])
                self.assertNotIn('KB', self.telegram.sent[-1])
        self.assertNotIn('getFile', self.telegram.names())

    def test_big_file_of_an_unknown_kind_says_it_may_not_be_text(self):
        for number, (name, mime) in enumerate((('dump.bin', 'application/octet-stream'), ('data', '')), 1):
            with self.subTest(name=name):
                self.document(number, name, b'x', mime=mime, size=3 << 20)
                self.assertIn('512KB', self.telegram.sent[-1])
                self.assertIn('글 파일이 아니면', self.telegram.sent[-1])
        self.assertEqual([], self.model.chats)
        self.assertNotIn('getFile', self.telegram.names())

    def test_code_file_labelled_as_video_is_still_read(self):
        self.document(1, 'app.ts', b'const answer: number = 42\n', mime='video/mp2t')
        self.assertIn('const answer: number = 42', self.model.last()['content'])

    def test_big_picture_in_an_unreadable_format_gets_the_picture_notice(self):
        self.document(1, 'scan.bmp', b'BM' + bytes(600 * 1024), mime='image/bmp')
        self.assertEqual([], self.model.chats)
        self.assertIn('JPG', self.telegram.sent[0])
        self.assertNotIn('KB', self.telegram.sent[0])

    def test_file_over_the_telegram_limit_gets_a_notice(self):
        self.document(1, 'movie.png', PNG, mime='image/png', size=lb.attachments.MAX_DOWNLOAD + 1)
        self.assertEqual([], self.model.chats)
        self.assertNotIn('getFile', self.telegram.names())
        self.assertIn('20MB', self.telegram.sent[0])

    def test_file_larger_than_it_claims_gets_a_notice(self):
        self.document(1, 'liar.txt', b'x' * (lb.attachments.MAX_TEXT_BYTES + 5), size=10)
        self.assertEqual([], self.model.chats)
        self.assertIn('KB', self.telegram.sent[0])

    def test_file_chars_must_be_a_positive_whole_number(self):
        for number, value in enumerate(('6000', 0, -5, 2.5, True)):
            with self.subTest(value=value):
                path = Path(self.tmp.name) / ('config%d.json' % number)
                path.write_text(json.dumps(dict(self.config, file_chars=value)), encoding='utf-8')
                with self.assertRaises(lb.BridgeError) as caught:
                    lb.read_config(path)
                self.assertIn('file_chars', str(caught.exception))
        path.write_text(json.dumps(dict(self.config, file_chars=9000)), encoding='utf-8')
        self.assertEqual(9000, lb.read_config(path)['file_chars'])

    def test_unknown_files_get_a_notice(self):
        cases = (('paper.pdf', b'%PDF-1.7 ...', 'application/pdf', 'PDF'),
                 ('sheet.xlsx', b'PK\x03\x04\x00\x00\x08\x00', 'application/zip', '글로 된 파일'),
                 ('tool.bin', b'\x7fELF\x00\x01\x02', 'application/octet-stream', '글로 된 파일'))
        for number, (name, data, mime, word) in enumerate(cases, 1):
            with self.subTest(name=name):
                self.document(number, name, data, mime=mime)
                self.assertIn(word, self.telegram.sent[-1])
        self.assertEqual([], self.model.chats)
        self.assertEqual([], self.history())

    def test_other_message_kinds_get_a_notice(self):
        self.send(1, sticker={'file_id': 'sticker'})
        self.assertEqual([], self.model.chats)
        self.assertIn('사진', self.telegram.sent[0])
        self.assertNotIn('getFile', self.telegram.names())

    def test_download_errors_do_not_show_the_token_address(self):
        with patch.object(lb.Telegram, 'API', 'http://127.0.0.1:9'):
            with self.assertRaises(lb.BridgeError) as caught:
                lb.Telegram('0:secret-demo').fetch('doc', 10)
        self.assertNotIn('secret-demo', str(caught.exception))


DIGITS = ','.join(['12345'] * 1000) + '6'  # 6000 characters; a small model spends a token on each


class RoomTests(Case):
    """How much of a file is sent, and what happens when the model cannot read that much."""

    def setUp(self):
        super().setUp()
        self.config['max_tokens'] = 1024  # the shipped default; context_length is left at 4096

    def placed(self, body, name):
        return body['messages'][-1]['content'].split('[파일: %s]\n' % name, 1)[1].rsplit('\n[파일 끝]', 1)[0]

    def test_default_settings_place_only_what_fits_beside_the_answer(self):
        self.assertEqual(6000, len(DIGITS))
        self.document(1, 'sales.csv', DIGITS.encode())
        body = self.model.chats[0][1]
        self.assertEqual({'num_ctx': 4096, 'num_predict': 1024},
                         {key: body['options'][key] for key in ('num_ctx', 'num_predict')})
        kept = self.placed(body, 'sales.csv')
        self.assertEqual(DIGITS[:len(kept)], kept)
        # One token for each character, and at least 64 tokens left for the chat template.
        sent = sum(len(message['content']) for message in body['messages'])
        self.assertLessEqual(sent + 64, 4096 - 1024)
        self.assertGreaterEqual(len(kept), 2500)  # most of the room goes to the file
        self.assertIn('앞의 %s자만 읽었습니다. 전체는 6,000자입니다.' % format(len(kept), ','),
                      self.telegram.sent[0])

    def test_a_long_question_leaves_less_room_for_the_file(self):
        self.document(1, 'sales.csv', DIGITS.encode(), caption='가' * 1000)
        body = self.model.chats[0][1]
        sent = sum(len(message['content']) for message in body['messages'])
        self.assertLessEqual(sent + 64, 4096 - 1024)
        self.assertIn('가' * 1000, body['messages'][-1]['content'])

    def test_larger_context_reads_the_whole_file(self):
        self.config['profiles']['eye']['context_length'] = 16384
        self.document(1, 'sales.csv', DIGITS.encode())
        self.assertEqual(DIGITS, self.placed(self.model.chats[0][1], 'sales.csv'))
        self.assertEqual(['[Eye]\n가짜 답'], self.telegram.sent)

    def test_file_chars_setting_is_followed(self):
        self.config['file_chars'] = 5000  # more than fits by default; the owner's choice wins
        self.document(1, 'sales.csv', DIGITS.encode())
        self.assertEqual(DIGITS[:5000], self.placed(self.model.chats[0][1], 'sales.csv'))
        self.assertIn('앞의 5,000자만 읽었습니다. 전체는 6,000자입니다.', self.telegram.sent[0])

    def test_small_context_still_reads_a_little(self):
        self.config['profiles']['eye']['context_length'] = 1024
        self.document(1, 'sales.csv', DIGITS.encode())
        self.assertEqual(DIGITS[:200], self.placed(self.model.chats[0][1], 'sales.csv'))

    def test_attachment_requests_tell_ollama_not_to_drop_text(self):
        self.document(1, 'notes.md', '# 회의'.encode())
        self.photo(2, caption='뭐가 보여?')
        self.assertEqual([False, False], [body['truncate'] for _, body in self.model.chats])

    def test_text_question_request_is_unchanged(self):
        self.send(1, text='글 질문')
        body = self.model.chats[0][1]
        self.assertEqual({'model', 'messages', 'stream', 'keep_alive', 'options'}, set(body))
        self.assertEqual({'num_ctx', 'num_predict', 'temperature'}, set(body['options']))

    def test_refusal_for_length_gets_a_notice(self):
        self.send(1, text='앞 대화')
        self.model.refusal = (400, {'error': 'the input length exceeds the context length'})
        self.document(2, 'sales.csv', DIGITS.encode())
        self.assertIs(False, self.model.chats[-1][1]['truncate'])
        notice = self.telegram.sent[-1]
        self.assertIn('글이 길어서', notice)
        self.assertIn('/clear', notice)
        self.assertNotIn('HTTP 400', notice)
        self.assertNotIn('응답 실패', notice)
        self.assertEqual(2, len(self.history()))  # only the earlier turn is kept
        self.model.refusal = None
        self.send(3, text='다음 질문')
        self.assertEqual('다음 질문', self.model.last()['content'])

    def test_other_refusals_stay_errors(self):
        self.model.refusal = (400, {'error': 'model requires more system memory'})
        self.document(1, 'notes.md', '# 회의'.encode())
        self.assertIn('응답 실패: HTTP 400', self.telegram.sent[0])
        self.model.refusal = (400, b'not json, context length')
        self.document(2, 'notes.md', '# 회의'.encode())
        self.assertIn('응답 실패: HTTP 400', self.telegram.sent[1])


class LMStudioRoomTests(Case):
    profile = 'qwen'

    def test_lmstudio_request_has_no_ollama_field(self):
        self.document(1, 'notes.md', '# 회의'.encode())
        self.assertEqual({'model', 'messages', 'stream', 'max_tokens', 'temperature'},
                         set(self.model.chats[0][1]))

    def test_lmstudio_refusal_for_length_gets_a_notice(self):
        self.model.refusal = (400, {'error': {'message': 'Trying to keep the first 5000 tokens when '
                                                         'context the overflows. However, the model is '
                                                         'loaded with context length of only 4096 tokens'}})
        self.document(1, 'sales.csv', DIGITS.encode())
        self.assertIn('글이 길어서', self.telegram.sent[0])
        self.assertNotIn('HTTP 400', self.telegram.sent[0])
        self.assertEqual([], self.history())


class BrokenDownloadTests(Case):
    """A download that stops early is a failed download, not a short file."""

    def check(self, broken):
        self.telegram.broken = broken
        self.document(1, 'notes.txt', ('회의록 ' * 300).encode())
        self.assertEqual([], self.model.chats)
        self.assertEqual(1, len(self.telegram.sent))
        self.assertIn('응답 실패', self.telegram.sent[0])
        self.assertNotIn(TOKEN, self.telegram.sent[0])
        self.assertNotIn('127.0.0.1', self.telegram.sent[0])
        self.assertEqual([], self.history())
        self.telegram.broken = ''
        self.send(2, text='다음 질문')  # the bridge is still running and answers
        self.assertEqual('다음 질문', self.model.last()['content'])
        self.assertEqual('[Eye]\n가짜 답', self.telegram.sent[1])

    def test_download_shorter_than_promised_is_not_read(self):
        self.check('short')
        self.assertIn('download', self.telegram.names())

    def test_chunked_download_that_stops_is_not_read(self):
        self.check('chunked')
        self.assertIn('download', self.telegram.names())

    def test_file_lookup_that_stops_is_not_read(self):
        self.check('getFile')
        self.assertNotIn('download', self.telegram.names())

    def test_short_download_of_a_file_over_the_limit_is_not_read(self):
        self.telegram.files['doc'] = ('documents/notes.txt', b'x' * 2000)
        self.telegram.broken = 'short'
        with self.assertRaises(lb.BridgeError) as caught:
            lb.Telegram(TOKEN).fetch('doc', 500)  # 1000 bytes promised, 20 sent
        self.assertNotIn(TOKEN, str(caught.exception))


class VoiceTests(Case):
    def stand_in(self, name, body):
        path = self.tools / name
        path.write_text('#!/bin/sh\n' + body, encoding='utf-8')
        path.chmod(0o755)

    def test_voice_without_a_tool_gets_install_help(self):
        self.voice(1)
        self.assertEqual([], self.model.chats)
        self.assertIn('음성을 글로 바꾸는 도구', self.telegram.sent[0])
        self.assertEqual([], self.history())

    @unittest.skipUnless(os.name == 'posix', 'stand-in tools are shell scripts')
    def test_voice_is_written_down_and_sent_as_text(self):
        self.stand_in('ffmpeg', 'for last; do :; done\nprintf RIFF > "$last"\n')
        self.stand_in('whisper', 'while [ $# -gt 0 ]; do [ "$1" = --output_dir ] && dir="$2"; shift; done\n'
                                 'printf "내일 회의 몇 시야\\n" > "$dir/voice.txt"\n')
        self.voice(1)
        self.assertEqual({'role': 'user', 'content': '내일 회의 몇 시야'}, self.model.last())
        self.assertIn('들은 말: 「내일 회의 몇 시야」', self.telegram.sent[0])
        self.assertIn('가짜 답', self.telegram.sent[0])
        self.assertEqual('내일 회의 몇 시야', self.history()[0]['content'])

    @unittest.skipUnless(os.name == 'posix', 'stand-in tools are shell scripts')
    def test_whisper_cli_is_used_when_its_model_is_there(self):
        models = Path(self.tmp.name) / '.local' / 'share' / 'whisper'
        models.mkdir(parents=True)
        with open(models / 'ggml-small.bin', 'wb') as stream:
            stream.truncate(11 << 20)
        self.stand_in('ffmpeg', 'for last; do :; done\nprintf RIFF > "$last"\n')
        self.stand_in('whisper-cli', 'printf " [BLANK_AUDIO] 안녕하세요\\n"\n')
        self.voice(1, caption='이거 답해 줘')
        self.assertEqual('이거 답해 줘\n\n안녕하세요', self.model.last()['content'])

    @unittest.skipUnless(os.name == 'posix', 'stand-in tools are shell scripts')
    def test_whisper_cli_without_its_model_says_how_to_get_it(self):
        self.stand_in('ffmpeg', 'exit 0\n')
        self.stand_in('whisper-cli', 'exit 0\n')
        self.voice(1)
        self.assertEqual([], self.model.chats)
        self.assertIn('ggml-small.bin', self.telegram.sent[0])

    @unittest.skipUnless(os.name == 'posix', 'stand-in tools are shell scripts')
    def test_silent_voice_gets_a_notice(self):
        self.stand_in('ffmpeg', 'for last; do :; done\nprintf RIFF > "$last"\n')
        self.stand_in('whisper', 'while [ $# -gt 0 ]; do [ "$1" = --output_dir ] && dir="$2"; shift; done\n'
                                 'printf "\\n" > "$dir/voice.txt"\n')
        self.voice(1)
        self.assertEqual([], self.model.chats)
        self.assertIn('말소리', self.telegram.sent[0])


class TypingTests(Case):
    def test_typing_continues_through_a_long_answer(self):
        self.model.delay = 1.0
        with patch.object(lb.Typing, 'interval', 0.05):
            self.send(1, text='긴 질문')
        typing = self.telegram.times('sendChatAction')
        answered = self.telegram.times('sendMessage')[0]
        self.assertGreaterEqual(len(typing), 5)
        gaps = [later - earlier for earlier, later in zip(typing, typing[1:] + [answered])]
        self.assertLess(max(gaps), 0.4)  # never a long silence; really sent every 4 s, shown for 5 s
        time.sleep(0.2)
        self.assertEqual(len(typing), len(self.telegram.times('sendChatAction')))  # stops with the answer

    def test_typing_continues_while_a_photo_is_downloaded(self):
        self.telegram.download_delay = 0.5  # the answer itself is instant, so typing is from the download
        with patch.object(lb.Typing, 'interval', 0.05):
            self.photo(1)
        [asked] = self.telegram.times('getFile')
        answered = self.telegram.times('sendMessage')[0]
        during = [when for when in self.telegram.times('sendChatAction') if asked < when < answered]
        self.assertGreaterEqual(len(during), 3)
        self.assertEqual([b64(JPEG)], self.model.last()['images'])


class ReleaseTests(unittest.TestCase):
    def test_version_and_last_feature_note(self):
        self.assertEqual('0.4.0', lb.__version__)
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertIn('0.4.0', readme)
        self.assertIn('This is the last feature update', readme)
        self.assertIn('마지막 기능 업데이트입니다', readme)

    def test_installers_copy_the_new_module(self):
        from file_lock import RUNTIME_FILES
        self.assertIn('attachments.py', RUNTIME_FILES)
        self.assertTrue(all((ROOT / name).is_file() for name in RUNTIME_FILES))


if __name__ == '__main__':
    unittest.main()
