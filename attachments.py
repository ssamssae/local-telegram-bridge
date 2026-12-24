"""Photos, text files and voice messages for a local model (standard library only).

Nothing here talks to the network. The bridge downloads the bytes and this module turns them into
what the model can read. Voice is written down by tools already on this computer; none is installed
here, and neither the sound nor the text is logged.
"""
from __future__ import annotations

import base64
import codecs
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

MAX_DOWNLOAD = 20 * 1024 * 1024  # Telegram does not hand bots anything larger
MAX_TEXT_BYTES = 512 * 1024
SPARE_TOKENS = 256  # kept free for the chat template and for characters that cost more than one token
LEAST_FILE_CHARS = 200
SHOWN = ('image/jpeg', 'image/png', 'image/webp')  # picture types the model servers read
VOICE_MEMO = 1000  # characters of a voice message kept in the conversation
HEARD_SHOWN = 300
MAX_SECONDS = 3600
VOICE_TIMEOUT = 300

UNSUPPORTED_TEXT = ('텍스트, 사진, 글 파일(txt·md·csv·코드), 음성 메시지만 받을 수 있습니다. '
                    '스티커·동영상·위치는 읽지 못합니다.')
TOO_BIG_TEXT = '20MB가 넘는 파일은 받을 수 없습니다. 줄이거나 나눠서 보내주세요.'
BIG_TEXT_FILE_TEXT = ('글 파일은 %dKB까지만 읽습니다. 필요한 부분만 잘라서 보내주세요.'
                      % (MAX_TEXT_BYTES // 1024))
BIG_UNKNOWN_FILE_TEXT = ('%dKB가 넘는 파일은 읽지 않습니다. 글 파일(txt·md·csv·json·코드)이면 필요한 부분만 '
                         '잘라서 보내주세요. 글 파일이 아니면 읽지 못합니다.' % (MAX_TEXT_BYTES // 1024))
EMPTY_FILE_TEXT = '파일이 비어 있습니다.'
PDF_TEXT = 'PDF는 읽지 못합니다. 글을 복사해서 붙여 넣거나 txt로 저장해서 보내주세요.'
NOT_TEXT_TEXT = ('글로 된 파일(txt·md·csv·json·코드)만 읽을 수 있습니다. '
                 '문서·엑셀은 txt나 csv로 저장해서 보내주세요.')
PHOTO_FORMAT_TEXT = '이 사진 형식은 읽지 못합니다. JPG나 PNG로 보내주세요.'
BLIND_TEXT = ('이 모델은 사진을 볼 수 없습니다. 사진을 보는(vision) 모델을 설정에 넣은 뒤 '
              '다시 보내주세요.')
EYES_UNKNOWN_TEXT = ('이 모델이 사진을 보는지 모델 서버가 알려 주지 않아서 보내지 않았습니다. '
                     'Ollama나 LM Studio를 새 버전으로 올리거나, 사진을 보는 모델이면 설정의 '
                     '해당 profile에 "vision": true 를 넣어주세요.')
CUT_TEXT = '※ %s파일이 길어서 앞의 %s자만 읽었습니다. 전체는 %s자입니다.'
TOO_LONG_TEXT = ('글이 길어서 이 모델이 한 번에 읽지 못합니다. 더 짧게 나눠서 보내거나 '
                 '/clear로 새 대화를 시작한 뒤 다시 보내주세요.')
HEARD_TEXT = '들은 말: 「%s」'
ASK_PHOTO = '이 사진에 무엇이 있는지 알려 주세요.'
ASK_FILE = '이 파일의 내용을 짧게 정리해 주세요.'
PHOTO_MEMO = '[사진을 보냈다]'
VOICE_PLACEHOLDER = '[음성 메시지]'

MODEL_COMMAND = ('curl -L --create-dirs -o ~/.local/share/whisper/ggml-small.bin '
                 'https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin')
NO_TOOL_TEXT = '음성을 글로 바꾸는 도구가 컴퓨터에 없습니다. 컴퓨터에 설치한 뒤 다시 보내주세요: %s'
NO_MODEL_TEXT = ('whisper-cli는 있는데 받아쓰기 모델이 없습니다. 컴퓨터에서 이 줄을 실행해 주세요'
                 '(약 490MB): ' + MODEL_COMMAND)
NO_FFMPEG_TEXT = '소리 파일을 바꾸는 ffmpeg가 컴퓨터에 없습니다. ffmpeg를 설치한 뒤 다시 보내주세요.'
BAD_SOUND_TEXT = '음성 파일을 읽지 못했습니다. 다시 녹음해서 보내주세요.'
NOTHING_TEXT = '음성에서 말소리를 찾지 못했습니다. 다시 녹음하거나 글로 보내주세요.'
LONG_SOUND_TEXT = '1시간이 넘는 음성은 글로 바꾸지 못합니다. 나눠서 보내주세요.'
SLOW_TEXT = '음성을 글로 바꾸는 데 너무 오래 걸려서 멈췄습니다. 더 짧게 나눠서 보내주세요.'
FAILED_TEXT = '음성을 글로 바꾸지 못했습니다. 글로 보내주세요.'
INSTALL = {'darwin': 'brew install whisper-cpp ffmpeg',
           'win32': 'ffmpeg (ffmpeg.org) 설치 후 pip install openai-whisper'}
INSTALL_ELSEWHERE = 'sudo apt install ffmpeg pipx && pipx install openai-whisper'

_IMAGE_SUFFIXES = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.heif')
_SOUND_SUFFIXES = ('.oga', '.ogg', '.opus', '.mp3', '.m4a', '.wav', '.flac', '.aac')
# A file's name decides first: Telegram labels a TypeScript file (.ts) as video.
_TEXT_SUFFIXES = (
    '.txt', '.md', '.markdown', '.rst', '.csv', '.tsv', '.log', '.json', '.jsonl', '.xml', '.yaml',
    '.yml', '.toml', '.ini', '.cfg', '.conf', '.html', '.htm', '.css', '.js', '.jsx', '.ts', '.tsx',
    '.py', '.rb', '.go', '.rs', '.java', '.kt', '.swift', '.dart', '.c', '.h', '.cpp', '.hpp', '.cs',
    '.php', '.lua', '.sql', '.sh', '.bat', '.ps1', '.tex', '.srt', '.vtt')
_OTHER_SUFFIXES = _SOUND_SUFFIXES + (
    '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.hwp', '.hwpx', '.odt', '.ods', '.odp',
    '.epub', '.zip', '.7z', '.rar', '.tar', '.gz', '.tgz', '.bz2', '.xz', '.jar', '.apk', '.ipa',
    '.dmg', '.iso', '.exe', '.msi', '.dll', '.mp4', '.mov', '.avi', '.mkv', '.webm', '.wmv', '.m4v',
    '.psd', '.ttf', '.otf', '.woff', '.woff2', '.sqlite', '.db')
_OTHER_TYPES = (
    'audio/', 'video/', 'font/', 'application/zip', 'application/x-zip', 'application/gzip',
    'application/x-gzip', 'application/x-7z', 'application/x-rar', 'application/vnd.rar',
    'application/x-tar', 'application/x-bzip', 'application/x-xz', 'application/java-archive',
    'application/msword', 'application/vnd.ms-', 'application/vnd.openxmlformats',
    'application/vnd.oasis.opendocument', 'application/x-hwp', 'application/haansoft',
    'application/vnd.hancom', 'application/epub', 'application/vnd.android.package-archive',
    'application/x-msdownload', 'application/x-apple-diskimage', 'application/x-iso9660')
_BOMS = ((codecs.BOM_UTF8, 'utf-8-sig'), (codecs.BOM_UTF16_LE, 'utf-16'),
         (codecs.BOM_UTF16_BE, 'utf-16'))
# Control characters that never appear in text. Tab, line breaks, form feed and ESC do.
_CONTROL = re.compile(r'[\x00-\x08\x0e-\x1a\x1c-\x1f]')
_NOT_WORDS = re.compile(r'\[[A-Z_ ]+\]')  # markers such as [BLANK_AUDIO]
_WAV_SECOND = 16000 * 2  # 16 kHz, 16 bit, one channel
_SMALLEST_MODEL = 10 << 20


class MediaNotice(Exception):
    """A sentence for the owner: what was not accepted and what to do instead."""


class Turn:
    """One attachment, ready for the model."""

    def __init__(self, text, memo, images=(), heard='', notes=()):
        self.text = text  # sent to the model now
        self.memo = memo  # kept in the conversation; no picture, no file body
        self.images = [list(image) for image in images]  # [mime type, base64]
        self.heard = heard
        self.notes = list(notes)

    def message(self):
        row = {'role': 'user', 'content': self.text}
        if self.images:
            row['images'] = self.images
        return row

    def shown(self, answer):
        heard = [HEARD_TEXT % clip(self.heard, HEARD_SHOWN)] if self.heard else []
        return '\n\n'.join(heard + [answer] + self.notes)


def clip(text, limit):
    return text if len(text) <= limit else text[:limit].rstrip() + '…'


def _suffix(name):
    return os.path.splitext(name or '')[1].lower()


def describe(message):
    """A small, JSON-safe description of the attachment in a Telegram message, or None."""
    caption = message.get('caption')
    caption = caption.strip() if isinstance(caption, str) else ''
    found = None
    sizes = message.get('photo')
    if isinstance(sizes, list) and sizes:  # one photo arrives in several sizes
        sizes = [size for size in sizes if isinstance(size, dict)]
        if sizes:
            best = max(sizes, key=lambda size: (size.get('width') or 0) * (size.get('height') or 0))
            found = ('photo', best)
    for field, kind in (('document', 'file'), ('voice', 'voice'), ('audio', 'voice')):
        if found is None and isinstance(message.get(field), dict):
            found = (kind, message[field])
    if found is None or not isinstance(found[1].get('file_id'), str):
        return None
    kind, item = found
    size, name, mime = item.get('file_size'), item.get('file_name'), item.get('mime_type')
    return {'kind': kind, 'file_id': item['file_id'], 'caption': caption,
            'size': size if isinstance(size, int) else 0,
            'name': name if isinstance(name, str) else '',
            'mime': mime if isinstance(mime, str) else ''}


def _expects_picture(item):
    return (item['kind'] == 'photo' or item['mime'].startswith('image/')
            or _suffix(item['name']) in _IMAGE_SUFFIXES)


def _sort(item):
    """'text', 'pdf' or 'other' when the file's name or type says so, else ''."""
    suffix, mime = _suffix(item['name']), item['mime'].lower()
    if suffix == '.pdf':
        return 'pdf'
    if suffix in _OTHER_SUFFIXES:
        return 'other'
    if suffix in _TEXT_SUFFIXES or mime.startswith('text/'):
        return 'text'
    if mime == 'application/pdf':
        return 'pdf'
    return 'other' if mime.startswith(_OTHER_TYPES) else ''


def download_limit(item):
    """Largest size worth downloading, and the notice for anything above it.

    A file whose name or type shows that it is not text stops here, whatever its size.
    """
    if item['kind'] != 'file' or _expects_picture(item):
        return MAX_DOWNLOAD, TOO_BIG_TEXT
    sort = _sort(item)
    if sort in ('pdf', 'other'):
        raise MediaNotice(PDF_TEXT if sort == 'pdf' else NOT_TEXT_TEXT)
    return MAX_TEXT_BYTES, BIG_TEXT_FILE_TEXT if sort == 'text' else BIG_UNKNOWN_FILE_TEXT


def file_room(context_length, max_tokens, said):
    """Characters of one text file that fit in the model's context beside the answer.

    A character is counted as a token. Digits cost that much in small models and Korean costs about
    two thirds of it, so the file, the system prompt and the question (said, in characters) fit.
    """
    try:
        room = int(context_length) - int(max_tokens)
    except (TypeError, ValueError):
        room = 0
    return max(LEAST_FILE_CHARS, room - said - SPARE_TOKENS)


def _tag(item):
    return '[파일: %s]' % item['name'] if item['name'] else '[파일]'


def placeholder(item):
    """What the queue and the terminal show before the attachment is read."""
    if item['kind'] == 'voice':
        mark = VOICE_PLACEHOLDER
    else:
        mark = PHOTO_MEMO if _expects_picture(item) else _tag(item)
    return '\n\n'.join(part for part in (item['caption'], mark) if part)


def image_type(data):
    """The picture type, or '' when the bytes are not a picture."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    if data.startswith(b'GIF8'):
        return 'image/gif'
    if data[4:8] == b'ftyp' and data[8:12] in (b'heic', b'heix', b'mif1', b'msf1'):
        return 'image/heic'
    return ''


def text_of(data):
    """The text of a plain text file. Anything else stops with a notice."""
    if data.startswith(b'%PDF'):
        raise MediaNotice(PDF_TEXT)
    marked = [name for bom, name in _BOMS if data.startswith(bom)]
    # UTF-8 first: Korean written as CP949 does not decode as UTF-8.
    for name in marked or ('utf-8', 'cp949'):
        try:
            text = data.decode(name)
        except UnicodeDecodeError:
            continue
        if not _CONTROL.search(text):
            text = text.replace('\r\n', '\n').strip()
            if not text:
                raise MediaNotice(EMPTY_FILE_TEXT)
            return text
    raise MediaNotice(NOT_TEXT_TEXT)


def read(item, data, file_chars, transcriber=None):
    """Turn the downloaded bytes of one described attachment into a Turn."""
    if not data:
        raise MediaNotice(EMPTY_FILE_TEXT)
    caption = item['caption']
    if item['kind'] == 'voice':
        suffix = _suffix(item['name'])
        heard = (transcriber or Transcriber()).write_down(
            data, suffix if suffix in _SOUND_SUFFIXES else '.oga')
        words = '\n\n'.join(part for part in (caption, heard) if part)
        return Turn(words, clip(words, VOICE_MEMO), heard=heard)
    kind = image_type(data)
    if kind or item['kind'] == 'photo':  # some people send a picture as a file
        if kind not in SHOWN:
            raise MediaNotice(PHOTO_FORMAT_TEXT)
        words = caption or ASK_PHOTO
        return Turn(words, words + '\n\n' + PHOTO_MEMO,
                    images=[(kind, base64.b64encode(data).decode('ascii'))])
    if len(data) > MAX_TEXT_BYTES:  # only a file that was expected to be a picture is this large here
        raise MediaNotice(PHOTO_FORMAT_TEXT if _expects_picture(item) else BIG_TEXT_FILE_TEXT)
    text, notes = text_of(data), []
    file_chars = max(1, int(file_chars))
    if len(text) > file_chars:
        title = '「%s」 ' % item['name'] if item['name'] else ''
        notes.append(CUT_TEXT % (title, format(file_chars, ','), format(len(text), ',')))
        text = text[:file_chars]
    words, tag = caption or ASK_FILE, _tag(item)
    return Turn('%s\n\n%s\n%s\n[파일 끝]' % (words, tag, text), words + '\n\n' + tag, notes=notes)


class Transcriber:
    """Writes down a voice message with whisper-cli (whisper.cpp) or the Python whisper tool."""

    def __init__(self, home=None, platform=sys.platform):
        self.models = Path(home or Path.home()) / '.local' / 'share' / 'whisper'
        self.platform = platform

    def ready(self):
        """(tool name, '') when a voice message can be written down, else ('', what to do)."""
        cli, ffmpeg = shutil.which('whisper-cli'), shutil.which('ffmpeg')
        if cli and self._model() and (ffmpeg or self._afconvert()):
            return 'whisper-cli', ''
        if ffmpeg and shutil.which('whisper'):
            return 'whisper', ''
        if not cli:
            return '', NO_TOOL_TEXT % INSTALL.get(self.platform, INSTALL_ELSEWHERE)
        return '', NO_FFMPEG_TEXT if self._model() else NO_MODEL_TEXT

    def write_down(self, data, suffix='.oga', timeout=VOICE_TIMEOUT):
        tool, missing = self.ready()
        if missing:
            raise MediaNotice(missing)
        with tempfile.TemporaryDirectory(prefix='local-telegram-bridge-') as folder:
            source = Path(folder) / ('received' + suffix)
            source.write_bytes(data)
            # whisper-cli cannot read Telegram's Opus voice, so everything becomes 16 kHz WAV first.
            sound = Path(folder) / 'voice.wav'
            self._call(self._convert(str(source), str(sound)), timeout, BAD_SOUND_TEXT)
            if not sound.is_file():
                raise MediaNotice(BAD_SOUND_TEXT)
            if sound.stat().st_size > MAX_SECONDS * _WAV_SECOND + 1024:
                raise MediaNotice(LONG_SOUND_TEXT)
            if tool == 'whisper-cli':
                command = [shutil.which(tool), '-m', str(self._model()), '-f', str(sound),
                           '-l', 'auto', '-nt', '-np']
                text = self._call(command, timeout, FAILED_TEXT).decode('utf-8', 'replace')
            else:
                command = [shutil.which(tool), str(sound), '--model', 'small', '--task', 'transcribe',
                           '--output_format', 'txt', '--output_dir', folder, '--fp16', 'False',
                           '--verbose', 'False']
                self._call(command, timeout, FAILED_TEXT)
                written = Path(folder) / 'voice.txt'
                if not written.is_file():  # whisper exits 0 for sound it could not read
                    raise MediaNotice(BAD_SOUND_TEXT)
                text = written.read_text(encoding='utf-8', errors='replace')
        text = ' '.join(_NOT_WORDS.sub(' ', text).split())
        if not text:
            raise MediaNotice(NOTHING_TEXT)
        return text

    def _model(self):
        """The largest multilingual whisper.cpp model in the model folder, or None."""
        try:
            sizes = {path: path.stat().st_size for path in self.models.glob('ggml-*.bin')}
        except OSError:
            return None
        found = [path for path, size in sizes.items() if size >= _SMALLEST_MODEL]
        return max(found, key=lambda path: ('.en' not in path.name, sizes[path]), default=None)

    def _afconvert(self):
        """The sound converter that ships with macOS."""
        return shutil.which('afconvert') if self.platform == 'darwin' else None

    def _convert(self, source, target):
        ffmpeg = shutil.which('ffmpeg')
        if ffmpeg:
            # Read local files only, so a playlist posing as sound cannot open another address.
            return [ffmpeg, '-nostdin', '-v', 'error', '-y', '-protocol_whitelist', 'file',
                    '-i', source, '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le',
                    '-t', str(MAX_SECONDS + 1), target]
        return [shutil.which('afconvert') or 'afconvert', '-f', 'WAVE', '-d', 'LEI16@16000',
                '-c', '1', source, target]

    @staticmethod
    def _call(command, timeout, failed):
        options = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.PIPE,
                   'stderr': subprocess.DEVNULL, 'timeout': timeout}
        if os.name == 'nt':
            options['creationflags'] = subprocess.CREATE_NO_WINDOW
        try:
            result = subprocess.run(command, **options)
        except subprocess.TimeoutExpired:
            raise MediaNotice(SLOW_TEXT) from None
        except (OSError, ValueError):
            raise MediaNotice(failed) from None
        if result.returncode:
            raise MediaNotice(failed)
        return result.stdout
