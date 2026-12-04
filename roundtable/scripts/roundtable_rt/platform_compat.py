"""Cross-platform primitives so the runtime works natively on Windows as well as POSIX.

POSIX keeps its original descriptor-relative, ``flock``-based, process-group behaviour.
Windows lacks ``fcntl``, ``dir_fd``, ``O_NOFOLLOW``, process groups via ``setsid`` and
``os.kill(pid, 0)`` (which there sends CTRL_C instead of probing), so each helper below
provides the closest safe Windows equivalent.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

IS_WINDOWS = os.name == "nt"

O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
O_BINARY = getattr(os, "O_BINARY", 0)

# Windows cannot open directories with os.open() nor resolve paths relative to a dir fd.
SUPPORTS_DIR_FD = (not IS_WINDOWS) and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd

if IS_WINDOWS:  # pragma: no cover - exercised on Windows only
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.restype = ctypes.c_long

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR))
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
    )
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.SetNamedSecurityInfoW.argtypes = (
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
    )
    _advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = (
        wintypes.LPVOID, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    )
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = (wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.c_int)
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = (wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID))
    _advapi32.GetAce.restype = wintypes.BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.ULONG),
    )
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.GetSecurityDescriptorDacl.argtypes = (
        wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.BOOL),
    )
    _advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    _advapi32.GetSecurityDescriptorOwner.argtypes = (
        wintypes.LPVOID, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.BOOL),
    )
    _advapi32.GetSecurityDescriptorOwner.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = (wintypes.HLOCAL,)
    _kernel32.LocalFree.restype = wintypes.HLOCAL

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]
else:
    import fcntl


# ---------------------------------------------------------------------------
# File locking
# ---------------------------------------------------------------------------


LOCK_TIMEOUT_SEC = 30.0
_LOCK_CONTENTION_ERRNOS = frozenset(
    code for code in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", None), getattr(errno, "EDEADLOCK", None))
    if code is not None
)


class LockTimeoutError(TimeoutError):
    """Raised when a lock stays contended past its deadline (``LOCK_TIMEOUT_SEC`` by default)."""


def _try_lock_once(fd: int, shared: bool) -> None:
    """One non-blocking attempt; raises OSError with a contention errno when the lock is held."""
    if IS_WINDOWS:
        # msvcrt has no shared mode, so a shared request is taken exclusively (mechanism difference).
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)


def lock_fd(fd: int, *, shared: bool = False, blocking: bool = True, timeout: float | None = None) -> None:
    """Acquire an advisory lock on an open file descriptor, with the same policy on every platform.

    Non-blocking: raises ``BlockingIOError`` (EAGAIN) when the lock is held. Blocking: retries only
    contention and raises ``LockTimeoutError`` (LOCK_TIMEOUT) after ``timeout`` seconds (default
    ``LOCK_TIMEOUT_SEC``) instead of waiting forever; callers with shorter budgets pass their own.
    Any non-contention failure surfaces at once.
    """
    limit = LOCK_TIMEOUT_SEC if timeout is None else timeout
    deadline = time.monotonic() + limit
    while True:
        try:
            _try_lock_once(fd, shared)
            return
        except OSError as exc:
            if exc.errno not in _LOCK_CONTENTION_ERRNOS:
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "lock is held by another process") from exc
            if time.monotonic() >= deadline:
                raise LockTimeoutError(
                    errno.ETIMEDOUT,
                    f"LOCK_TIMEOUT: lock still held by another Roundtable process after {limit:g}s",
                ) from exc
            time.sleep(0.05)


def unlock_fd(fd: int) -> None:
    if IS_WINDOWS:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    fcntl.flock(fd, fcntl.LOCK_UN)


def windows_lock_dir() -> Path:
    """Fixed per-user lock directory.

    TEMP/TMP can differ between processes (sanitized test env, sub-CLI env, user overrides), which
    would silently split mutual exclusion, so locks are anchored under LOCALAPPDATA instead.
    """
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / "AppData" / "Local"
    lock_dir = root / "roundtable" / "locks"
    created = not lock_dir.exists()
    lock_dir.mkdir(parents=True, exist_ok=True)
    if created:
        harden_private_dir(lock_dir)
    info = os.lstat(lock_dir)
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError(errno.ELOOP, "Roundtable lock directory must be a real directory", str(lock_dir))
    return lock_dir


def private_temp_dir() -> str | None:
    """Directory for transient files that carry meeting content or trusted inputs.

    POSIX: ``None`` (the platform temp dir with 0600 files, unchanged). Windows: ``%TEMP%`` is often
    readable or writable by other accounts and ``chmod 0600`` is a no-op there, so use
    ``%LOCALAPPDATA%\\roundtable\\tmp`` with a protected owner-only DACL; files created inside inherit
    it atomically at creation (no window in which another account can open them).
    """
    if not IS_WINDOWS:
        return None
    directory = windows_lock_dir().parent / "tmp"
    directory.mkdir(exist_ok=True)
    info = os.lstat(directory)
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise OSError(errno.ELOOP, "Roundtable temp directory must be a real directory", str(directory))
    if private_dir_problem(directory) is not None:
        harden_private_dir(directory)  # Roundtable's own dedicated directory: safe to repair.
        problem = private_dir_problem(directory)
        if problem is not None:
            raise OSError(errno.EPERM, f"Roundtable temp directory is not private ({problem})", str(directory))
    return str(directory)


def _windows_dir_lock_file(directory: Path) -> Path:
    key = os.path.normcase(os.path.realpath(str(directory)))
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return windows_lock_dir() / f"dir-{digest}.lock"


@contextlib.contextmanager
def directory_lock(directory: Path, *, shared: bool = False) -> Iterator[None]:
    """Serialize work on ``directory``.

    POSIX flocks the directory itself (original behaviour). Windows cannot open a directory
    descriptor, so it locks a per-directory file under the user's temp directory instead.
    """
    if IS_WINDOWS:
        fd = os.open(str(_windows_dir_lock_file(directory)), os.O_CREAT | os.O_RDWR | O_BINARY, 0o600)
    else:
        fd = os.open(str(directory), os.O_RDONLY | O_DIRECTORY)
    try:
        lock_fd(fd, shared=shared)
        try:
            yield
        finally:
            unlock_fd(fd)
    finally:
        os.close(fd)


def fchmod_if_supported(fd: int, mode: int) -> None:
    fchmod = getattr(os, "fchmod", None)
    if fchmod is None:
        return
    try:
        fchmod(fd, mode)
    except (OSError, NotImplementedError):
        if not IS_WINDOWS:
            raise


def replace_file(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """``os.replace`` that tolerates brief sharing violations from concurrent readers on Windows."""
    if not IS_WINDOWS:
        os.replace(src, dst)
        return
    deadline = time.monotonic() + 2.0
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


# ---------------------------------------------------------------------------
# Link / reparse-point detection
# ---------------------------------------------------------------------------

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def is_link_like(st: os.stat_result) -> bool:
    """True for symlinks and (on Windows) any reparse point such as junctions."""
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def lstat_is_link_like(path: str | os.PathLike[str]) -> bool:
    try:
        return is_link_like(os.lstat(path))
    except OSError:
        return False


def open_regular_nofollow(path: str | os.PathLike[str], flags: int = os.O_RDONLY) -> int:
    """Open a file without following a final symlink/reparse point (best effort on Windows)."""
    if not IS_WINDOWS:
        return os.open(path, flags | O_NOFOLLOW | O_NONBLOCK)
    before = os.lstat(path)
    if is_link_like(before):
        raise OSError(errno.ELOOP, "Refusing to follow link", str(path))
    fd = os.open(path, flags | O_BINARY)
    try:
        opened = os.fstat(fd)
        after = os.lstat(path)
        same = (
            not is_link_like(after)
            and stat.S_ISREG(opened.st_mode) == stat.S_ISREG(before.st_mode)
            and (not before.st_ino or not opened.st_ino or before.st_ino == opened.st_ino == after.st_ino)
        )
    except OSError:
        os.close(fd)
        raise
    if not same:
        os.close(fd)
        raise OSError(errno.ELOOP, "File was replaced while opening", str(path))
    return fd


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5


def _parse_proc_stat_state(stat_text: str) -> str | None:
    """Extract the single-character process state from Linux ``/proc/<pid>/stat``."""
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    tail = stat_text[rparen + 1 :].lstrip()
    return tail[:1] or None


def _is_linux_zombie(pid: int) -> bool:
    """True when Linux ``/proc/<pid>/stat`` reports a zombie or dead process not yet reaped."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as handle:
            state = _parse_proc_stat_state(handle.read(4096))
    except OSError:
        return False
    return state in ("Z", "X", "x")


def is_process_group_alive(pgid: int | None) -> bool:
    """POSIX: probe (signal 0, never terminate) whether any member of a contained group still runs,
    even after its leader exited. Windows containment is the kill-on-close Job Object instead, so
    this returns False there and callers keep their PID check."""
    if IS_WINDOWS or not pgid or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # Someone exists in the group; Linux can still tell zombies apart below.
    except OSError:
        return False
    # killpg(…, 0) also succeeds when only unreaped zombies remain (e.g. no reaping init in a
    # container). On Linux, look for a member that is actually running; elsewhere, or when /proc
    # gives no answer, stay conservative and report the group as alive.
    members = _linux_group_member_states(pgid)
    if members is None or not members:
        return True
    return any(state not in ("Z", "X", "x") for state in members)


def _linux_group_member_states(pgid: int) -> list[str] | None:
    """States of visible Linux processes in ``pgid`` (None when /proc cannot be scanned)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    states: list[str] = []
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "r", encoding="ascii", errors="replace") as handle:
                text = handle.read(4096)
        except OSError:
            continue  # Exited while scanning, or hidden.
        rparen = text.rfind(")")
        if rparen < 0:
            continue
        fields = text[rparen + 1 :].split()
        # Fields after "(comm)": state, ppid, pgrp, ...
        if len(fields) >= 3 and fields[2].lstrip("-").isdigit() and int(fields[2]) == pgid:
            states.append(fields[0])
    return states


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    if IS_WINDOWS:
        # Never use os.kill(pid, 0) on Windows: signal 0 is CTRL_C_EVENT there.
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _is_linux_zombie(pid)
    except OSError:
        return False
    return not _is_linux_zombie(pid)


_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_ATTR = "_roundtable_job_handle"


class ContainmentError(OSError):
    """The child could not be placed in a kill-on-close Job Object; it was terminated unstarted."""


def _create_kill_on_close_job() -> int:
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ContainmentError(ctypes.get_last_error(), "CreateJobObjectW failed")
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(
        job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info),
    ):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(job)
        raise ContainmentError(err, "SetInformationJobObject failed")
    return job


def spawn_contained(args: Any, **popen_kwargs: Any) -> subprocess.Popen[Any]:
    """Start a child in its own process group/session, contained so that killing it kills all descendants.

    POSIX: ``start_new_session`` (original behaviour); ``kill_process_tree`` signals the group.
    Windows: the child is created suspended, assigned to a kill-on-close Job Object, then resumed,
    so no grandchild can be spawned outside the job (``taskkill /T`` alone misses orphans whose
    parent already exited). Failure to contain terminates the suspended child and raises
    ``ContainmentError`` instead of running it uncontained.
    """
    if not IS_WINDOWS:
        popen_kwargs.setdefault("start_new_session", True)
        return subprocess.Popen(args, **popen_kwargs)

    flags = popen_kwargs.pop("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004  # CREATE_SUSPENDED
    job = _create_kill_on_close_job()
    try:
        proc = subprocess.Popen(args, creationflags=flags, **popen_kwargs)
    except BaseException:
        _kernel32.CloseHandle(job)
        raise
    handle = int(getattr(proc, "_handle", 0) or 0)
    error: str | None = None
    if not handle:
        error = "child process handle unavailable"
    elif not _kernel32.AssignProcessToJobObject(job, handle):
        error = f"AssignProcessToJobObject failed (winerror {ctypes.get_last_error()})"
    elif _ntdll.NtResumeProcess(handle) < 0:
        error = "NtResumeProcess failed"
    if error is not None:
        if handle:
            _kernel32.TerminateProcess(handle, 1)
        _kernel32.CloseHandle(job)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        raise ContainmentError(errno.EPERM, f"CONTAINMENT_FAILED: {error}")
    setattr(proc, _JOB_ATTR, job)
    return proc


def run_contained(args: list[str], *, timeout: float, **popen_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run`` equivalent that uses ``spawn_contained`` and kills the whole tree on timeout."""
    popen_kwargs.setdefault("stdin", subprocess.DEVNULL)
    popen_kwargs.setdefault("stdout", subprocess.PIPE)
    popen_kwargs.setdefault("stderr", subprocess.PIPE)
    proc = spawn_contained(args, **popen_kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        kill_process_tree(proc)
        raise
    finally:
        release_process_job(proc)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


_JOB_HANDLE_LOCK = threading.RLock()


def release_process_job(proc: subprocess.Popen[Any]) -> None:
    """Close the child's Job Object; kill-on-close then reaps any descendants still running."""
    if not IS_WINDOWS:
        return
    # A cancel watcher and the stream thread may tear down the same child concurrently: take and
    # clear the handle atomically so it is closed exactly once.
    with _JOB_HANDLE_LOCK:
        job = getattr(proc, _JOB_ATTR, None)
        if job:
            setattr(proc, _JOB_ATTR, None)
            _kernel32.CloseHandle(job)


def _taskkill_tree(pid: int) -> None:
    system_root = os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    taskkill = os.path.join(system_root, "System32", "taskkill.exe")
    try:
        subprocess.run(
            [taskkill, "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a child started with ``spawn_contained`` together with its descendants."""
    if IS_WINDOWS:
        with _JOB_HANDLE_LOCK:
            job = getattr(proc, _JOB_ATTR, None)
            if job:
                # Kills every process in the job, including descendants whose launcher already exited.
                _kernel32.TerminateJobObject(job, 1)
                release_process_job(proc)
        if not job and proc.poll() is None:
            _taskkill_tree(proc.pid)
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass
        return

    import signal

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass


# ---------------------------------------------------------------------------
# Executable lookup
# ---------------------------------------------------------------------------


def executable_suffixes() -> list[str]:
    if not IS_WINDOWS:
        return [""]
    raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    exts = [e.strip().lower() for e in raw.split(";") if e.strip()]
    # Only directly launchable kinds; never .js/.vbs/.ps1 etc. registered via file associations.
    return [e for e in exts if e in (".com", ".exe", ".bat", ".cmd")]


def is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if IS_WINDOWS:
            return path.suffix.lower() in (".com", ".exe", ".bat", ".cmd")
        return os.access(path, os.X_OK)
    except OSError:
        return False


def candidate_executables(base: Path) -> list[Path]:
    """Return the concrete files that ``base`` may refer to (PATHEXT-expanded on Windows)."""
    if not IS_WINDOWS:
        return [base]
    if base.suffix.lower() in (".com", ".exe", ".bat", ".cmd"):
        return [base]
    return [base.with_name(base.name + ext) for ext in executable_suffixes()]


def is_windows_alias_stub(path: str) -> bool:
    """Microsoft Store app-execution aliases (zero-byte reparse points) cannot be pinned reliably."""
    norm = os.path.normcase(path)
    return IS_WINDOWS and os.path.normcase(os.path.join("Microsoft", "WindowsApps")) in norm


_NPM_SHIM_TARGET = re.compile(r'"%dp0%\\([^"%]+)"\s+%\*')
_BATCH_UNSAFE = re.compile(r'[\s"%!^&|<>()]')


_NPM_SCRIPT_SUFFIXES = (".js", ".cjs", ".mjs")
_MAX_SHIM_BYTES = 16 * 1024


def _npm_shim_argv(shim: Path, repo_root: str | os.PathLike[str] | None = None) -> list[str] | None:
    """Unwrap an npm ``cmd-shim`` (``"%_prog%" "%dp0%\\...\\cli.js" %*``) to ``node.exe <script>``.

    Only the exact cmd-shim shape is recognised; any other batch file returns ``None`` and falls
    back to the strict metacharacter check. A recognised shim whose script leaves the shim's
    directory, is a link, or which (or whose node.exe) resolves inside the target repository
    raises ``ValueError`` instead of silently running the batch file through cmd.exe (INV-1).
    """
    from .security import is_path_within, resolve_safe_executable

    try:
        if shim.stat().st_size > _MAX_SHIM_BYTES:
            return None
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _NPM_SHIM_TARGET.findall(text)
    if len(matches) != 1 or "%_prog%" not in text:
        return None

    def unsafe(reason: str) -> ValueError:
        return ValueError(f"UNSAFE_NPM_SHIM: {shim} {reason}; point the cli.<name>_bin setting at a trusted executable")

    shim_dir = Path(os.path.realpath(str(shim.parent)))
    script = Path(os.path.realpath(str(shim_dir / matches[0])))
    if script.suffix.lower() not in _NPM_SCRIPT_SUFFIXES or not is_path_within(script, shim_dir):
        raise unsafe("targets a script outside its own directory")
    try:
        info = os.lstat(script)
    except OSError as exc:
        raise unsafe(f"targets a missing script ({exc.strerror or exc})") from exc
    if is_link_like(info) or not stat.S_ISREG(info.st_mode):
        raise unsafe("targets a link or non-regular file")
    repo = Path(os.path.realpath(str(repo_root))) if repo_root is not None else None
    if repo is not None and (is_path_within(script, repo) or is_path_within(shim_dir, repo)):
        raise unsafe("resolves inside the target repository")

    sibling = shim_dir / "node.exe"
    node: str | None = None
    if sibling.is_file() and not lstat_is_link_like(sibling):
        node = str(sibling)
    else:
        try:
            node = resolve_safe_executable("node", repo_root=repo_root)
        except (OSError, ValueError):
            node = None
    if not node or Path(node).suffix.lower() != ".exe":
        # A batch/other "node" would reintroduce cmd.exe re-parsing.
        raise unsafe("needs node.exe, which was not found as a native executable")
    if repo is not None and is_path_within(Path(os.path.realpath(node)), repo):
        raise unsafe("would run node.exe from inside the target repository")
    return [node, str(script)]


def prepare_argv(argv: list[str], *, repo_root: str | os.PathLike[str] | None = None) -> list[str]:
    """Make an argv safe to spawn without a shell.

    Windows runs ``.cmd``/``.bat`` files through ``cmd.exe``, which re-parses arguments and
    would mangle JSON or allow metacharacter injection. npm-style shims are unwrapped to
    ``node.exe <script>`` (validated against ``repo_root``); other batch files are only allowed
    with metacharacter-free arguments.
    """
    if not IS_WINDOWS or not argv:
        return argv
    head = Path(argv[0])
    if head.suffix.lower() not in (".cmd", ".bat"):
        return argv
    unwrapped = _npm_shim_argv(head, repo_root)
    if unwrapped is not None:
        return unwrapped + list(argv[1:])
    unsafe = [arg for arg in argv[1:] if _BATCH_UNSAFE.search(arg)]
    if unsafe:
        raise ValueError(
            f"UNSAFE_BATCH_LAUNCHER: {head} is a batch file and cannot receive arguments such as {unsafe[0][:40]!r} "
            "safely. Point the cli.<name>_bin setting at the real .exe (or the node script it wraps)."
        )
    return argv


# ---------------------------------------------------------------------------
# Self-ignoring directory marker
# ---------------------------------------------------------------------------

IGNORE_ALL_CONTENTS = (b"*", b"*\n", b"*\r\n")


def read_is_ignore_all(handle: Any) -> bool:
    """True when an open binary ``.gitignore`` contains exactly ``*`` (one optional line ending)."""
    return handle.read(8) in IGNORE_ALL_CONTENTS


# ---------------------------------------------------------------------------
# Session identifiers
# ---------------------------------------------------------------------------

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def validate_session_id(session_id: str) -> str:
    """Reject IDs that could escape or alias the sessions directory on any platform.

    Besides separators and ``..`` this blocks drive-qualified input (``C:x`` re-anchors a Windows
    path join), trailing dots (stripped by Win32), and reserved device names (``NUL``, ``COM1``…).
    """
    if not isinstance(session_id, str) or _SESSION_ID_RE.fullmatch(session_id) is None:
        raise ValueError(f"Invalid session_id: {session_id!r}")
    if session_id.endswith(".") or ".." in session_id:
        raise ValueError(f"Invalid session_id: {session_id!r}")
    if session_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Invalid session_id: {session_id!r}")
    return session_id


# ---------------------------------------------------------------------------
# Windows private-directory ACLs
# ---------------------------------------------------------------------------

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_DACL_PROTECTED = 0x1000
_ACL_SIZE_INFORMATION_CLASS = 2
_ACCESS_ALLOWED_ACE_TYPE = 0x0
_ACCESS_DENIED_ACE_TYPE = 0x1
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_SID_SYSTEM = "S-1-5-18"
_SID_ADMINISTRATORS = "S-1-5-32-544"
_SID_OWNER_RIGHTS = "S-1-3-4"
_SID_CREATOR_OWNER = "S-1-3-0"


def _sid_to_string(psid: Any) -> str:
    out = wintypes.LPWSTR()
    if not _advapi32.ConvertSidToStringSidW(psid, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
    try:
        return str(out.value)
    finally:
        _kernel32.LocalFree(ctypes.cast(out, wintypes.HLOCAL))


def current_user_sid() -> str:
    """String SID of the user owning this process token."""
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        size = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(token, _TOKEN_USER_CLASS, buf, size, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
        psid = ctypes.cast(buf, ctypes.POINTER(wintypes.LPVOID))[0]  # TOKEN_USER.User.Sid
        return _sid_to_string(psid)
    finally:
        _kernel32.CloseHandle(token)


def _trusted_sids() -> frozenset[str]:
    # OWNER RIGHTS / CREATOR OWNER always map to the object's owner, which is verified separately.
    return frozenset({current_user_sid(), _SID_SYSTEM, _SID_ADMINISTRATORS, _SID_OWNER_RIGHTS, _SID_CREATOR_OWNER})


def describe_path_security(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Owner SID, DACL-protected flag and the trustees of every allow ACE on ``path`` (Windows)."""
    owner = wintypes.LPVOID()
    dacl = wintypes.LPVOID()
    sd = wintypes.LPVOID()
    rc = _advapi32.GetNamedSecurityInfoW(
        str(path), _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(sd),
    )
    if rc != 0:
        raise OSError(rc, "GetNamedSecurityInfoW failed", str(path))
    try:
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not _advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorControl failed", str(path))
        allowed: list[str] = []
        unsupported: list[int] = []
        if dacl.value:
            # ACL_SIZE_INFORMATION: AceCount, AclBytesInUse, AclBytesFree (3 DWORDs).
            size_info = (wintypes.DWORD * 3)()
            if not _advapi32.GetAclInformation(dacl, size_info, ctypes.sizeof(size_info), _ACL_SIZE_INFORMATION_CLASS):
                raise OSError(ctypes.get_last_error(), "GetAclInformation failed", str(path))
            for index in range(size_info[0]):
                ace = wintypes.LPVOID()
                if not _advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                    raise OSError(ctypes.get_last_error(), "GetAce failed", str(path))
                ace_type = ctypes.cast(ace, ctypes.POINTER(ctypes.c_ubyte))[0]
                if ace_type == _ACCESS_DENIED_ACE_TYPE:
                    continue
                if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
                    unsupported.append(int(ace_type))
                    continue
                # ACCESS_ALLOWED_ACE: ACE_HEADER (4 bytes) + ACCESS_MASK (4 bytes) + SID.
                allowed.append(_sid_to_string(ctypes.c_void_p(ace.value + 8)))
        return {
            "owner": _sid_to_string(owner),
            "dacl_present": bool(dacl.value),
            "protected": bool(control.value & _SE_DACL_PROTECTED),
            "allowed": allowed,
            "unsupported_ace_types": unsupported,
        }
    finally:
        _kernel32.LocalFree(ctypes.cast(sd, wintypes.HLOCAL))


def private_dir_problem(path: str | os.PathLike[str], *, require_protected: bool = True) -> str | None:
    """Return why ``path`` is not private to the current user, or ``None`` when it is.

    Private means allow ACEs (explicit or inherited) only for the current user, SYSTEM and
    Administrators. A root (``require_protected=True``) must also be owned by the current user and
    carry a protected DACL, so later permission changes on its parent cannot propagate in.
    Children of a verified root legitimately inherit (``require_protected=False``) and may also be
    owned by BUILTIN\\Administrators, the default owner of objects created from an elevated shell.

    The policy is the same on every platform; only the mechanism differs. POSIX has no inheritance
    or Administrators owner, so there it means: not a symlink, owned by the effective user, and no
    group/other permission bits.
    """
    if not IS_WINDOWS:
        posix = os.lstat(path)
        if stat.S_ISLNK(posix.st_mode):
            return "is a symbolic link"
        if posix.st_uid != os.geteuid():
            return f"owned by uid {posix.st_uid}, not the current user"
        if posix.st_mode & 0o077:
            return f"mode {stat.S_IMODE(posix.st_mode):04o} grants group/other access"
        return None
    info = describe_path_security(path)
    trusted = _trusted_sids()
    owners = (current_user_sid(),) if require_protected else (current_user_sid(), _SID_ADMINISTRATORS)
    if info["owner"] not in owners:
        return f"owned by {info['owner']}, not the current user"
    if not info["dacl_present"]:
        return "has a NULL DACL (everyone has full access)"
    if require_protected and not info["protected"]:
        return "inherits permissions from its parent directory"
    if info["unsupported_ace_types"]:
        return f"has unsupported ACE types {info['unsupported_ace_types']}"
    foreign = sorted(set(info["allowed"]) - trusted)
    if foreign:
        return f"grants access to other accounts ({', '.join(foreign)})"
    return None


_UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000


def _reset_to_inherit(path: str) -> None:
    """Drop explicit ACEs and re-enable inheritance, so ``path`` takes exactly its parent's inheritable ACEs."""
    sd = wintypes.LPVOID()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:", 1, ctypes.byref(sd), None):
        raise OSError(ctypes.get_last_error(), "ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = wintypes.LPVOID()
        if not _advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        rc = _advapi32.SetNamedSecurityInfoW(
            path, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION | _UNPROTECTED_DACL_SECURITY_INFORMATION,
            None, None, dacl, None,
        )
        if rc != 0:
            raise OSError(rc, "SetNamedSecurityInfoW failed", path)
    finally:
        _kernel32.LocalFree(ctypes.cast(sd, wintypes.HLOCAL))


def harden_private_tree(root: str | os.PathLike[str]) -> None:
    """Make a Roundtable-owned tree private: harden ``root`` and make every descendant inherit only from it.

    Used when ``init`` repairs an existing state root: children created while the root was permissive
    may still carry the old inherited ACEs, which re-protecting the root alone does not remove.
    Links/junctions are never followed or modified. POSIX: directories 0700 and files 0600, applied
    through descriptors opened with O_NOFOLLOW relative to their verified parent (see
    ``harden_private_tree_at``), so a path swapped mid-walk is never changed.
    """
    if not IS_WINDOWS:
        fd = os.open(root, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        try:
            harden_private_tree_at(fd)
        finally:
            os.close(fd)
        return
    harden_private_dir(root)
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            child = os.path.join(current, name)
            if lstat_is_link_like(child):
                continue
            _reset_to_inherit(child)
        dirs[:] = [d for d in dirs if not lstat_is_link_like(os.path.join(current, d))]


def harden_private_tree_at(dir_fd: int) -> None:
    """POSIX: make the directory open as ``dir_fd`` and everything under it private, by descriptor.

    Each entry is classified with ``fstatat(..., AT_SYMLINK_NOFOLLOW)``, opened relative to its
    parent with O_NOFOLLOW, and changed with ``fchmod`` only if the opened object is the same
    regular file or directory (device and inode) and is owned by the effective user. Links and
    foreign-owned objects are left untouched (the access checks report them).
    """
    euid = os.geteuid()
    os.fchmod(dir_fd, 0o700)
    for name in os.listdir(dir_fd):
        try:
            entry = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        is_dir = stat.S_ISDIR(entry.st_mode)
        if entry.st_uid != euid or not (is_dir or stat.S_ISREG(entry.st_mode)):
            continue  # Links, devices, FIFOs and foreign objects are never modified.
        flags = os.O_RDONLY | O_NOFOLLOW | (O_DIRECTORY if is_dir else O_NONBLOCK)
        try:
            child = os.open(name, flags, dir_fd=dir_fd)
        except OSError:
            continue
        try:
            opened = os.fstat(child)
            if (opened.st_dev, opened.st_ino) != (entry.st_dev, entry.st_ino) or opened.st_uid != euid:
                continue  # Replaced between classification and open.
            if is_dir:
                harden_private_tree_at(child)
            else:
                os.fchmod(child, 0o600)
        finally:
            os.close(child)


def owner_is_repairable(path: str | os.PathLike[str]) -> bool:
    """True when ``harden_private_dir`` may take over ``path``: owned by the user (or, on Windows, by
    Administrators after an elevated shell). Never true for a link."""
    if not IS_WINDOWS:
        posix = os.lstat(path)
        return not stat.S_ISLNK(posix.st_mode) and posix.st_uid == os.geteuid()
    return describe_path_security(path)["owner"] in (current_user_sid(), _SID_ADMINISTRATORS)


def harden_private_dir(path: str | os.PathLike[str]) -> None:
    """Replace ``path``'s DACL with a protected one for the current user, SYSTEM and Administrators.

    The ACEs are container/object-inherit, so files and directories created inside afterwards
    are private too. The owner is also set to the current user (an elevated shell would otherwise
    leave BUILTIN\\Administrators as owner); if Windows refuses the owner change, the DACL is still
    applied and ``private_dir_problem`` reports the owner. POSIX: ``chmod 0700`` (the owner cannot
    be changed without privilege, so a foreign owner is still reported by ``private_dir_problem``).
    """
    if not IS_WINDOWS:
        fd = os.open(path, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
        return
    user = current_user_sid()
    sddl = f"O:{user}D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    sd = wintypes.LPVOID()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise OSError(ctypes.get_last_error(), "ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = wintypes.LPVOID()
        if not _advapi32.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        owner = wintypes.LPVOID()
        owner_defaulted = wintypes.BOOL()
        if not _advapi32.GetSecurityDescriptorOwner(sd, ctypes.byref(owner), ctypes.byref(owner_defaulted)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorOwner failed")
        dacl_flags = _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION
        rc = _advapi32.SetNamedSecurityInfoW(
            str(path), _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION | dacl_flags, owner, None, dacl, None,
        )
        if rc != 0:
            rc = _advapi32.SetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT, dacl_flags, None, None, dacl, None)
        if rc != 0:
            raise OSError(rc, "SetNamedSecurityInfoW failed", str(path))
    finally:
        _kernel32.LocalFree(ctypes.cast(sd, wintypes.HLOCAL))


__all__ = [
    "IS_WINDOWS",
    "IGNORE_ALL_CONTENTS",
    "ContainmentError",
    "read_is_ignore_all",
    "LockTimeoutError",
    "current_user_sid",
    "describe_path_security",
    "harden_private_dir",
    "harden_private_tree",
    "harden_private_tree_at",
    "owner_is_repairable",
    "private_dir_problem",
    "private_temp_dir",
    "release_process_job",
    "run_contained",
    "spawn_contained",
    "validate_session_id",
    "windows_lock_dir",
    "O_BINARY",
    "O_DIRECTORY",
    "O_NOFOLLOW",
    "O_NONBLOCK",
    "SUPPORTS_DIR_FD",
    "candidate_executables",
    "directory_lock",
    "executable_suffixes",
    "fchmod_if_supported",
    "is_executable_file",
    "is_link_like",
    "is_pid_alive",
    "is_windows_alias_stub",
    "kill_process_tree",
    "lock_fd",
    "lstat_is_link_like",
    "open_regular_nofollow",
    "prepare_argv",
    "replace_file",
    "unlock_fd",
]
