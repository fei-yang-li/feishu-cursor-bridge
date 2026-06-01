"""Cross-platform process helpers.

The bridge spawns and supervises child processes (the daemon supervisor, the
bridge itself, and each ``cursor-agent`` run). On Unix it relies on process
groups + POSIX signals (``os.killpg`` / ``SIGTERM`` / ``SIGKILL``); none of
those exist on Windows. This module hides the difference behind a small set of
helpers so the rest of the code stays platform-neutral.

Key ideas:
  * :func:`detached_kwargs` — spawn a long-lived background process detached
    from the parent (Unix: ``start_new_session``; Windows: ``DETACHED_PROCESS``
    + ``CREATE_NEW_PROCESS_GROUP``).
  * :func:`group_kwargs` — spawn a child as the leader of its own group so the
    whole tree can be terminated later (Unix: ``start_new_session``; Windows:
    ``CREATE_NEW_PROCESS_GROUP``).
  * :func:`terminate_process` / :func:`terminate_pid` — terminate a process and
    its descendants gracefully, then forcefully.
  * :func:`pid_alive` — liveness check that works on both platforms.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

IS_WINDOWS = os.name == "nt"


def detached_kwargs() -> dict:
    """Popen kwargs to fully detach a background daemon process."""
    if IS_WINDOWS:
        flags = 0
        flags |= getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        return {"creationflags": flags}
    return {"start_new_session": True}


def group_kwargs() -> dict:
    """Popen kwargs to start a child as the root of a killable process group."""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def pid_alive(pid) -> bool:
    if not pid:
        return False
    pid = int(pid)
    if IS_WINDOWS:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _taskkill(pid: int, force: bool) -> bool:
    args = ["taskkill", "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    try:
        subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return True
    except Exception:
        return False


def terminate_pid(pid, timeout: float = 15.0) -> None:
    """Terminate ``pid`` and its descendants, escalating to a hard kill."""
    if not pid or not pid_alive(pid):
        return
    pid = int(pid)
    if IS_WINDOWS:
        # taskkill /T terminates the whole tree; try graceful then forced.
        _taskkill(pid, force=False)
        if _wait_gone(pid, timeout):
            return
        _taskkill(pid, force=True)
        return

    def _killpg(sig):
        try:
            os.killpg(os.getpgid(pid), sig)
        except Exception:
            try:
                os.kill(pid, sig)
            except Exception:
                pass

    _killpg(signal.SIGTERM)
    if _wait_gone(pid, timeout):
        return
    _killpg(signal.SIGKILL)


def terminate_process(proc, timeout: float = 10.0) -> bool:
    """Terminate a :class:`subprocess.Popen` and its children.

    Returns ``True`` if a terminate signal was delivered.
    """
    if proc is None or proc.poll() is not None:
        return False
    pid = proc.pid
    if IS_WINDOWS:
        _taskkill(pid, force=False)
        try:
            proc.wait(timeout)
        except Exception:
            _taskkill(pid, force=True)
            try:
                proc.kill()
            except Exception:
                pass
        return True
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        try:
            proc.terminate()
        except Exception:
            return False
    try:
        proc.wait(timeout)
    except Exception:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return True


def _wait_gone(pid: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.5)
    return not pid_alive(pid)


def install_signal_handlers(handler) -> None:
    """Register a stop handler for the signals available on this platform."""
    sigs = [signal.SIGINT, signal.SIGTERM]
    if IS_WINDOWS and hasattr(signal, "SIGBREAK"):
        sigs.append(signal.SIGBREAK)  # type: ignore[attr-defined]
    for sig in sigs:
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError, RuntimeError):
            # Some signals can't be set outside the main thread / on Windows.
            pass


def hook_interpreter() -> str:
    """Best-effort path to a Python interpreter for the installed hook."""
    return sys.executable or ("python" if IS_WINDOWS else "python3")
