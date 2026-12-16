"""Terminal UTF-8 output, Ctrl+C, and process cleanup."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import terminal_chat


def _config(root, token):
    config = {
        'owner_id': 1,
        'default_profile': 'qwen',
        'fixed_profile': 'qwen',
        'state_file': str(root / 'state.json'),
        'session_db': str(root / 'chat.sqlite3'),
        'profiles': {
            'qwen': {
                'provider': 'ollama',
                'model': 'qwen',
                'label': 'Qwen',
                'base_url': 'http://127.0.0.1:11434',
            },
        },
    }
    path = root / (token + '.json')
    path.write_text(json.dumps(config), encoding='utf-8')
    return path


def _matching_processes(token):
    if os.name == 'nt':
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.CommandLine -and $_.Name -ne 'powershell.exe' -and "
            "$_.Name -ne 'pwsh.exe' -and $_.CommandLine -like '*" + token + "*' } | "
            "ForEach-Object { $_.ProcessId }"
        )
        result = subprocess.run(
            ['powershell', '-NoProfile', '-Command', script],
            capture_output=True, text=True, errors='replace', timeout=20)
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]
    result = subprocess.run(['ps', '-eo', 'pid,args'], capture_output=True, text=True)
    return [line.strip() for line in result.stdout.splitlines() if token in line]


def _sound_fds(pid):
    fd_dir = Path('/proc') / str(pid) / 'fd'
    if not fd_dir.is_dir():
        return []
    found = []
    for item in fd_dir.iterdir():
        try:
            target = os.readlink(item)
        except OSError:
            continue
        if target.startswith('/dev/snd') or target.startswith('/dev/dsp') or target.startswith('/dev/audio'):
            found.append(target)
    return found


class ConsoleTests(unittest.TestCase):
    def test_configure_console_prints_korean_as_utf8(self):
        env = os.environ.copy()
        env.pop('PYTHONUTF8', None)
        env.pop('PYTHONIOENCODING', None)
        code = (
            'import sys\n'
            'import terminal_chat\n'
            'terminal_chat.configure_console()\n'
            'sys.stdout.write(str(sys.stdout.encoding) + "\\n")\n'
            'sys.stdout.write("한글\\n")\n'
        )
        proc = subprocess.run(
            [sys.executable, '-c', code], cwd=str(ROOT), env=env,
            capture_output=True, timeout=20)
        self.assertEqual(0, proc.returncode, proc.stderr.decode(errors='replace'))
        text = proc.stdout.decode('utf-8')
        self.assertIn('utf-8', text.lower())
        self.assertIn('한글', text)

    def test_ctrl_c_returns_and_stops_the_watcher(self):
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)

            def raise_interrupt(_prompt):
                raise KeyboardInterrupt

            before = {thread.ident for thread in threading.enumerate()}
            with patch.object(sys, 'argv', ['terminal_chat.py', '--config', str(config)]), \
                    patch('builtins.input', raise_interrupt):
                terminal_chat.main()
            leftover = [thread for thread in threading.enumerate()
                        if thread.ident not in before and thread.is_alive()]
            self.assertEqual([], leftover)
            self.assertEqual([], _matching_processes(token))

    def test_exit_leaves_no_child_process(self):
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'terminal_chat.py'), '--config', str(config)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                if os.name == 'posix' and proc.poll() is None:
                    self.assertEqual([], _sound_fds(proc.pid))
                stdout, stderr = proc.communicate(b'/exit\n', timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate(timeout=5)
                self.fail(stderr.decode(errors='replace') + stdout.decode(errors='replace'))
            self.assertEqual(0, proc.returncode, stderr.decode(errors='replace'))
            self.assertEqual([], _matching_processes(token))

    def test_sigint_leaves_no_child_process(self):
        if os.name != 'posix':
            self.skipTest('POSIX SIGINT')
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'terminal_chat.py'), '--config', str(config)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                buffer = bytearray()
                deadline = time.monotonic() + 5
                while b'qwen' not in buffer and time.monotonic() < deadline:
                    if proc.poll() is not None:
                        break
                    readable, _, _ = select.select([proc.stdout], [], [], 0.05)
                    if readable:
                        buffer.extend(os.read(proc.stdout.fileno(), 4096))
                self.assertIn(b'qwen', buffer, buffer.decode(errors='replace'))
                self.assertEqual([], _sound_fds(proc.pid))
                proc.send_signal(signal.SIGINT)
                proc.wait(5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)
                proc.stdout.close()
                proc.stderr.close()
                proc.stdin.close()
            self.assertIsNotNone(proc.poll())
            self.assertEqual([], _matching_processes(token))

    @unittest.skipUnless(os.name == 'nt', 'Windows console')
    def test_ctrl_c_closes_the_console_process(self):
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'terminal_chat.py'), '--config', str(config)],
                creationflags=subprocess.CREATE_NEW_CONSOLE)
            try:
                time.sleep(1.5)
                self.assertIsNone(proc.poll(), 'console process exited before Ctrl+C')
                sender = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), '--send-ctrl-c', str(proc.pid)],
                    timeout=15)
                self.assertEqual(0, sender.returncode, 'ctrl-c helper failed')
                proc.wait(8)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)
            self.assertEqual(0, proc.returncode)
            self.assertEqual([], _matching_processes(token))

    @unittest.skipUnless(os.name == 'nt', 'Windows console')
    def test_closing_the_console_window_stops_the_process(self):
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / 'terminal_chat.py'), '--config', str(config)],
                creationflags=subprocess.CREATE_NEW_CONSOLE)
            try:
                hwnd = None
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and hwnd is None:
                    self.assertIsNone(proc.poll(), 'console process exited before close')
                    hwnd = _visible_window(proc.pid)
                    time.sleep(0.05)
                self.assertIsNotNone(hwnd, 'console window did not appear')
                self.assertTrue(_end_task(hwnd), 'EndTask did not accept the console window')
                proc.wait(8)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)
            self.assertIsNotNone(proc.poll())
            self.assertEqual([], _matching_processes(token))

    @unittest.skipUnless(os.name == 'nt', 'Windows console')
    def test_ctrl_c_restores_the_console_code_page(self):
        with tempfile.TemporaryDirectory() as directory:
            token = 'ltbtest' + uuid.uuid4().hex[:12]
            config = _config(Path(directory), token)
            result = Path(directory) / 'codepage.txt'
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 '--code-page-roundtrip', str(config), str(result)],
                creationflags=subprocess.CREATE_NEW_CONSOLE)
            try:
                proc.wait(25)
            except subprocess.TimeoutExpired:
                pass
            finally:
                if proc.poll() is None:
                    subprocess.run(
                        ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        capture_output=True, text=True, errors='replace', timeout=20)
                    proc.wait(5)
            detail = result.read_text(encoding='utf-8') if result.is_file() else ''
            self.assertEqual(0, proc.returncode, detail)
            self.assertEqual([], _matching_processes(token))

    @unittest.skipUnless(os.name == 'nt', 'Windows console')
    def test_configure_console_enables_virtual_terminal_processing(self):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / ('ltbvt' + uuid.uuid4().hex[:12] + '.txt')
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()),
                 '--virtual-terminal', str(result)],
                creationflags=subprocess.CREATE_NEW_CONSOLE)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                pass
            finally:
                if proc.poll() is None:
                    subprocess.run(
                        ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        capture_output=True, text=True, errors='replace', timeout=20)
                    proc.wait(5)
            detail = result.read_text(encoding='utf-8') if result.is_file() else ''
            self.assertEqual(0, proc.returncode, detail)
            self.assertEqual([], _matching_processes(result.name))


def _visible_window(pid):
    import ctypes
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    found = []
    routine = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _lparam):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            found.append(hwnd)
        return True

    user.EnumWindows(routine(visit), 0)
    return found[0] if found else None


def _end_task(hwnd):
    import ctypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    return bool(user.EndTask(hwnd, False, False))


def _send_ctrl_c(pid):
    """Deliver Ctrl+C to another console without joining its process group."""
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.SetConsoleCtrlHandler(None, True)
    kernel.FreeConsole()
    if not kernel.AttachConsole(int(pid)):
        sys.exit(2)
    if not kernel.GenerateConsoleCtrlEvent(0, 0):
        sys.exit(3)
    try:
        time.sleep(1)
    except KeyboardInterrupt:
        pass
    sys.exit(0)


def _code_page_roundtrip(config, result_path):
    """Share one console with terminal_chat and compare the code page around Ctrl+C."""
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    # Ignoring Ctrl+C is inherited by children. Enable it only after spawn.
    page = 0
    for candidate in (949, 437):
        kernel.SetConsoleCP(candidate)
        kernel.SetConsoleOutputCP(candidate)
        if kernel.GetConsoleCP() == candidate and kernel.GetConsoleOutputCP() == candidate:
            page = candidate
            break
    status = 'set-code-page-failed'
    code = 5
    proc = None
    stage = 'init'
    try:
        if not page:
            return
        stage = 'spawn'
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / 'terminal_chat.py'), '--config', config])
        stage = 'wait-switch'
        deadline = time.monotonic() + 8
        switched = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                status = 'child-exited-early-' + str(proc.returncode)
                break
            if kernel.GetConsoleOutputCP() == 65001:
                switched = True
                break
            time.sleep(0.05)
        if not switched:
            if status == 'set-code-page-failed':
                status = 'did-not-switch'
            return
        stage = 'before-ctrl-c'
        time.sleep(0.6)
        if proc.poll() is not None:
            status = 'child-exited-before-ctrl-c-' + str(proc.returncode)
            return
        stage = 'generate'
        kernel.SetConsoleCtrlHandler(None, True)
        if not kernel.GenerateConsoleCtrlEvent(0, 0):
            status = 'generate-failed'
            return
        stage = 'wait-child'
        try:
            proc.wait(8)
        except KeyboardInterrupt:
            try:
                proc.wait(8)
            except KeyboardInterrupt:
                pass
        stage = 'read-back'
        deadline = time.monotonic() + 2
        after_in = int(kernel.GetConsoleCP())
        after_out = int(kernel.GetConsoleOutputCP())
        while time.monotonic() < deadline and (after_in != page or after_out != page):
            time.sleep(0.05)
            after_in = int(kernel.GetConsoleCP())
            after_out = int(kernel.GetConsoleOutputCP())
        child = proc.poll()
        status = 'before=%s after_in=%s after_out=%s child=%s' % (
            page, after_in, after_out, child)
        if after_in == page and after_out == page and child == 0:
            code = 0
        else:
            code = 6
    except BaseException as error:
        status = stage + ' ' + type(error).__name__ + ' ' + str(error)
        code = 7
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(5)
            except KeyboardInterrupt:
                pass
        with open(result_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(status + '\n')
    sys.exit(code)


def _virtual_terminal(result_path):
    """Turn virtual-terminal processing off, then require configure_console to turn it on."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetConsoleMode.restype = wintypes.BOOL
    kernel.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.SetConsoleMode.restype = wintypes.BOOL
    handle = kernel.GetStdHandle(0xFFFFFFF5)
    mode = wintypes.DWORD()
    status = 'no-console'
    code = 4
    try:
        if not handle or not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            status = 'get-mode-failed'
            return
        if not kernel.SetConsoleMode(handle, mode.value & ~0x4):
            status = 'clear-failed'
            return
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            status = 'reget-failed'
            return
        if mode.value & 0x4:
            status = 'bit-still-on'
            return
        terminal_chat.configure_console()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            status = 'get-after-failed'
            return
        status = 'mode=%s' % mode.value
        code = 0 if mode.value & 0x4 else 5
    except BaseException as error:
        status = type(error).__name__
        code = 7
    finally:
        with open(result_path, 'w', encoding='utf-8', newline='\n') as handle_file:
            handle_file.write(status + '\n')
    sys.exit(code)


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--send-ctrl-c':
        _send_ctrl_c(sys.argv[2])
    elif len(sys.argv) >= 4 and sys.argv[1] == '--code-page-roundtrip':
        _code_page_roundtrip(sys.argv[2], sys.argv[3])
    elif len(sys.argv) >= 3 and sys.argv[1] == '--virtual-terminal':
        _virtual_terminal(sys.argv[2])
    else:
        unittest.main()
