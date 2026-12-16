"""Windows logon-task installer. Real registration is created and removed."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('install_windows', ROOT / 'install_windows.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class FakeRunner:
    def __init__(self, query_code=0, end_code=0):
        self.calls = []
        self.query_code = query_code
        self.end_code = end_code
        self.xml = ''

    def __call__(self, args, check=True):
        recorded = list(args)
        self.calls.append(recorded)

        class Result:
            pass

        result = Result()
        result.stdout = 'computer\\tester\n'
        result.stderr = ''
        result.returncode = 0
        if recorded[:1] == ['whoami']:
            return result
        if '/End' in recorded:
            result.returncode = self.end_code
        if '/Query' in recorded:
            result.returncode = self.query_code
        if '/XML' in recorded:
            xml_path = recorded[recorded.index('/XML') + 1]
            self.xml = Path(xml_path).read_text(encoding='utf-16')
        if check and result.returncode != 0:
            raise SystemExit('command failed')
        return result


def _verbs(calls):
    verbs = []
    for args in calls:
        if args[:1] == ['whoami']:
            verbs.append('whoami')
            continue
        for flag in ('/Query', '/End', '/Create', '/Delete', '/Run'):
            if flag in args:
                verbs.append(flag)
                break
    return verbs


class InstallWindowsTests(unittest.TestCase):
    def _config(self, home):
        config = home / 'config.json'
        config.write_text(json.dumps({
            'owner_id': 1,
            'default_profile': 'qwen',
            'profiles': {
                'qwen': {
                    'provider': 'ollama',
                    'model': 'qwen',
                    'base_url': 'http://127.0.0.1:11434',
                },
            },
        }), encoding='utf-8')
        return config

    def test_fake_runner_schedules_pythonw_at_logon_without_admin(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = self._config(home)
            fake = FakeRunner(query_code=1)
            with patch.object(installer.Path, 'home', return_value=home), \
                    patch.dict(os.environ, {'LOCALAPPDATA': str(home / 'AppData' / 'Local')}):
                installer.main(
                    ['--config', str(config), '--instance', 'qwen'],
                    runner=fake)
            self.assertEqual(['whoami', '/Query', '/Create', '/Run'], _verbs(fake.calls))
            self.assertIn('LogonTrigger', fake.xml)
            self.assertIn('InteractiveToken', fake.xml)
            self.assertIn('LeastPrivilege', fake.xml)
            self.assertIn('PT0S', fake.xml)
            self.assertNotIn('HighestAvailable', fake.xml)
            self.assertIn('pythonw.exe', fake.xml.replace('\\', '/').lower())
            self.assertIn('start_bridge-qwen.pyw', fake.xml)
            create = [args for args in fake.calls if '/Create' in args][0]
            self.assertTrue(create[0].endswith('schtasks.exe'))
            self.assertIn('/F', create)
            self.assertIn('LocalTelegramBridge-qwen', create)
            self.assertNotIn('/RL', create)
            for name in installer.RUNTIME_FILES:
                self.assertTrue((home / '.local/share/local-telegram-bridge' / name).is_file())
            launcher = home / '.local/share/local-telegram-bridge' / 'start_bridge-qwen.pyw'
            text = launcher.read_text(encoding='utf-8')
            self.assertIn('local_bridge.py', text)
            self.assertIn(json.dumps(str(config.resolve())), text)
            self.assertIn('while True:', text)
            self.assertIn('time.sleep(10)', text)
            self.assertIn('SystemExit', text)
            self.assertFalse(Path(create[create.index('/XML') + 1]).exists())

    def test_fake_uninstall_deletes_only_the_named_task(self):
        fake = FakeRunner()
        installer.main(['--uninstall', '--instance', 'qwen'], runner=fake)
        self.assertEqual(['/Query', '/End', '/Delete'], _verbs(fake.calls))
        commands = [' '.join(args) for args in fake.calls]
        self.assertTrue(any('/Query' in command and 'LocalTelegramBridge-qwen' in command
                           for command in commands))
        self.assertTrue(any('/End' in command and 'LocalTelegramBridge-qwen' in command
                           for command in commands))
        self.assertTrue(any('/Delete' in command and 'LocalTelegramBridge-qwen' in command
                           for command in commands))
        self.assertFalse(any('LocalTelegramBridge ' in command or command.endswith('LocalTelegramBridge')
                             for command in commands))

    def test_fake_uninstall_ignores_end_failure_when_nothing_is_running(self):
        fake = FakeRunner(end_code=1)
        installer.main(['--uninstall', '--instance', 'qwen'], runner=fake)
        self.assertEqual(['/Query', '/End', '/Delete'], _verbs(fake.calls))

    def test_fake_reinstall_stops_the_old_task_then_creates_and_runs(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = self._config(home)
            fake = FakeRunner(query_code=0, end_code=1)
            with patch.object(installer.Path, 'home', return_value=home), \
                    patch.dict(os.environ, {'LOCALAPPDATA': str(home / 'AppData' / 'Local')}):
                installer.main(
                    ['--config', str(config), '--instance', 'qwen'],
                    runner=fake)
            self.assertEqual(
                ['whoami', '/Query', '/End', '/Create', '/Run'], _verbs(fake.calls))
            self.assertIn('/F', [flag for args in fake.calls if '/Create' in args for flag in args])

    def test_fake_uninstall_is_quiet_when_the_task_is_gone(self):
        fake = FakeRunner(query_code=1)
        installer.main(['--uninstall'], runner=fake)
        self.assertEqual(['/Query'], _verbs(fake.calls))

    def test_invalid_instance_cannot_escape_the_task_name(self):
        with patch.object(installer.sys, 'argv',
                          ['install_windows.py', '--config', 'missing', '--instance', '../other']):
            with self.assertRaises(SystemExit) as error:
                installer.main()
        self.assertEqual(2, error.exception.code)

    def test_launcher_retries_system_exit_until_the_third_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'started.txt'
            counter = root / 'count.txt'
            bridge = root / 'fake_bridge.py'
            _write_lf(bridge, '\n'.join([
                'import sys',
                'import time',
                'from pathlib import Path',
                'counter = Path(' + json.dumps(str(counter)) + ')',
                'marker = Path(' + json.dumps(str(marker)) + ')',
                'count = int(counter.read_text(encoding="utf-8")) + 1 if counter.is_file() else 1',
                'counter.write_text(str(count), encoding="utf-8")',
                'if count < 3:',
                '    sys.exit(1)',
                'marker.write_text("up", encoding="utf-8")',
                'time.sleep(60)',
                '',
            ]))
            log_dir = root / 'logs'
            config = root / 'config.json'
            config.write_text('{}', encoding='utf-8')
            launcher = root / 'start_bridge.pyw'
            _write_lf(launcher, installer._launcher_source(
                bridge, config, log_dir, retry_seconds=0.2))
            proc = subprocess.Popen(
                [sys.executable, str(launcher)], cwd=str(root),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(_wait_file(marker, 10), _process_detail(proc, log_dir))
                self.assertIsNone(proc.poll(), 'launcher exited after the third start')
                self.assertEqual('3', counter.read_text(encoding='utf-8').strip())
            finally:
                _stop_process(proc)

    def test_launcher_writes_only_the_exception_type_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'started.txt'
            counter = root / 'count.txt'
            secret = 'secret-detail-not-for-the-log'
            bridge = root / 'fake_bridge.py'
            _write_lf(bridge, '\n'.join([
                'import time',
                'from pathlib import Path',
                'counter = Path(' + json.dumps(str(counter)) + ')',
                'marker = Path(' + json.dumps(str(marker)) + ')',
                'count = int(counter.read_text(encoding="utf-8")) + 1 if counter.is_file() else 1',
                'counter.write_text(str(count), encoding="utf-8")',
                'if count < 2:',
                '    raise RuntimeError(' + json.dumps(secret) + ')',
                'marker.write_text("up", encoding="utf-8")',
                'time.sleep(60)',
                '',
            ]))
            log_dir = root / 'logs'
            config = root / 'config.json'
            config.write_text('{}', encoding='utf-8')
            launcher = root / 'start_bridge.pyw'
            _write_lf(launcher, installer._launcher_source(
                bridge, config, log_dir, retry_seconds=0.2))
            proc = subprocess.Popen(
                [sys.executable, str(launcher)], cwd=str(root),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                self.assertTrue(_wait_file(marker, 10), _process_detail(proc, log_dir))
                err = (log_dir / 'bridge.err').read_text(encoding='utf-8')
                self.assertIn('RuntimeError', err)
                self.assertNotIn(secret, err)
            finally:
                _stop_process(proc)

    @unittest.skipUnless(os.name == 'nt', 'Windows Task Scheduler')
    def test_real_logon_task_is_created_and_deleted(self):
        name = 'LocalTelegramBridge-test-' + uuid.uuid4().hex[:8]
        executable = installer.pythonw_executable()
        workdir = str(Path.home())
        installer.create_logon_task(name, str(executable), '--version', workdir)
        try:
            query = subprocess.run(
                [installer.schtasks_exe(), '/Query', '/TN', name, '/XML'],
                capture_output=True, text=True, errors='replace', timeout=30)
            self.assertEqual(0, query.returncode)
            xml = query.stdout
            self.assertIn('pythonw.exe', xml.lower())
            self.assertIn('LogonTrigger', xml)
            self.assertIn('PT0S', xml)
            self.assertNotIn('HighestAvailable', xml)
            self.assertNotIn('NT AUTHORITY\\SYSTEM', xml.upper())
        finally:
            installer.delete_logon_task(name)
        gone = subprocess.run(
            [installer.schtasks_exe(), '/Query', '/TN', name],
            capture_output=True, text=True, errors='replace', timeout=30)
        self.assertNotEqual(0, gone.returncode)

    @unittest.skipUnless(os.name == 'nt', 'Windows Task Scheduler')
    def test_uninstall_stops_the_running_pythonw_process(self):
        name = 'LocalTelegramBridge-test-' + uuid.uuid4().hex[:8]
        token = 'ltbsleep' + uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / (token + '.pyw')
            with open(script, 'w', encoding='utf-8', newline='\n') as handle:
                handle.write('import time\ntime.sleep(180)\n')
            try:
                installer.create_logon_task(
                    name, str(installer.pythonw_executable()),
                    '"' + str(script) + '"', directory)
                pid = _wait_pythonw(token, 20)
                self.assertTrue(pid, 'sleeping pythonw did not start')
                self.assertTrue(installer.delete_logon_task(name))
                self.assertTrue(_wait_pid_gone(pid, 15), 'pythonw still alive after uninstall')
                gone = subprocess.run(
                    [installer.schtasks_exe(), '/Query', '/TN', name],
                    capture_output=True, text=True, errors='replace', timeout=30)
                self.assertNotEqual(0, gone.returncode)
            finally:
                try:
                    installer.delete_logon_task(name)
                except (SystemExit, OSError):
                    pass
                for leftover in _pythonw_pids(token):
                    subprocess.run(
                        ['taskkill', '/PID', str(leftover), '/T', '/F'],
                        capture_output=True, text=True, errors='replace', timeout=20)

    @unittest.skipUnless(os.name == 'nt', 'Windows Task Scheduler')
    def test_reinstall_replaces_the_running_bridge_and_uninstall_stops_it(self):
        name = 'LocalTelegramBridge-test-' + uuid.uuid4().hex[:8]
        token = 'ltbretry' + uuid.uuid4().hex[:12]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'file_lock.py').write_bytes((ROOT / 'file_lock.py').read_bytes())
            lock_path = root / 'bridge.lock'
            ready = root / 'ready.txt'
            bridge = root / 'fake_bridge.py'
            _write_lf(bridge, '\n'.join([
                'import os',
                'import sys',
                'import time',
                'from pathlib import Path',
                'from file_lock import exclusive_lock',
                'lock_path = Path(' + json.dumps(str(lock_path)) + ')',
                'ready = Path(' + json.dumps(str(ready)) + ')',
                'try:',
                '    holder = exclusive_lock(lock_path, blocking=False)',
                '    holder.__enter__()',
                'except BlockingIOError:',
                '    sys.exit(1)',
                'ready.write_text(str(os.getpid()), encoding="utf-8")',
                'try:',
                '    time.sleep(180)',
                'finally:',
                '    holder.__exit__(None, None, None)',
                '',
            ]))
            log_dir = root / 'logs'
            config = root / 'config.json'
            config.write_text('{}', encoding='utf-8')
            launcher = root / (token + '.pyw')
            _write_lf(launcher, installer._launcher_source(
                bridge, config, log_dir, retry_seconds=1))
            try:
                installer.create_logon_task(
                    name, str(installer.pythonw_executable()),
                    '"' + str(launcher) + '"', str(root))
                first = _wait_pythonw(token, 20)
                self.assertTrue(first, 'launcher pythonw did not start')
                self.assertEqual([first], _pythonw_pids(token))
                self.assertTrue(_wait_ready(ready, first, 15), 'bridge did not take the lock')
                deadline = time.monotonic() + 20
                installer.create_logon_task(
                    name, str(installer.pythonw_executable()),
                    '"' + str(launcher) + '"', str(root))
                replaced = _wait_replaced(token, ready, first, deadline)
                found = _pythonw_pids(token)
                self.assertEqual(1, len(found), 'expected one pythonw, saw %s' % found)
                self.assertNotEqual(first, found[0])
                self.assertEqual(found[0], replaced)
                self.assertTrue(installer.delete_logon_task(name))
                self.assertTrue(_wait_pythonw_count(token, 0, 15), 'pythonw remained after uninstall')
                gone = subprocess.run(
                    [installer.schtasks_exe(), '/Query', '/TN', name],
                    capture_output=True, text=True, errors='replace', timeout=30)
                self.assertNotEqual(0, gone.returncode)
            finally:
                try:
                    installer.delete_logon_task(name)
                except (SystemExit, OSError):
                    pass
                for leftover in _pythonw_pids(token):
                    subprocess.run(
                        ['taskkill', '/PID', str(leftover), '/T', '/F'],
                        capture_output=True, text=True, errors='replace', timeout=20)


def _write_lf(path, text):
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)


def _wait_file(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return True
        time.sleep(0.05)
    return False


def _stop_process(proc):
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            pass
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()


def _process_detail(proc, log_dir):
    err_path = log_dir / 'bridge.err'
    err = err_path.read_text(encoding='utf-8', errors='replace') if err_path.is_file() else ''
    out = ''
    if proc.poll() is not None and proc.stderr is not None:
        out = proc.stderr.read().decode(errors='replace')
    return 'exit=%s stderr=%s bridge.err=%s' % (proc.poll(), out, err)


def _wait_ready(path, pid, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text(encoding='utf-8').strip() == str(pid):
            return True
        time.sleep(0.2)
    return False


def _wait_replaced(token, ready, old_pid, deadline):
    while time.monotonic() < deadline:
        found = _pythonw_pids(token)
        if len(found) == 1 and found[0] != old_pid and ready.is_file():
            if ready.read_text(encoding='utf-8').strip() == str(found[0]):
                return found[0]
        time.sleep(0.4)
    return None


def _wait_pythonw_count(token, expected, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(_pythonw_pids(token)) == expected:
            return True
        time.sleep(0.3)
    return False


def _pythonw_pids(token):
    script = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -like '*" + token + "*' } | "
        "ForEach-Object { $_.ProcessId }"
    )
    result = subprocess.run(
        ['powershell', '-NoProfile', '-Command', script],
        capture_output=True, text=True, errors='replace', timeout=20)
    return [int(line) for line in result.stdout.splitlines() if line.strip().isdigit()]


def _wait_pythonw(token, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = _pythonw_pids(token)
        if found:
            return found[0]
        time.sleep(0.4)
    return None


def _wait_pid_gone(pid, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(
            ['tasklist', '/FI', 'PID eq ' + str(pid), '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, errors='replace', timeout=15)
        if str(pid) not in result.stdout:
            return True
        time.sleep(0.3)
    return False


if __name__ == '__main__':
    unittest.main()
