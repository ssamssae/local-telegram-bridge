#!/usr/bin/env python3
"""Exclusive file locks and private-file permissions for macOS, Linux, and Windows.

POSIX locks use fcntl.flock on the whole file. Windows locks use msvcrt.locking
over the same practical range. The lock ends when the context exits and when
the owning process dies. macOS and Linux files stay mode 0600 (directories
0700). Windows keeps the user profile's default permissions.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import time


RUNTIME_FILES = (
    'local_bridge.py',
    'session_store.py',
    'terminal_chat.py',
    'migrate_history.py',
    'file_lock.py',
    'attachments.py',
)

# Whole-file stand-in: msvcrt locks a byte range, and a one-byte lock would
# miss a lock elsewhere in the file. This range covers every practical offset.
_LOCK_LENGTH = 0x7fffffff


def restrict_owner(path, mode):
    """Apply a private mode on POSIX. Windows keeps the directory's default ACL."""
    if os.name == 'posix':
        os.chmod(path, mode)


def private_fd(fd):
    if hasattr(os, 'fchmod'):
        os.fchmod(fd, 0o600)


def token_outside_home(path):
    candidate = Path(path).expanduser()
    try:
        resolved = candidate.resolve()
        home = Path.home().resolve()
    except OSError:
        return True
    try:
        resolved.relative_to(home)
    except ValueError:
        return True
    return False


def korean_ui():
    if os.name == 'nt':
        try:
            import ctypes
            language = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if language & 0x3FF == 0x12:
                return True
        except (AttributeError, OSError):
            pass
    parts = [os.environ.get(key, '') for key in ('LC_ALL', 'LC_MESSAGES', 'LANG')]
    try:
        import locale
        parts.append(locale.getlocale()[0] or '')
    except (TypeError, ValueError):
        pass
    for part in ' '.join(parts).lower().replace('-', '_').split():
        token = part.split('.')[0]
        if token == 'ko' or token.startswith('ko_') or token == 'korean':
            return True
    return False


def warn_token_location(path, stream=None, enabled=None):
    """Warn when a Windows token file cannot rely on the user-profile ACL."""
    if enabled is None:
        enabled = os.name == 'nt'
    if not enabled or not token_outside_home(path):
        return False
    if korean_ui():
        message = '토큰 파일이 사용자 폴더 밖에 있어요. 이 파일은 그 폴더의 기본 권한만 가져요.'
    else:
        message = ('The token file is outside your user folder. '
                   'It keeps only that folder\'s default permissions.')
    print(message, file=stream or sys.stderr)
    return True


def atomic_replace(src, dst):
    """Replace dst with src. On Windows, retry when dst is already open."""
    src = os.fspath(src)
    dst = os.fspath(dst)
    try:
        os.replace(src, dst)
    except PermissionError:
        if os.name != 'nt' or not _replace_open_file(dst, src):
            raise


def _replace_open_file(dst, src):
    """Atomic replace when Windows refuses os.replace on an open destination.

    MoveFileEx (os.replace) returns access denied if any handle has the
    destination open. ReplaceFile succeeds when that handle allows delete
    sharing, and it removes src on success.
    """
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    replace = kernel32.ReplaceFileW
    replace.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                        wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    replace.restype = wintypes.BOOL
    return bool(replace(dst, src, None, 0, None, None))


def _lock_denied(error):
    winerror = getattr(error, 'winerror', None)
    if winerror in (32, 33):
        return True
    return error.errno in (13, 16, 36)


def _lock(fd, blocking):
    if os.name == 'nt':
        import msvcrt
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, _LOCK_LENGTH)
                return
            except OSError as error:
                if not _lock_denied(error):
                    raise
                if not blocking:
                    raise BlockingIOError(error.errno or 0, 'file is locked') from None
                time.sleep(0.05)
        return
    import fcntl
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    fcntl.flock(fd, flags)


def _unlock(fd):
    if os.name == 'nt':
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, _LOCK_LENGTH)
        except OSError:
            return
        return
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        return


@contextmanager
def exclusive_lock(path, blocking=True):
    """Hold an exclusive lock until the context exits or this process dies."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, 'O_BINARY', 0)
    flags |= getattr(os, 'O_NOINHERIT', 0)
    fd = os.open(str(target), flags, 0o600)
    locked = False
    try:
        private_fd(fd)
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass
        _lock(fd, blocking)
        locked = True
        yield
    finally:
        if locked:
            _unlock(fd)
        os.close(fd)
