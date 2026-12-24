#!/usr/bin/env python3
"""Owner-only Telegram chat with local Ollama and LM Studio models (Python 3.9+)."""
from __future__ import annotations

import argparse
import copy
from contextlib import contextmanager, ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import attachments
from file_lock import atomic_replace, exclusive_lock, private_fd, warn_token_location
from session_store import SessionStore, SessionStoreError

__version__ = '0.4.0'


class BridgeError(Exception):
    """A diagnostic that is safe to print without exposing credentials or prompts."""


class Refused(BridgeError):
    """An HTTP error answer. The body is kept for a closer look and is never printed."""

    def __init__(self, code, body=b''):
        super().__init__('HTTP ' + str(code))
        self.body = body


@contextmanager
def inference_lock(path):
    """Serialize cooperating clients across model unload, load, and inference."""
    if not path:
        yield
        return
    with exclusive_lock(path, blocking=True):
        yield


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_BINARY', 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        private_fd(fd)
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    atomic_replace(tmp, path)


def json_request(url, payload=None, timeout=30, headers=None):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=data, headers={
        'Content-Type': 'application/json', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.load(response)
            if not isinstance(result, dict):
                raise BridgeError('Invalid response: expected a JSON object')
            return result
    except urllib.error.HTTPError as error:
        try:
            body = error.read(65536)
        except (OSError, ValueError, http.client.HTTPException):
            body = b''
        raise Refused(error.code, body) from None
    except (OSError, ValueError, http.client.HTTPException):
        # urllib exception strings can contain the full Telegram token-bearing URL.
        # http.client raises its own error when a reply stops before its end.
        raise BridgeError('Connection failed or invalid JSON response') from None


def says_too_long(body):
    """Whether a model server's error body says the text does not fit in the model's context."""
    try:
        error = json.loads(body.decode('utf-8'))['error']
    except (UnicodeError, ValueError, KeyError, TypeError):
        return False
    # Ollama sends a sentence, LM Studio a sentence or an object with a message.
    text = error.get('message') if isinstance(error, dict) else error
    return isinstance(text, str) and any(
        words in text.lower() for words in ('context length', 'context size', 'context window'))


def mask_secrets(text):
    """Hide assignment/JSON secret values. Keep names like token.json."""
    raw = text or ""
    raw = re.sub(r"\b\d{8,12}:[A-Za-z0-9_-]{20,}\b", "<redacted-token>", raw)
    raw = re.sub(r"\bsk-[A-Za-z0-9][-A-Za-z0-9]{8,}\b", "<redacted-key>", raw)
    raw = re.sub(
        r'(?i)("(?:api[_-]?key|password|passwd|secret|token|otp|비밀번호)"\s*:\s*")([^"]*)(")',
        r"\1<redacted>\3",
        raw,
    )
    raw = re.sub(
        r"(?i)(?:api[_-]?key|passwd|password|secret|(?<![A-Za-z0-9_.-])token|otp)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
        lambda m: re.sub(r"[:=]\s*.*$", "=<redacted>", m.group(0)),
        raw,
    )
    raw = re.sub(
        r"(비밀번호|비번|인증번호|인증\s*코드)\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\n]+)",
        lambda m: f"{m.group(1)}=<redacted>",
        raw,
    )
    return raw


def split_message(text, limit=3800):
    """Stay below Telegram's limit even when text contains UTF-16 surrogate pairs."""
    parts, current, units = [], [], 0
    for char in text:
        width = len(char.encode('utf-16-le')) // 2
        if units + width > limit:
            parts.append(''.join(current))
            current, units = [], 0
        current.append(char)
        units += width
    if current:
        parts.append(''.join(current))
    return parts


def read_config(path):
    config = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
    if not isinstance(config.get('owner_id'), int) or config['owner_id'] <= 0:
        raise BridgeError('Set a positive integer owner_id in the private config')
    profiles = config.get('profiles', {})
    if not profiles or config.get('default_profile') not in profiles:
        raise BridgeError('Set profiles and default_profile')
    if 'fixed_profile' in config and config['fixed_profile'] not in profiles:
        raise BridgeError('fixed_profile must name a configured profile')
    for name, profile in profiles.items():
        if not re.fullmatch('[a-z0-9_]{1,32}', name):
            raise BridgeError('Profile names must be valid Telegram commands')
        if profile.get('provider') not in ('ollama', 'lmstudio'):
            raise BridgeError('Supported providers: ollama, lmstudio')
        parsed = urllib.parse.urlparse(profile.get('base_url', ''))
        if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise BridgeError('Backend URLs must use HTTP on localhost')
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise BridgeError('Backend credentials must not appear in the URL')
        if not isinstance(profile.get('model'), str) or not profile['model']:
            raise BridgeError('Each profile needs a model identifier')
        profile.setdefault('label', profile['model'])
    config.setdefault('state_file', '~/.local/state/local-telegram-bridge/state.json')
    state_parent = Path(config['state_file']).expanduser().parent
    config.setdefault('session_db', str(state_parent / 'sessions.sqlite3'))
    if not isinstance(config['session_db'], str) or not config['session_db'].strip():
        raise BridgeError('session_db must be a private SQLite file path')
    if Path(config['session_db']).expanduser().resolve() == Path(config['state_file']).expanduser().resolve():
        raise BridgeError('session_db and state_file must use different paths')
    config.setdefault('history_turns', 6)
    config.setdefault('max_tokens', 1024)
    if 'file_chars' in config and not (type(config['file_chars']) is int and config['file_chars'] > 0):
        raise BridgeError('file_chars must be a positive whole number')
    config.setdefault('unload_other_profiles', False)
    return config


def bot_commands(config):
    commands = [{'command': 'clear', 'description': '새 대화 시작'},
                {'command': 'status', 'description': '모델과 대화 상태'},
                {'command': 'help', 'description': '사용 방법'}]
    if not config.get('fixed_profile'):
        commands.insert(0, {'command': 'model', 'description': '버튼으로 모델 선택'})
    return commands


def read_token(config):
    token = os.environ.get(config.get('token_env', 'TELEGRAM_BOT_TOKEN'), '').strip()
    if not token and config.get('token_file'):
        token_path = Path(config['token_file']).expanduser()
        warn_token_location(token_path)
        raw = token_path.read_text(encoding='utf-8').strip()
        if raw.startswith('{'):
            data = json.loads(raw)
            token = data.get('token') or data.get('api_key') or ''
        else:
            token = raw
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise BridgeError('Provide a Telegram bot token using token_env or token_file')
    return token


# Telegram fetches the first link of a message to build a preview, even if nobody taps it. A hidden
# instruction could make the AI put a secret into such a link, so link previews stay off. Only these
# two methods accept the option; captions of photos and files have no link preview.
LINK_PREVIEW_METHODS = frozenset({"sendMessage", "editMessageText"})


def without_link_preview(method, params):
    if method not in LINK_PREVIEW_METHODS:
        return params
    return {**params, "link_preview_options": {"is_disabled": True}}


class Telegram:
    API = 'https://api.telegram.org'

    def __init__(self, token):
        self.token = token

    def call(self, method, **payload):
        data = json_request(self.API + '/bot' + self.token + '/' + method,
                            without_link_preview(method, payload), timeout=40)
        if not data.get('ok'):
            raise BridgeError('Telegram rejected ' + method)
        return data.get('result')

    def fetch(self, file_id, limit):
        """Bytes of a file the owner sent: at most limit + 1, so the caller can tell it is too big."""
        info = self.call('getFile', file_id=file_id)
        path = info.get('file_path') if isinstance(info, dict) else None
        if not isinstance(path, str) or not path or '..' in path.split('/'):
            raise BridgeError('Telegram did not return the file')
        url = self.API + '/file/bot' + self.token + '/' + urllib.parse.quote(path)
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read(limit + 1)
                promised = response.headers.get('Content-Length') or ''
        except urllib.error.HTTPError as error:
            raise BridgeError('File download failed: HTTP ' + str(error.code)) from None
        except (OSError, ValueError, http.client.HTTPException):
            # urllib exception strings can contain the token-bearing URL.
            raise BridgeError('File download failed') from None
        # A connection that closes early gives fewer bytes without an error; that is not the file.
        if promised.isdecimal() and len(data) < min(int(promised), limit + 1):
            raise BridgeError('File download stopped early')
        return data


def lmstudio_vision(data, names):
    """Whether LM Studio lists one of these model names as seeing pictures. None if it does not say."""
    rows = data.get('models', data.get('data'))
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        loaded = row.get('loaded_instances')
        loaded = [item.get('id') for item in loaded if isinstance(item, dict)] if isinstance(loaded, list) else []
        if not names.intersection(name for name in (row.get('key'), row.get('id'), *loaded)
                                  if isinstance(name, str)):
            continue
        able = row.get('capabilities')
        if isinstance(able, dict) and isinstance(able.get('vision'), bool):
            return able['vision']
        if row.get('type') in ('vlm', 'llm') and 'key' not in row:
            return row['type'] == 'vlm'
    return None


def provider_messages(provider, messages):
    """Put pictures into the shape each server reads. Text-only rows pass through unchanged."""
    rows = []
    for message in messages:
        images = message.get('images')
        if not images:
            rows.append(message)
        elif provider == 'ollama':
            rows.append({'role': message['role'], 'content': message['content'],
                         'images': [data for _, data in images]})
        else:
            rows.append({'role': message['role'], 'content': [
                {'type': 'text', 'text': message['content']},
                *({'type': 'image_url', 'image_url': {'url': 'data:%s;base64,%s' % (kind, data)}}
                  for kind, data in images)]})
    return rows


class LocalModels:
    def __init__(self, config):
        self.config = config

    def lms(self, profile, *args, timeout=180):
        binary = os.path.expanduser(profile.get('lms_bin', 'lms'))
        binary = shutil.which(binary) or binary
        kwargs = {
            'capture_output': True,
            'text': True,
            'encoding': 'utf-8',
            'errors': 'replace',
            'timeout': timeout,
        }
        if os.name == 'nt':
            kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
        try:
            result = subprocess.run([binary, *args], **kwargs)
        except (OSError, subprocess.SubprocessError):
            raise BridgeError('LM Studio CLI unavailable or timed out') from None
        if result.returncode:
            raise BridgeError('LM Studio command failed; check lms and memory settings')
        return result.stdout

    def ensure_lmstudio(self, profile):
        url = profile['base_url'].rstrip('/')
        try:
            json_request(url + '/v1/models', timeout=3)
        except BridgeError:
            if sys.platform == 'darwin' and profile.get('start_app', False):
                subprocess.run(['/usr/bin/open', '-g', '-a', 'LM Studio'],
                               capture_output=True, check=True)
            port = str(urllib.parse.urlparse(url).port or 1234)
            for attempt in range(10):
                try:
                    self.lms(profile, 'server', 'start', '--port', port,
                             '--bind', '127.0.0.1', timeout=5)
                    break
                except BridgeError:
                    if attempt == 9:
                        raise
                    time.sleep(1)
        loaded = json.loads(self.lms(profile, 'ps', '--json', timeout=15))
        if not any(row.get('identifier') == profile['model'] for row in loaded):
            self.lms(profile, 'load', profile.get('load_model', profile['model']),
                     '--identifier', profile['model'], '--context-length',
                     str(profile.get('context_length', 4096)), '--parallel', '1',
                     '--no-speculative-draft-mtp', '--ttl',
                     str(profile.get('ttl_seconds', 60)), '-y')

    def release(self, profile):
        url = profile['base_url'].rstrip('/')
        try:
            if profile['provider'] == 'ollama':
                loaded = json_request(url + '/api/ps', timeout=3).get('models', [])
                for row in loaded:
                    if row.get('name', '').removesuffix(':latest') == profile['model'].removesuffix(':latest'):
                        json_request(url + '/api/generate', {
                            'model': profile['model'], 'keep_alive': 0}, timeout=30)
            else:
                # An offline peer already holds no model memory.
                json_request(url + '/v1/models', timeout=3)
                loaded = json.loads(self.lms(profile, 'ps', '--json', timeout=15))
                if any(row.get('identifier') == profile['model'] for row in loaded):
                    self.lms(profile, 'unload', profile['model'], timeout=30)
        except BridgeError:
            # Refuse to load a second large model if a reachable peer failed to unload.
            try:
                json_request(url + ('/api/ps' if profile['provider'] == 'ollama' else '/v1/models'), timeout=3)
            except BridgeError:
                return
            raise

    def sees_images(self, profile):
        """True or False from the profile's "vision" setting or the server. None if neither says."""
        if isinstance(profile.get('vision'), bool):
            return profile['vision']
        url = profile['base_url'].rstrip('/')
        if profile['provider'] == 'ollama':
            able = json_request(url + '/api/show', {'model': profile['model']}, timeout=10).get('capabilities')
            return 'vision' in able if isinstance(able, list) else None
        names = {profile['model'], profile.get('load_model', profile['model'])}
        for path in ('/api/v1/models', '/api/v0/models'):  # newer and older LM Studio
            try:
                seen = lmstudio_vision(json_request(url + path, timeout=10), names)
            except BridgeError:
                continue
            if seen is not None:
                return seen
        return None

    def chat(self, name, messages, whole=False):
        """whole: the request carries an attachment, so the server must read all of it or refuse."""
        with inference_lock(self.config.get('inference_lock_file')):
            return self._chat(name, messages, whole)

    def _chat(self, name, messages, whole=False):
        profile = self.config['profiles'][name]
        if self.config['unload_other_profiles']:
            for other_name, other in self.config['profiles'].items():
                if other_name != name:
                    self.release(other)
        url = profile['base_url'].rstrip('/')
        if profile['provider'] == 'lmstudio':
            self.ensure_lmstudio(profile)
        if any(message.get('images') for message in messages):
            seen = self.sees_images(profile)
            if not seen:
                raise attachments.MediaNotice(
                    attachments.EYES_UNKNOWN_TEXT if seen is None else attachments.BLIND_TEXT)
            messages = provider_messages(profile['provider'], messages)
        if profile['provider'] == 'lmstudio':
            path, payload = '/v1/chat/completions', {
                'model': profile['model'], 'messages': messages, 'stream': False,
                'max_tokens': self.config['max_tokens'], 'temperature': 0.2}
        else:
            path, payload = '/api/chat', {
                'model': profile['model'], 'messages': messages, 'stream': False,
                'keep_alive': str(profile.get('ttl_seconds', 60)) + 's',
                'options': {'num_ctx': profile.get('context_length', 4096),
                            'num_predict': self.config['max_tokens'], 'temperature': 0.2}}
            if whole:
                # Without this Ollama drops what does not fit, without a word, and answers anyway.
                payload['truncate'] = False
        try:
            data = json_request(url + path, payload, timeout=300)
        except Refused as refused:
            if says_too_long(refused.body):
                raise attachments.MediaNotice(attachments.TOO_LONG_TEXT) from None
            raise
        if profile['provider'] == 'lmstudio':
            choices = data.get('choices') or []
            if not isinstance(choices, list) or (choices and not isinstance(choices[0], dict)):
                raise BridgeError('Invalid model response')
            message = choices[0].get('message') if choices else {}
        else:
            message = data.get('message')
        if not isinstance(message, dict):
            raise BridgeError('Invalid model response')
        text = message.get('content')
        if not isinstance(text, str) or not text.strip():
            raise BridgeError('Model returned no answer; try a shorter question or /clear')
        return text.strip()


class Typing:
    interval = 4  # seconds; Telegram shows one "typing" action for about 5

    def __init__(self, telegram, owner):
        self.telegram, self.owner = telegram, owner
        self.stop = threading.Event()

    def __enter__(self):
        def run():
            while not self.stop.is_set():
                try:
                    self.telegram.call('sendChatAction', chat_id=self.owner, action='typing')
                except BridgeError:
                    pass
                self.stop.wait(self.interval)
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        # Let a request already on its way finish, so "typing" cannot show up after the answer.
        self.thread.join(timeout=5)


class Bridge:
    def __init__(self, config, telegram, models, bridge_id=None, store=None):
        self.config, self.telegram, self.models = config, telegram, models
        self.state_path = Path(config['state_file']).expanduser()
        config.setdefault('session_db', str(self.state_path.parent / 'sessions.sqlite3'))
        self.store = store or SessionStore(config['session_db'])
        self.transcriber = attachments.Transcriber()
        fixed = config.get('fixed_profile')
        self.profiles = [fixed] if fixed else list(config['profiles'])
        self.bridge_id = bridge_id or hashlib.sha256(
            str(self.state_path.resolve()).encode()).hexdigest()[:20]
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text(encoding='utf-8'))
        else:
            self.state = {'offset': 0, 'histories': {}, 'outbox': []}
        self.state.setdefault('selected', config['default_profile'])
        self.state.setdefault('histories', {})
        self.state.setdefault('outbox', [])
        if config.get('fixed_profile'):
            # A previous model selection must not override this bot's binding.
            self.state['selected'] = config['fixed_profile']
        if self.state['selected'] not in config['profiles']:
            raise BridgeError('Saved profile missing from config; update the private state')
        for name in self.profiles:
            rows = self.state['histories'].get(name, [])
            if (rows and not self.store.history(name)
                    and not self.store.was_cleared(name)):
                raise BridgeError('Legacy JSON history needs migrate_history.py before bridge startup')
        self._sync_history_state()

    def save(self):
        atomic_json(self.state_path, self.state)

    def _sync_history_state(self):
        # Compatibility snapshot only; SQLite is the shared source of truth.
        self.state['histories'] = {
            name: self.store.history(name) for name in self.profiles
        }

    def flush(self):
        while self.state['outbox']:
            item = self.state['outbox'][0]
            extra = {'reply_markup': item['reply_markup']} if 'reply_markup' in item else {}
            result = self.telegram.call('sendMessage', chat_id=self.config['owner_id'],
                                        text=item['text'], **extra)
            if not isinstance(result, dict) or not result.get('message_id'):
                raise BridgeError('Telegram delivery was not confirmed')
            self.state['last_delivery'] = {'message_id': result['message_id'],
                                           'update_id': item['update_id'], 'at': time.time()}
            self.state['outbox'].pop(0)
            self.save()
        while True:
            item = self.store.pending_outbox(self.profiles)
            if not item:
                break
            result = self.telegram.call('sendMessage', chat_id=self.config['owner_id'],
                                        text=item['text'])
            if not isinstance(result, dict) or not result.get('message_id'):
                raise BridgeError('Telegram delivery was not confirmed')
            self.store.mark_sent(item['id'], result['message_id'])
            self.state['last_delivery'] = {'message_id': result['message_id'],
                                           'request_id': item['request_id'], 'at': time.time()}
            self.save()

    def help(self, selected):
        rows = ['로컬 AI 채팅 · 현재: ' + self.config['profiles'][selected]['label']]
        commands = '/clear 새 대화 · /status 현재 모델 · /help 도움말'
        if not self.config.get('fixed_profile'):
            commands = '/model 모델 선택 · ' + commands
        rows += [commands,
                 '사진, 글 파일, 음성 메시지도 보낼 수 있습니다.',
                 '모델 연산은 이 컴퓨터에서 실행합니다. 메시지는 Telegram을 거칩니다.']
        return '\n'.join(rows)

    def model_picker(self, selected):
        keyboard = {'inline_keyboard': [
            [{'text': ('✅ ' if name == selected else '') + profile['label'],
              'callback_data': 'model:' + name}]
            for name, profile in self.config['profiles'].items()]}
        text = '모델을 선택하세요.\n현재: ' + self.config['profiles'][selected]['label']
        return text, keyboard

    def queue_reply(self, following, update_id, reply, markup=None):
        following['outbox'] = [{'update_id': update_id, 'text': part} for part in split_message(reply)]
        if markup and following['outbox']:
            following['outbox'][-1]['reply_markup'] = markup
        self.state = following
        # Commit generated replies and offset together BEFORE Telegram delivery.
        self.save()

    def _request_deliveries(self, request, reply):
        rows = []
        if request['source'] == 'terminal':
            shown = '/clear' if request['kind'] == 'clear' else request['content']
            rows.extend(split_message('[Terminal]\n' + mask_secrets(shown)))
        rows.extend(split_message(reply))
        return rows

    def process_pending(self):
        request = self.store.claim(self.profiles)
        if not request:
            return False
        selected = request['profile']
        label = self.config['profiles'][selected]['label']
        if request['kind'] == 'clear':
            reply = label + ' · 새 대화를 시작합니다.'
            self.store.complete_clear(request, reply,
                                      self._request_deliveries(request, reply))
        else:
            history = self.store.history(selected, self.config['history_turns'])
            prompt = self.config['profiles'][selected].get('system',
                '한국어로 명확하고 간결하게 답하세요. 파일 편집이나 명령 실행 도구는 없습니다.')
            messages = [{'role': 'system', 'content': prompt}] + history + [
                {'role': 'user', 'content': request['content']}]
            waiting = self.state.get('media', {})
            item = waiting.get(request['source_key']) if request['source'] == 'telegram' else None
            stored, shown = request, None
            try:
                if request['source'] == 'telegram':
                    # "Typing" covers the download and the voice transcription as well as the answer.
                    with Typing(self.telegram, self.config['owner_id']):
                        if item:
                            turn = self.read_attachment(item, selected, prompt)
                            messages[-1] = turn.message()
                            stored, shown = dict(request, content=turn.memo), turn.shown
                            answer = self.models.chat(selected, messages, whole=True)
                        else:
                            answer = self.models.chat(selected, messages)
                else:
                    answer = self.models.chat(selected, messages)
                reply = '[' + label + ']\n' + (shown(answer) if shown else answer)
                self.store.complete_chat(stored, answer, self.config['history_turns'],
                                         self._request_deliveries(request, reply))
            except attachments.MediaNotice as notice:
                reply = str(notice) + '\n이번 메시지는 대화에 저장하지 않았습니다.'
                self.store.fail(request, reply, self._request_deliveries(request, reply))
            except (BridgeError, subprocess.SubprocessError) as error:
                safe = str(error) if isinstance(error, BridgeError) else 'Local application could not start'
                reply = ('응답 실패: ' + safe +
                         '\n이번 질문은 대화에 저장하지 않았습니다. 다시 보내거나 /clear를 사용하세요.')
                self.store.fail(request, reply, self._request_deliveries(request, reply))
            if item:
                waiting.pop(request['source_key'], None)
        self._sync_history_state()
        self.save()
        return True

    def read_attachment(self, item, selected, system):
        limit, too_big = attachments.download_limit(item)
        if item['size'] > limit:
            raise attachments.MediaNotice(too_big)
        data = self.telegram.fetch(item['file_id'], limit)
        if len(data) > limit:
            raise attachments.MediaNotice(too_big)
        chars = self.config.get('file_chars')
        if chars is None:  # not set: what this model's context leaves beside the answer
            said = len(system) + len(item['caption'] or attachments.ASK_FILE) + len(item['name'])
            chars = attachments.file_room(self.config['profiles'][selected].get('context_length', 4096),
                                          self.config['max_tokens'], said)
        return attachments.read(item, data, chars, self.transcriber)

    def handle(self, update):
        update_id = update.get('update_id')
        if not isinstance(update_id, int) or update_id < self.state.get('offset', 0):
            return
        if self.state['outbox'] or self.store.pending_outbox(self.profiles):
            raise BridgeError('Flush pending replies before accepting another update')
        following = copy.deepcopy(self.state)
        following['offset'] = update_id + 1
        callback = update.get('callback_query')
        message = (callback.get('message') if callback else update.get('message')) or {}
        chat = message.get('chat') or {}
        sender = (callback.get('from') if callback else message.get('from')) or {}
        owner = self.config['owner_id']
        if chat.get('type') != 'private' or chat.get('id') != owner or sender.get('id') != owner:
            self.state = following
            self.save()
            return
        selected = following['selected']
        fixed = self.config.get('fixed_profile')
        if callback:
            data = callback.get('data')
            name = data[6:] if isinstance(data, str) and data.startswith('model:') else ''
            if fixed:
                reply = self.config['profiles'][selected]['label'] + ' 전용 봇입니다. 질문을 보내주세요.'
                notice = '이 봇에서는 모델을 전환하지 않습니다.'
            elif name in self.config['profiles']:
                selected = name
                following['selected'] = name
                reply = self.config['profiles'][name]['label'] + '로 전환했습니다. 질문을 보내주세요.'
                notice = '모델을 선택했습니다.'
            else:
                reply = '사용할 수 없는 모델입니다. 아래에서 다시 선택하세요.'
                notice = '모델 목록을 다시 확인하세요.'
            markup = None if fixed else self.model_picker(selected)[1]
            self.queue_reply(following, update_id, reply, markup)
            if callback.get('id'):
                try:
                    self.telegram.call('answerCallbackQuery', callback_query_id=callback['id'], text=notice)
                except BridgeError:
                    # Expired callback acknowledgements must not block the saved reply.
                    pass
            return
        text = (message.get('text') or '').strip()
        markup = None
        command, _, argument = text.partition(' ')
        command = command.split('@', 1)[0].lower()
        item = None if text else attachments.describe(message)
        if item:
            key = self.bridge_id + ':' + str(update_id)
            following.setdefault('media', {})[key] = item
            # The description must be on disk before the queue row exists: a restart processes the
            # queue first, and the queue row itself only holds a short placeholder.
            self.state['media'] = following['media']
            self.save()
            self.store.enqueue(selected, 'telegram', key, 'chat', attachments.placeholder(item))
            self.state = following
            self.save()
            self.process_pending()
            return
        if not text:
            reply = attachments.UNSUPPORTED_TEXT
        elif command in ('/start', '/help'):
            reply = self.help(selected)
        elif command == '/clear':
            self.store.enqueue(selected, 'telegram', self.bridge_id + ':' + str(update_id),
                               'clear', '')
            self.state = following
            self.save()
            self.process_pending()
            return
        elif command == '/new':
            reply = '새 대화 명령이 /clear로 바뀌었습니다. /clear를 보내주세요.'
        elif not fixed and command in ('/model', '/models'):
            reply, markup = self.model_picker(selected)
        elif command == '/status':
            count = len(self.store.history(selected)) // 2
            reply = self.help(selected) + '\n저장된 대화: ' + str(count) + '턴'
        elif not fixed and command.startswith('/') and command[1:] in self.config['profiles']:
            selected = command[1:]
            following['selected'] = selected
            reply = self.config['profiles'][selected]['label'] + '로 전환했습니다. 질문을 보내주세요.'
            if argument:
                reply += '\n이번 명령 뒤의 질문은 실행하지 않았습니다. 질문을 새 메시지로 보내주세요.'
        elif command.startswith('/'):
            reply = '알 수 없는 명령입니다. /help를 확인하세요.'
        else:
            self.store.enqueue(selected, 'telegram', self.bridge_id + ':' + str(update_id),
                               'chat', text)
            self.state = following
            self.save()
            self.process_pending()
            return
        self.queue_reply(following, update_id, reply, markup)

    def run(self):
        retry = 1
        while True:
            try:
                self.flush()
                while self.process_pending():
                    self.flush()
                updates = self.telegram.call('getUpdates', offset=self.state.get('offset', 0),
                                               timeout=1, allowed_updates=['message', 'callback_query'])
                for update in updates or []:
                    self.handle(update)
                    self.flush()
                retry = 1
            except BridgeError as error:
                print('bridge: ' + str(error), flush=True)
                time.sleep(retry)
                retry = min(30, retry * 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Private JSON configuration file')
    parser.add_argument('--check', action='store_true', help='Validate config and Telegram identity; do not poll')
    parser.add_argument('--register-commands', action='store_true', help='Update this bot’s command menu')
    parser.add_argument('--version', action='version', version=__version__)
    args = parser.parse_args()
    config = read_config(args.config)
    token = read_token(config)
    telegram = Telegram(token)
    identity = telegram.call('getMe')
    if args.check:
        print(json.dumps({'bot': identity['username'], 'profiles': list(config['profiles'])}))
        return
    if args.register_commands:
        telegram.call('setMyCommands', commands=bot_commands(config))
        print('Bot command menu updated')
        return
    lock_dir = Path.home() / '.local/state/local-telegram-bridge/locks'
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / (hashlib.sha256(token.encode()).hexdigest()[:20] + '.lock')
    try:
        with exclusive_lock(lock_path, blocking=False):
            if telegram.call('getWebhookInfo').get('url'):
                raise BridgeError('This bot has a webhook; remove it deliberately before long polling')
            print('Local Telegram bridge started: @' + identity['username'], flush=True)
            bridge = Bridge(config, telegram, LocalModels(config),
                            bridge_id=hashlib.sha256(token.encode()).hexdigest()[:20])
            with ExitStack() as workers:
                for profile in bridge.profiles:
                    workers.enter_context(bridge.store.worker_lock(profile))
                bridge.store.recover(bridge.profiles)
                bridge.run()
    except BlockingIOError:
        raise BridgeError('Another bridge process already uses this bot') from None


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (BridgeError, SessionStoreError, OSError, ValueError) as error:
        print('bridge: ' + (str(error) if isinstance(error, BridgeError) else type(error).__name__), file=sys.stderr)
        sys.exit(1)
