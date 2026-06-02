"""Install/uninstall the approval hook into Cursor's user-level hooks.

Writes ~/.cursor/hooks/bridge_approve.py and merges ~/.cursor/hooks.json,
preserving any hooks the user already has. Paths are computed at install time
so this works on any machine / any home directory.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Tuple

HOOK_EVENTS = {
    "beforeShellExecution": {},
    "beforeMCPExecution": {},
    "preToolUse": {"matcher": "Delete"},
}
HOOK_TIMEOUT = 3600
HOOK_MARKER = "bridge_approve.py"


def cursor_dir() -> Path:
    return Path(os.environ.get("CURSOR_CONFIG_DIR", str(Path.home() / ".cursor"))).expanduser()


def _asset_text() -> str:
    try:
        from importlib.resources import files

        return (files("feishu_bridge") / "assets" / "bridge_approve.py").read_text(encoding="utf-8")
    except Exception:
        # Fallback to a path next to this module.
        return (Path(__file__).resolve().parent / "assets" / "bridge_approve.py").read_text(
            encoding="utf-8"
        )


def install_hooks() -> Tuple[Path, Path]:
    cdir = cursor_dir()
    hooks_subdir = cdir / "hooks"
    hooks_subdir.mkdir(parents=True, exist_ok=True)

    script_path = hooks_subdir / "bridge_approve.py"
    script_path.write_text(_asset_text(), encoding="utf-8")
    try:
        script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        # No-op / unsupported on some filesystems (e.g. Windows); harmless.
        pass

    hooks_json = cdir / "hooks.json"
    data = {"version": 1, "hooks": {}}
    if hooks_json.exists():
        try:
            data = json.loads(hooks_json.read_text(encoding="utf-8")) or data
        except Exception:
            pass
    data.setdefault("version", 1)
    hooks = data.setdefault("hooks", {})

    # Use the interpreter running the installer (works on Windows where there
    # is no ``python3``), quoting to tolerate spaces in the paths.
    interpreter = sys.executable or ("python" if os.name == "nt" else "python3")
    command = f'"{interpreter}" "{script_path}"'
    for event, extra in HOOK_EVENTS.items():
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            entries = []
            hooks[event] = entries
        # Drop any prior bridge entry (so we can update the path/options).
        entries[:] = [
            e for e in entries
            if not (isinstance(e, dict) and HOOK_MARKER in str(e.get("command", "")))
        ]
        entry = {"command": command, "timeout": HOOK_TIMEOUT}
        entry.update(extra)
        entries.append(entry)

    hooks_json.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return hooks_json, script_path


def uninstall_hooks(remove_script: bool = True) -> bool:
    cdir = cursor_dir()
    hooks_json = cdir / "hooks.json"
    changed = False
    if hooks_json.exists():
        try:
            data = json.loads(hooks_json.read_text(encoding="utf-8"))
        except Exception:
            data = None
        if isinstance(data, dict) and isinstance(data.get("hooks"), dict):
            for event, entries in list(data["hooks"].items()):
                if isinstance(entries, list):
                    new = [
                        e for e in entries
                        if not (isinstance(e, dict) and HOOK_MARKER in str(e.get("command", "")))
                    ]
                    if len(new) != len(entries):
                        changed = True
                    if new:
                        data["hooks"][event] = new
                    else:
                        del data["hooks"][event]
            hooks_json.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if remove_script:
        script_path = cdir / "hooks" / "bridge_approve.py"
        if script_path.exists():
            script_path.unlink()
            changed = True
    return changed


def is_installed() -> bool:
    cdir = cursor_dir()
    script = cdir / "hooks" / "bridge_approve.py"
    hooks_json = cdir / "hooks.json"
    if not script.exists() or not hooks_json.exists():
        return False
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except Exception:
        return False
    hooks = data.get("hooks", {}) if isinstance(data, dict) else {}
    for event in HOOK_EVENTS:
        entries = hooks.get(event, [])
        if not any(isinstance(e, dict) and HOOK_MARKER in str(e.get("command", "")) for e in entries):
            return False
    return True
