"""Background daemon management: start / stop / status + supervisor loop.

`start` launches a detached supervisor (own session) that keeps the bridge
running and restarts it on exit. No systemd required; portable across machines.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .config import Config


def _run_dir(cfg: Config) -> Path:
    p = Path(cfg.home) / "run"
    p.mkdir(parents=True, exist_ok=True)
    return p


def supervisor_pidfile(cfg: Config) -> Path:
    return _run_dir(cfg) / "supervisor.pid"


def bridge_pidfile(cfg: Config) -> Path:
    return _run_dir(cfg) / "bridge.pid"


def daemon_log(cfg: Config) -> Path:
    Path(cfg.state_dir).mkdir(parents=True, exist_ok=True)
    return Path(cfg.state_dir) / "bridge.out"


def _read_pid(p: Path):
    try:
        return int(Path(p).read_text().strip())
    except Exception:
        return None


def _alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _child_env(cfg: Config) -> dict:
    env = dict(os.environ)
    env["FEISHU_CURSOR_HOME"] = cfg.home
    if cfg.env_file:
        env["FEISHU_CURSOR_ENV"] = cfg.env_file
    return env


def is_running(cfg: Config) -> bool:
    return _alive(_read_pid(supervisor_pidfile(cfg)))


def start(cfg: Config):
    if is_running(cfg):
        return False, _read_pid(supervisor_pidfile(cfg))
    log = daemon_log(cfg)
    logf = open(log, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "feishu_bridge", "_supervise"],
        stdout=logf,
        stderr=logf,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd=cfg.workspace or None,
        env=_child_env(cfg),
    )
    supervisor_pidfile(cfg).write_text(str(proc.pid))
    return True, proc.pid


_STOP = False


def supervise(cfg: Config) -> int:
    global _STOP

    def _handle(_sig, _frm):
        global _STOP
        _STOP = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    while not _STOP:
        child = subprocess.Popen(
            [sys.executable, "-m", "feishu_bridge", "run"],
            stdin=subprocess.DEVNULL,
            cwd=cfg.workspace or None,
            env=_child_env(cfg),
        )
        bridge_pidfile(cfg).write_text(str(child.pid))
        while True:
            try:
                child.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if _STOP:
                    child.terminate()
                    try:
                        child.wait(10)
                    except Exception:
                        child.kill()
                    break
        if _STOP:
            break
        print(f"[supervisor] bridge exited code={child.returncode}; restart in 3s", flush=True)
        time.sleep(3)

    try:
        bridge_pidfile(cfg).unlink()
    except Exception:
        pass
    return 0


def stop(cfg: Config) -> bool:
    pid = _read_pid(supervisor_pidfile(cfg))
    if not _alive(pid):
        for f in (supervisor_pidfile(cfg), bridge_pidfile(cfg)):
            try:
                f.unlink()
            except Exception:
                pass
        return False

    def _signal_group(sig):
        try:
            os.killpg(os.getpgid(pid), sig)
        except Exception:
            try:
                os.kill(pid, sig)
            except Exception:
                pass

    _signal_group(signal.SIGTERM)
    for _ in range(30):
        if not _alive(pid):
            break
        time.sleep(0.5)
    if _alive(pid):
        _signal_group(signal.SIGKILL)
    for f in (supervisor_pidfile(cfg), bridge_pidfile(cfg)):
        try:
            f.unlink()
        except Exception:
            pass
    return True


def status(cfg: Config) -> dict:
    sp = _read_pid(supervisor_pidfile(cfg))
    bp = _read_pid(bridge_pidfile(cfg))
    return {
        "running": _alive(sp),
        "supervisor_pid": sp if _alive(sp) else None,
        "bridge_pid": bp if _alive(bp) else None,
        "log": str(daemon_log(cfg)),
    }
