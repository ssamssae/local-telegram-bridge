"""Windows logon-task installer. Real registration is created and removed."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('install_windows', ROOT / 'install_windows.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class FakeRunner:
    def __init__(self, query_code=0):
        self.calls = []
        self.query_code = query_code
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
        if '/Query' in recorded:
            result.returncode = self.query_code
        if '/XML' in recorded:
            xml_path = recorded[recorded.index('/XML') + 1]
            self.xml = Path(xml_path).read_text(encoding='utf-16')
        if check and result.returncode != 0:
            raise SystemExit('command failed')
        return result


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
            fake = FakeRunner()
            with patch.object(installer.Path, 'home', return_value=home), \
                    patch.dict(os.environ, {'LOCALAPPDATA': str(home / 'AppData' / 'Local')}):
                installer.main(
                    ['--config', str(config), '--instance', 'qwen'],
                    runner=fake)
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
            self.assertIn(json.dumps(str(config)), text)
            self.assertFalse(Path(fake.calls[-1][fake.calls[-1].index('/XML') + 1]).exists())

    def test_fake_uninstall_deletes_only_the_named_task(self):
        fake = FakeRunner()
        installer.main(['--uninstall', '--instance', 'qwen'], runner=fake)
        commands = [' '.join(args) for args in fake.calls]
        self.assertTrue(any('/Query' in command and 'LocalTelegramBridge-qwen' in command
                           for command in commands))
        self.assertTrue(any('/Delete' in command and 'LocalTelegramBridge-qwen' in command
                           for command in commands))
        self.assertFalse(any('LocalTelegramBridge ' in command or command.endswith('LocalTelegramBridge')
                             for command in commands))

    def test_fake_uninstall_is_quiet_when_the_task_is_gone(self):
        fake = FakeRunner(query_code=1)
        installer.main(['--uninstall'], runner=fake)
        self.assertFalse(any('/Delete' in args for args in fake.calls))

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


if __name__ == '__main__':
    unittest.main()
