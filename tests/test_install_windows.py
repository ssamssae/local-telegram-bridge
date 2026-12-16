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
