"""feishu-cursor command-line interface.

Quick deploy on any machine:

    pip install /path/to/feishu_bridge        # or: pip install feishu-cursor-bridge
    feishu-cursor init                         # configure + install hooks
    feishu-cursor start                        # run as background daemon
    feishu-cursor status / logs -f / stop

`python -m feishu_bridge <cmd>` is equivalent.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from . import __version__, config as cfgmod, daemon, hooks_install, ipc


def _enable_ansi() -> bool:
    """Best-effort enable of ANSI color on the current terminal.

    Modern terminals (incl. Windows Terminal / recent Windows 10+ consoles)
    support ANSI escapes; older Windows consoles need VT processing turned on.
    Returns whether colored output should be used.
    """
    if not sys.stdout.isatty():
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


_COLOR = _enable_ansi()
C_OK = "\033[32m✓\033[0m" if _COLOR else "[OK]"
C_NO = "\033[31m✗\033[0m" if _COLOR else "[X]"
C_WARN = "\033[33m!\033[0m" if _COLOR else "[!]"


def _eprint(*a):
    print(*a, file=sys.stderr)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _apply_overrides(args) -> None:
    if getattr(args, "env", None):
        os.environ["FEISHU_CURSOR_ENV"] = str(Path(args.env).expanduser())
    if getattr(args, "workspace", None):
        os.environ["BRIDGE_WORKSPACE"] = str(Path(args.workspace).expanduser().resolve())


def _check_feishu(app_id: str, app_secret: str, domain: str):
    base = "https://open.larksuite.com" if domain.lower() == "lark" else "https://open.feishu.cn"
    url = base + "/open-apis/auth/v3/tenant_access_token/internal"
    data = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=12)
        body = json.loads(r.read().decode())
        if body.get("code") == 0:
            return True, "credentials valid"
        return False, f"code={body.get('code')} msg={body.get('msg')}"
    except Exception as exc:
        return False, str(exc)


def _cursor_agent_argv():
    """Runnable argv prefix for cursor-agent (handles Windows .cmd/.bat)."""
    exe = shutil.which("cursor-agent")
    if not exe:
        return None
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe]
    return [exe]


def _check_cursor(api_key: str):
    argv = _cursor_agent_argv()
    if not argv:
        return False, "cursor-agent not found on PATH"
    env = dict(os.environ, CURSOR_API_KEY=api_key)
    try:
        p = subprocess.run(argv + ["--list-models"], env=env, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        return False, str(exc)
    if p.returncode == 0 and "auto" in p.stdout:
        n = sum(1 for ln in p.stdout.splitlines() if ln.strip() and " - " in ln)
        return True, f"key valid ({n} models available)"
    return False, (p.stderr or p.stdout or "list-models failed").strip()[:200]


def write_config_env(path: Path, values: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    order = [
        "LARK_APP_ID", "LARK_APP_SECRET", "LARK_DOMAIN",
        "CURSOR_API_KEY", "CURSOR_MODEL",
        "ALLOWED_OPEN_IDS", "ALLOWED_CHAT_IDS",
        "BRIDGE_WORKSPACE", "DEFAULT_PERM_MODE",
        "APPROVAL_TIMEOUT", "APPROVAL_TIMEOUT_DECISION",
        "POST_TOOL_CALLS", "MAX_MSG_CHARS",
    ]
    lines = ["# feishu-cursor config. Contains secrets -- do not share.", ""]
    for k in order:
        lines.append(f"{k}={values.get(k, '')}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _existing_values() -> dict:
    """Read current config.env values (if any) to use as prompt defaults."""
    f = cfgmod.resolve_env_file(None)
    vals = {}
    if f and f.exists():
        for raw in f.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                vals[k.strip()] = v.strip()
    return vals


def _prompt(label: str, default: str = "", secret: bool = False) -> str:
    suffix = f" [{'*' * 6 if (secret and default) else default}]" if default else ""
    while True:
        if secret:
            val = getpass.getpass(f"{label}{suffix}: ").strip()
        else:
            val = input(f"{label}{suffix}: ").strip()
        if not val and default:
            return default
        if val:
            return val
        print("  (required)")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_init(args) -> int:
    home = cfgmod.home_dir()
    home.mkdir(parents=True, exist_ok=True)
    cur = _existing_values()
    interactive = sys.stdin.isatty() and not args.non_interactive

    def pick(flag, key, default="", secret=False, prompt=None):
        if flag:
            return flag
        if args.non_interactive:
            return cur.get(key, default)
        if prompt is None:
            return cur.get(key, default)
        return _prompt(prompt, cur.get(key, default), secret=secret)

    print(f"Configuring feishu-cursor (home: {home})\n")
    app_id = pick(args.app_id, "LARK_APP_ID", prompt="Feishu App ID (cli_...)")
    app_secret = pick(args.app_secret, "LARK_APP_SECRET", secret=True, prompt="Feishu App Secret")
    domain = (args.domain or cur.get("LARK_DOMAIN", "feishu")).strip() or "feishu"
    cursor_key = pick(args.cursor_key, "CURSOR_API_KEY", secret=True, prompt="Cursor API key")
    workspace = args.workspace or cur.get("BRIDGE_WORKSPACE", os.getcwd())
    if interactive and not args.workspace:
        workspace = _prompt("Workspace dir (repo the agent works on)", workspace)
    workspace = str(Path(workspace).expanduser().resolve())
    model = args.model if args.model is not None else cur.get("CURSOR_MODEL", "")
    mode = args.mode or cur.get("DEFAULT_PERM_MODE", "smart")
    allow = ",".join(args.allow_open_id) if args.allow_open_id else cur.get("ALLOWED_OPEN_IDS", "")

    values = {
        "LARK_APP_ID": app_id,
        "LARK_APP_SECRET": app_secret,
        "LARK_DOMAIN": domain,
        "CURSOR_API_KEY": cursor_key,
        "CURSOR_MODEL": model,
        "ALLOWED_OPEN_IDS": allow,
        "ALLOWED_CHAT_IDS": cur.get("ALLOWED_CHAT_IDS", ""),
        "BRIDGE_WORKSPACE": workspace,
        "DEFAULT_PERM_MODE": mode,
        "APPROVAL_TIMEOUT": cur.get("APPROVAL_TIMEOUT", "1800"),
        "APPROVAL_TIMEOUT_DECISION": cur.get("APPROVAL_TIMEOUT_DECISION", "deny"),
        "POST_TOOL_CALLS": cur.get("POST_TOOL_CALLS", "true"),
        "MAX_MSG_CHARS": cur.get("MAX_MSG_CHARS", "3500"),
    }
    cfg_path = cfgmod.config_file()
    write_config_env(cfg_path, values)
    print(f"\n{C_OK} wrote config: {cfg_path}")

    hooks_json, script = hooks_install.install_hooks()
    print(f"{C_OK} installed hooks: {hooks_json}")
    print(f"{C_OK} installed hook script: {script}")

    print("\nValidating…")
    os.environ["FEISHU_CURSOR_ENV"] = str(cfg_path)
    cmd_doctor(args)
    print("\nNext: `feishu-cursor start` to run as a daemon, then message your Feishu bot.")
    print("Reminder: in Feishu console set BOTH 事件配置 and 回调配置 to 长连接, and publish a version.")
    return 0


def cmd_install_hooks(_args) -> int:
    hooks_json, script = hooks_install.install_hooks()
    print(f"{C_OK} hooks.json: {hooks_json}")
    print(f"{C_OK} hook script: {script}")
    return 0


def cmd_uninstall_hooks(args) -> int:
    changed = hooks_install.uninstall_hooks(remove_script=not args.keep_script)
    print(f"{'removed bridge hooks' if changed else 'no bridge hooks found'}")
    return 0


def cmd_run(args) -> int:
    _apply_overrides(args)
    from .bridge import main as bridge_main

    return bridge_main() or 0


def cmd_supervise(args) -> int:
    _apply_overrides(args)
    cfg = cfgmod.load_config()
    return daemon.supervise(cfg)


def cmd_start(args) -> int:
    _apply_overrides(args)
    cfg = cfgmod.load_config()
    problems = cfg.validate()
    if problems:
        _eprint("Cannot start — config incomplete:")
        for p in problems:
            _eprint("  - " + p)
        _eprint("Run `feishu-cursor init` first.")
        return 1
    if daemon.is_running(cfg):
        st = daemon.status(cfg)
        print(f"{C_WARN} already running (supervisor pid {st['supervisor_pid']}).")
        return 0
    started, pid = daemon.start(cfg)
    print(f"{C_OK} started daemon (supervisor pid {pid})")
    print(f"  workspace: {cfg.workspace}")
    print(f"  log:       {daemon.daemon_log(cfg)}")
    print("  check with: feishu-cursor status   /   feishu-cursor logs -f")
    return 0


def cmd_stop(args) -> int:
    cfg = cfgmod.load_config()
    stopped = daemon.stop(cfg)
    print(f"{C_OK} stopped." if stopped else "not running.")
    return 0


def cmd_restart(args) -> int:
    cfg = cfgmod.load_config()
    daemon.stop(cfg)
    return cmd_start(args)


def cmd_status(args) -> int:
    cfg = cfgmod.load_config()
    st = daemon.status(cfg)
    print(f"daemon running : {'yes' if st['running'] else 'no'}")
    if st["supervisor_pid"]:
        print(f"supervisor pid : {st['supervisor_pid']}")
    if st["bridge_pid"]:
        print(f"bridge pid     : {st['bridge_pid']}")
    print(f"home           : {cfg.home}")
    print(f"config         : {cfg.env_file or '(none)'}")
    print(f"workspace      : {cfg.workspace}")
    print(f"perm mode      : {cfg.default_perm_mode}")
    print(f"hooks installed: {'yes' if hooks_install.is_installed() else 'no'}")
    print(f"log            : {st['log']}")
    log = Path(st["log"])
    if log.exists():
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()
        conn = [l for l in tail if "connected to wss" in l or "disconnected" in l]
        if conn:
            print(f"last conn event: {conn[-1].split('] ')[-1][:90]}")
    return 0


def cmd_logs(args) -> int:
    cfg = cfgmod.load_config()
    log = daemon.daemon_log(cfg)
    if not log.exists():
        print(f"(no log yet at {log})")
        return 0
    if args.follow:
        _follow(log, args.lines)
        return 0
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    print("\n".join(lines[-args.lines:]))
    return 0


def _follow(log: Path, lines: int) -> None:
    """Portable ``tail -f``: print the last ``lines`` then stream new content.

    Implemented in pure Python so it works identically on Linux, macOS and
    Windows (which has no ``tail``).
    """
    import time

    with open(log, "r", encoding="utf-8", errors="replace") as f:
        existing = f.readlines()
        tail = existing[-lines:] if lines > 0 else existing
        sys.stdout.write("".join(tail))
        sys.stdout.flush()
        f.seek(0, os.SEEK_END)
        try:
            while True:
                chunk = f.read()
                if chunk:
                    sys.stdout.write(chunk)
                    sys.stdout.flush()
                else:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass


def cmd_doctor(args) -> int:
    cfg = cfgmod.load_config()
    checks = []

    try:
        import lark_oapi  # noqa: F401
        checks.append((True, "lark-oapi importable", ""))
    except Exception as exc:
        checks.append((False, "lark-oapi importable", str(exc)))

    exe = shutil.which("cursor-agent")
    checks.append((bool(exe), "cursor-agent on PATH", exe or "not found — install Cursor CLI"))

    checks.append((bool(cfg.env_file), "config file", cfg.env_file or "missing — run `feishu-cursor init`"))

    if cfg.app_id and cfg.app_secret and not cfg.app_id.startswith("cli_xxx"):
        ok, detail = _check_feishu(cfg.app_id, cfg.app_secret, cfg.domain)
        checks.append((ok, "Feishu app credentials", detail))
    else:
        checks.append((False, "Feishu app credentials", "not set"))

    if cfg.cursor_api_key and not cfg.cursor_api_key.startswith(("cursor_xxx", "crsr_xxx")):
        ok, detail = _check_cursor(cfg.cursor_api_key)
        checks.append((ok, "Cursor API key", detail))
    else:
        checks.append((False, "Cursor API key", "not set"))

    checks.append((hooks_install.is_installed(), "approval hooks installed",
                   str(hooks_install.cursor_dir() / "hooks.json")))

    ws_ok = bool(cfg.workspace) and Path(cfg.workspace).is_dir()
    checks.append((ws_ok, "workspace dir", cfg.workspace))

    if ipc.is_tcp_endpoint(cfg.sock_path):
        # Windows uses a loopback TCP endpoint; no directory to check.
        checks.append((True, "approval IPC endpoint", f"{cfg.sock_path} (loopback TCP)"))
    else:
        sock_dir = Path(cfg.sock_path).parent
        checks.append((os.access(sock_dir, os.W_OK), "socket dir writable", str(sock_dir)))

    print(f"feishu-cursor v{__version__}  (home: {cfg.home})\n")
    all_ok = True
    for ok, label, detail in checks:
        mark = C_OK if ok else C_NO
        all_ok = all_ok and ok
        print(f"  {mark} {label:28s} {detail}")
    print()
    if not all_ok:
        print("Some checks failed — see above. Run `feishu-cursor init` to (re)configure.")
    else:
        print("All good. `feishu-cursor start` to run.")
    return 0 if all_ok else 1


def cmd_models(args) -> int:
    cfg = cfgmod.load_config()
    argv = _cursor_agent_argv()
    if not argv:
        _eprint("cursor-agent not found on PATH")
        return 1
    env = dict(os.environ, CURSOR_API_KEY=cfg.cursor_api_key)
    return subprocess.run(argv + ["--list-models"], env=env).returncode


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="feishu-cursor", description="Feishu <-> Cursor agent bridge.")
    p.add_argument("-v", "--version", action="version", version=f"feishu-cursor {__version__}")
    sub = p.add_subparsers(dest="cmd")

    pi = sub.add_parser("init", help="configure credentials + install hooks")
    pi.add_argument("--app-id")
    pi.add_argument("--app-secret")
    pi.add_argument("--cursor-key")
    pi.add_argument("--workspace")
    pi.add_argument("--model", default=None)
    pi.add_argument("--domain", choices=["feishu", "lark"])
    pi.add_argument("--mode", choices=["smart", "ask", "yolo"])
    pi.add_argument("--allow-open-id", action="append", default=[])
    pi.add_argument("--non-interactive", action="store_true")
    pi.set_defaults(func=cmd_init)

    sub.add_parser("install-hooks", help="install/merge the approval hooks").set_defaults(func=cmd_install_hooks)
    pu = sub.add_parser("uninstall-hooks", help="remove the approval hooks")
    pu.add_argument("--keep-script", action="store_true")
    pu.set_defaults(func=cmd_uninstall_hooks)

    pr = sub.add_parser("run", help="run the bridge in the foreground")
    pr.add_argument("--workspace")
    pr.add_argument("--env")
    pr.set_defaults(func=cmd_run)

    ps = sub.add_parser("start", help="start the bridge as a background daemon")
    ps.add_argument("--workspace")
    ps.add_argument("--env")
    ps.set_defaults(func=cmd_start)

    sub.add_parser("stop", help="stop the daemon").set_defaults(func=cmd_stop)
    prs = sub.add_parser("restart", help="restart the daemon")
    prs.add_argument("--workspace")
    prs.add_argument("--env")
    prs.set_defaults(func=cmd_restart)
    sub.add_parser("status", help="show daemon + config status").set_defaults(func=cmd_status)

    pl = sub.add_parser("logs", help="show the bridge log")
    pl.add_argument("-n", "--lines", type=int, default=40)
    pl.add_argument("-f", "--follow", action="store_true")
    pl.set_defaults(func=cmd_logs)

    sub.add_parser("doctor", help="check environment + credentials").set_defaults(func=cmd_doctor)
    sub.add_parser("models", help="list available cursor models").set_defaults(func=cmd_models)

    psup = sub.add_parser("_supervise")  # hidden internal
    psup.set_defaults(func=cmd_supervise)
    return p


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    parser = build_parser()
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
