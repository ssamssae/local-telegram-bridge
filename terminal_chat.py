#!/usr/bin/env python3
"""Interactive terminal client for a local-telegram-bridge shared session."""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import uuid

try:
    import readline
except ImportError:
    readline = None

from local_bridge import BridgeError, read_config
from session_store import SessionStore, SessionStoreError

_windows_ctrl_handler = None


def _install_ctrl_c_exit(previous_console):
    """Leave immediately when the console delivers Ctrl+C.

    A Windows console read does not wake up for a generated Ctrl+C event.
    Handling the event here still stops the process, including a real keypress.
    os._exit skips the normal cleanup, so the previous code page is restored here.
    """
    if os.name != 'nt':
        return
    global _windows_ctrl_handler
    if _windows_ctrl_handler is not None:
        return
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    routine = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

    def handle(code):
        if code != 0:
            return False
        try:
            sys.stdout.write('\n')
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
        restore_console(previous_console)
        os._exit(0)

    _windows_ctrl_handler = routine(handle)
    kernel.SetConsoleCtrlHandler(_windows_ctrl_handler, True)


def _enable_virtual_terminal_output():
    """Let ESC[2K erase a line. A pipe or a failed call leaves the mode alone."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel.GetStdHandle.restype = wintypes.HANDLE
        kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetConsoleMode.restype = wintypes.BOOL
        kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.SetConsoleMode.restype = wintypes.BOOL
        # STD_OUTPUT_HANDLE is -11. DWORD is unsigned.
        handle = kernel.GetStdHandle(0xFFFFFFF5)
        if not handle:
            return
        mode = wintypes.DWORD()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        kernel.SetConsoleMode(handle, mode.value | 0x4)
    except (AttributeError, OSError, ValueError):
        return


def configure_console():
    """Use UTF-8 for Korean input and output on a Windows console."""
    if os.name != 'nt':
        return None
    previous = None
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        previous = (kernel.GetConsoleCP(), kernel.GetConsoleOutputCP())
        kernel.SetConsoleCP(65001)
        kernel.SetConsoleOutputCP(65001)
    except (AttributeError, OSError):
        previous = None
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding='utf-8', errors='replace')
        except (OSError, ValueError):
            pass
    _enable_virtual_terminal_output()
    return previous


def restore_console(previous):
    if not previous or not previous[0] or not previous[1]:
        return
    try:
        import ctypes
        kernel = ctypes.windll.kernel32
        kernel.SetConsoleCP(previous[0])
        kernel.SetConsoleOutputCP(previous[1])
    except (AttributeError, OSError):
        return


class Console:
    """Render asynchronous events without discarding the current readline buffer."""

    def __init__(self, prompt, stream=None, line_editor=None):
        self.prompt = prompt
        self.stream = stream or sys.stdout
        self.line_editor = readline if line_editor is None else line_editor
        self.lock = threading.Lock()
        self.input_active = False

    def begin_input(self):
        with self.lock:
            self.input_active = True

    def end_input(self):
        with self.lock:
            self.input_active = False

    def event(self, text):
        with self.lock:
            buffer = ''
            if self.input_active and self.line_editor is not None:
                buffer = self.line_editor.get_line_buffer()
            # macOS libedit retains the last submitted line (including its newline)
            # until the next keystroke. It is not the new prompt's pending input.
            if buffer.endswith('\n'):
                buffer = ''
            if self.input_active:
                self.stream.write('\r\x1b[2K')
            self.stream.write(text + '\n')
            if self.input_active:
                self.stream.write(self.prompt + buffer)
            self.stream.flush()


def event_text(event, label):
    if event['kind'] == 'user':
        origin = 'Telegram' if event['source'] == 'telegram' else 'Terminal'
        return origin + ' › ' + event['content']
    if event['kind'] == 'assistant':
        return label + ' › ' + event['content']
    if event['kind'] == 'clear':
        return '— ' + event['content'] + ' —'
    return '오류 › ' + event['content']


def choose_profile(config, requested):
    fixed = config.get('fixed_profile')
    profile = requested or fixed or config['default_profile']
    if fixed and profile != fixed:
        raise BridgeError('This config is fixed to profile ' + fixed)
    if profile not in config['profiles']:
        raise BridgeError('Unknown profile ' + profile)
    return profile


def _client_id():
    getuid = getattr(os, 'getuid', None)
    owner = str(getuid()) if getuid else 'local'
    return owner + '-' + uuid.uuid4().hex


def main():
    previous_signal = None
    if threading.current_thread() is threading.main_thread():
        previous_signal = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.default_int_handler)
    previous_console = configure_console()
    _install_ctrl_c_exit(previous_console)
    try:
        _main()
    finally:
        restore_console(previous_console)
        if previous_signal is not None:
            signal.signal(signal.SIGINT, previous_signal)


def _main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Private bridge JSON configuration')
    parser.add_argument('--profile', help='Configured profile, for example 20b or qwen')
    parser.add_argument('--check', action='store_true', help='Validate config and shared database only')
    args = parser.parse_args()
    config = read_config(args.config)
    profile = choose_profile(config, args.profile)
    store = SessionStore(config['session_db'])
    label = config['profiles'][profile]['label']
    if args.check:
        print('OK: ' + label + ' · ' + str(store.path))
        return

    client_id = _client_id()
    prompt = profile + ' › '
    console = Console(prompt)
    print(label + ' · shared Telegram/terminal session')
    print('/clear 새 대화 · /exit 종료 · 모델 전환 없음')
    history, pending, cursor = store.terminal_snapshot(profile)
    if history:
        print('저장된 대화 ' + str(len(history) // 2) + '턴:')
        for row in history:
            who = '나' if row['role'] == 'user' else label
            print(who + ' › ' + row['content'])
    for event in pending:
        print(event_text(event, label))
    stop = threading.Event()

    def watch():
        nonlocal cursor
        while not stop.wait(0.2):
            for event in store.events_since(profile, cursor):
                cursor = event['id']
                if (event['kind'] == 'user' and event['source'] == 'terminal' and
                        (event.get('source_key') or '').startswith(client_id + ':')):
                    continue
                console.event(event_text(event, label))

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        while True:
            console.begin_input()
            try:
                text = input(prompt).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            finally:
                console.end_input()
            if not text:
                continue
            if text in ('/exit', '/quit', '/bye'):
                return
            if text == '/help':
                console.event('/clear 새 대화 · /exit 종료 · 입력은 bridge의 영속 큐에 저장됩니다.')
                continue
            if text.startswith('/') and text not in ('/clear', '/new'):
                console.event('이 터미널에서는 /clear와 /exit만 사용할 수 있습니다.')
                continue
            kind = 'clear' if text in ('/clear', '/new') else 'chat'
            content = '' if kind == 'clear' else text
            store.enqueue(profile, 'terminal', client_id + ':' + uuid.uuid4().hex,
                          kind, content)
    finally:
        stop.set()
        watcher.join(1)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print()
        sys.exit(0)
    except (BridgeError, SessionStoreError, OSError, ValueError) as error:
        print('terminal_chat: ' + str(error), file=sys.stderr)
        sys.exit(1)
