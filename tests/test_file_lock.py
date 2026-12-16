"""Cross-process locks, private modes, and atomic replace."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from file_lock import atomic_replace, exclusive_lock, token_outside_home, warn_token_location
import local_bridge as lb


def _hold_open(path):
    """Keep a readable handle that allows Windows to replace the file."""
    if os.name != 'nt':
        return open(path, 'rb')
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = ctypes.c_void_p
    share = 0x1 | 0x2 | 0x4
    handle = create(str(path), 0x80000000, share, None, 3, 0x80, None)
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        raise OSError(ctypes.get_last_error(), 'CreateFile failed')

    class Holder:
        def close(self):
            kernel.CloseHandle(ctypes.c_void_p(handle))

    return Holder()


def hold_lock(path, ready):
    with exclusive_lock(path, blocking=True):
        Path(ready).write_text('held', encoding='utf-8')
        time.sleep(30)


class FileLockTests(unittest.TestCase):
    def test_one_process_holds_the_lock_and_death_releases_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = root / 'bridge.lock'
            ready = root / 'ready'
            script = str(Path(__file__).resolve())
            holder = subprocess.Popen(
                [sys.executable, script, '--hold', str(lock), str(ready)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    if holder.poll() is not None:
                        break
                    time.sleep(0.05)
                error = holder.stderr.read() if holder.poll() is not None else b''
                self.assertTrue(ready.exists(), error.decode(errors='replace'))
                with self.assertRaises(BlockingIOError):
                    with exclusive_lock(lock, blocking=False):
                        self.fail('second process acquired the held lock')
                holder.kill()
                holder.wait(5)
                deadline = time.monotonic() + 3
                released = False
                while time.monotonic() < deadline:
                    try:
                        with exclusive_lock(lock, blocking=False):
                            released = True
                            break
                    except BlockingIOError:
                        time.sleep(0.05)
                self.assertTrue(released, 'lock stayed held after the owner was killed')
            finally:
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(5)
                holder.stdout.close()
                holder.stderr.close()

    def test_lock_file_is_private_on_posix(self):
        if os.name != 'posix':
            return
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'bridge.lock'
            with exclusive_lock(path, blocking=True):
                mode = path.stat().st_mode & 0o777
            self.assertEqual(0o600, mode)

    def test_atomic_replace_replaces_an_open_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            lb.atomic_json(path, {'value': 1})
            held = _hold_open(path)
            try:
                lb.atomic_json(path, {'value': 2})
                self.assertEqual({'value': 2}, json.loads(path.read_text(encoding='utf-8')))
                self.assertFalse(Path(str(path) + '.tmp').exists())
            finally:
                held.close()

    def test_atomic_replace_replaces_a_closed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / 'next.json'
            dst = root / 'state.json'
            dst.write_text('{"value": 1}\n', encoding='utf-8')
            src.write_text('{"value": 2}\n', encoding='utf-8')
            atomic_replace(src, dst)
            self.assertEqual('{"value": 2}\n', dst.read_text(encoding='utf-8'))
            self.assertFalse(src.exists())

    def test_token_outside_home_is_detected_and_warned(self):
        inside = Path.home() / 'local-telegram-bridge-token-check.txt'
        outside = Path('/outside-user-profile/bot-token.txt')
        if os.name == 'nt':
            outside = Path('C:/outside-user-profile/bot-token.txt')
        self.assertFalse(token_outside_home(inside))
        self.assertTrue(token_outside_home(outside))
        korean = io.StringIO()
        english = io.StringIO()
        with patch('file_lock.korean_ui', return_value=True):
            self.assertTrue(warn_token_location(outside, stream=korean, enabled=True))
        with patch('file_lock.korean_ui', return_value=False):
            self.assertTrue(warn_token_location(outside, stream=english, enabled=True))
        self.assertIn('사용자 폴더', korean.getvalue())
        self.assertIn('outside your user folder', english.getvalue())
        self.assertFalse(warn_token_location(inside, stream=korean, enabled=True))


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--hold':
        hold_lock(sys.argv[2], sys.argv[3])
    else:
        unittest.main()
