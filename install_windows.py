#!/usr/bin/env python3
"""Install a per-user Windows logon task. No administrator rights are required."""
import argparse
import json
import locale
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from file_lock import RUNTIME_FILES, korean_ui
from local_bridge import read_config


def schtasks_exe():
    root = os.environ.get('SystemRoot', r'C:\Windows')
    return str(Path(root) / 'System32' / 'schtasks.exe')


def subprocess_runner(args, check=True):
    encoding = locale.getpreferredencoding(False)
    result = subprocess.run(args, check=False, capture_output=True, text=True,
                            encoding=encoding, errors='replace', timeout=30)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or 'command failed').strip()
        raise SystemExit(detail)
    return result


def task_name_for(instance):
    return 'LocalTelegramBridge' + (('-' + instance) if instance else '')


def pythonw_executable():
    candidate = Path(sys.executable).with_name('pythonw.exe')
    if candidate.exists() or os.name != 'nt':
        return candidate
    if korean_ui():
        raise SystemExit('pythonw.exe 가 같은 폴더에 없어요. 콘솔 창 없이 실행할 수 없어요.')
    raise SystemExit('pythonw.exe was not found next to this interpreter, '
                     'so the bridge cannot start without a console window.')


def _xml_escape(value):
    return (str(value).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def task_xml(user, executable, arguments, workdir):
    return '\n'.join([
        '<?xml version="1.0" encoding="UTF-16"?>',
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">',
        '  <RegistrationInfo>',
        '    <Description>Local Telegram Bridge</Description>',
        '  </RegistrationInfo>',
        '  <Triggers>',
        '    <LogonTrigger>',
        '      <Enabled>true</Enabled>',
        '      <UserId>' + _xml_escape(user) + '</UserId>',
        '    </LogonTrigger>',
        '  </Triggers>',
        '  <Principals>',
        '    <Principal>',
        '      <UserId>' + _xml_escape(user) + '</UserId>',
        '      <LogonType>InteractiveToken</LogonType>',
        '      <RunLevel>LeastPrivilege</RunLevel>',
        '    </Principal>',
        '  </Principals>',
        '  <Settings>',
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>',
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>',
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>',
        '    <AllowHardTerminate>true</AllowHardTerminate>',
        '    <StartWhenAvailable>true</StartWhenAvailable>',
        '    <AllowStartOnDemand>true</AllowStartOnDemand>',
        '    <Enabled>true</Enabled>',
        '    <Hidden>false</Hidden>',
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>',
        '    <RestartOnFailure>',
        '      <Interval>PT1M</Interval>',
        '      <Count>999</Count>',
        '    </RestartOnFailure>',
        '  </Settings>',
        '  <Actions>',
        '    <Exec>',
        '      <Command>' + _xml_escape(executable) + '</Command>',
        '      <Arguments>' + _xml_escape(arguments) + '</Arguments>',
        '      <WorkingDirectory>' + _xml_escape(workdir) + '</WorkingDirectory>',
        '    </Exec>',
        '  </Actions>',
        '</Task>',
        '',
    ])


def current_user(runner):
    result = runner(['whoami'], check=True)
    user = (result.stdout or '').strip()
    if not user:
        if korean_ui():
            raise SystemExit('현재 윈도 사용자를 확인하지 못했어요.')
        raise SystemExit('Could not identify the current Windows user.')
    return user


def _end_task(task_name, runner):
    """Stop a running task. /End fails when nothing is running; ignore that."""
    runner([schtasks_exe(), '/End', '/TN', task_name], check=False)


def create_logon_task(task_name, executable, arguments, workdir, runner=None, user=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', task_name):
        raise SystemExit('Invalid task name')
    runner = runner or subprocess_runner
    user = user or current_user(runner)
    query = runner([schtasks_exe(), '/Query', '/TN', task_name], check=False)
    if query.returncode == 0:
        _end_task(task_name, runner)
    xml = task_xml(user, executable, arguments, workdir)
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-16', suffix='.xml', delete=False)
    try:
        handle.write(xml)
        handle.close()
        runner([schtasks_exe(), '/Create', '/TN', task_name, '/XML', handle.name, '/F'],
               check=True)
    finally:
        try:
            handle.close()
        except OSError:
            pass
        try:
            os.unlink(handle.name)
        except OSError:
            pass
    runner([schtasks_exe(), '/Run', '/TN', task_name], check=True)


def delete_logon_task(task_name, runner=None):
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', task_name):
        raise SystemExit('Invalid task name')
    runner = runner or subprocess_runner
    query = runner([schtasks_exe(), '/Query', '/TN', task_name], check=False)
    if query.returncode != 0:
        return False
    _end_task(task_name, runner)
    runner([schtasks_exe(), '/Delete', '/TN', task_name, '/F'], check=True)
    return True


def _retry_literal(retry_seconds):
    delay = float(retry_seconds)
    if delay < 0 or delay != delay or delay == float('inf'):
        delay = 10.0
    text = ('%.6f' % delay).rstrip('0').rstrip('.')
    return text or '0'


def _launcher_source(bridge, config, log_dir, retry_seconds=10):
    """Build a pythonw launcher that starts the bridge again after a failure.

    SystemExit and a normal return are not logged. Any other exception writes
    only its type name to bridge.err. Each exit waits, then runs the bridge
    again, matching the macOS KeepAlive throttle. The wait is short in tests.
    """
    home_bin = str(Path.home() / '.lmstudio' / 'bin')
    delay = _retry_literal(retry_seconds)
    return '\n'.join([
        'import os',
        'import runpy',
        'import sys',
        'import time',
        'from pathlib import Path',
        'bridge = Path(' + json.dumps(str(bridge)) + ')',
        'sys.path.insert(0, str(bridge.parent))',
        'log_dir = Path(' + json.dumps(str(log_dir)) + ')',
        'log_dir.mkdir(parents=True, exist_ok=True)',
        'sys.stdout = open(log_dir / "bridge.log", "a", encoding="utf-8", buffering=1)',
        'err = open(log_dir / "bridge.err", "a", encoding="utf-8", buffering=1)',
        'sys.stderr = err',
        'extra = ' + json.dumps(home_bin),
        'os.environ["PATH"] = extra + os.pathsep + os.environ.get("PATH", "")',
        'os.environ["PYTHONUNBUFFERED"] = "1"',
        'os.environ["PYTHONIOENCODING"] = "utf-8"',
        'sys.argv = [str(bridge), "--config", ' + json.dumps(str(config)) + ']',
        'while True:',
        '    try:',
        '        runpy.run_path(str(bridge), run_name="__main__")',
        '    except SystemExit:',
        '        pass',
        '    except Exception as error:',
        '        try:',
        '            err.write(type(error).__name__ + "\\n")',
        '            err.flush()',
        '        except Exception:',
        '            pass',
        '    time.sleep(' + delay + ')',
        '',
    ])


def _windows_only():
    if korean_ui():
        return '이 설치기는 윈도용이에요. 맥은 install_macos.py 를 쓰고, 리눅스는 local_bridge.py 를 직접 실행하세요.'
    return ('This installer is for Windows. On macOS use install_macos.py. '
            'On Linux run local_bridge.py directly.')


def _say(korean, english):
    print(korean if korean_ui() else english)


def main(argv=None, runner=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', help='Private bridge JSON configuration')
    parser.add_argument('--instance', default='', help='Separate service and logs, e.g. qwen')
    parser.add_argument('--uninstall', action='store_true', help='Remove the logon task')
    args = parser.parse_args(argv)
    if args.instance and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,31}', args.instance):
        parser.error('instance must use 1–32 lowercase letters, digits, underscores or hyphens')
    owns_runner = runner is None
    runner = runner or subprocess_runner
    name = task_name_for(args.instance)
    if args.uninstall:
        if owns_runner and os.name != 'nt':
            raise SystemExit(_windows_only())
        removed = delete_logon_task(name, runner)
        if removed:
            _say('로그인 작업을 지우고, 켜져 있던 브릿지도 껐어요.',
                 'Removed the logon task and stopped the bridge if it was running.')
        else:
            _say('로그인 작업이 이미 없어요.', 'The logon task is already gone.')
        print(name)
        return
    if not args.config:
        parser.error('--config is required')
    if owns_runner and os.name != 'nt':
        raise SystemExit(_windows_only())
    config = Path(args.config).expanduser().resolve()
    read_config(config)
    home = Path.home()
    dest = home / '.local' / 'share' / 'local-telegram-bridge'
    suffix = '-' + args.instance if args.instance else ''
    local_app = Path(os.environ.get('LOCALAPPDATA', str(home / 'AppData' / 'Local')))
    log_dir = local_app / ('local-telegram-bridge' + suffix) / 'logs'
    dest.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    source_dir = Path(__file__).resolve().parent
    for filename in RUNTIME_FILES:
        source = source_dir / filename
        target = dest / filename
        if source != target:
            shutil.copy2(source, target)
    launcher = dest / ('start_bridge.pyw' if not args.instance else 'start_bridge' + suffix + '.pyw')
    bridge = dest / 'local_bridge.py'
    with open(launcher, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(_launcher_source(bridge, config, log_dir))
    executable = pythonw_executable()
    create_logon_task(name, str(executable), '"' + str(launcher) + '"', str(home),
                      runner=runner)
    _say('지금 브릿지를 켰고, 다음 로그인 때도 켜져요.',
         'The bridge is running now and starts again at the next logon.')
    print(name)
    print(str(log_dir))
    print(str(dest / 'terminal_chat.py') + ' --config ' + str(config))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print()
        sys.exit(0)
