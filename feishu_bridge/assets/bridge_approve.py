#!/usr/bin/env python3
"""Cursor hook: route shell / MCP / delete approvals to the Feishu bridge.

Installed (by `feishu-cursor install-hooks`) to ~/.cursor/hooks/bridge_approve.py
and referenced from ~/.cursor/hooks.json.

Behaviour:
  * NOT bridge-driven (no FEISHU_BRIDGE_SOCK/CHAT in env): return
    {"continue": true} with no permission -> Cursor uses its normal permission
    flow. Your regular IDE / CLI usage is unaffected.
  * Bridge-driven: forward the event to the bridge's approval broker over a Unix
    socket and return its decision. The broker applies the smart policy and,
    when needed, asks you on Feishu and blocks until you answer.

Reads JSON on stdin, writes a decision JSON on stdout. Stdlib only; portable.
"""
import json
import os
import socket
import sys


def _emit(obj):
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    sock_path = os.environ.get("FEISHU_BRIDGE_SOCK", "")
    chat = os.environ.get("FEISHU_BRIDGE_CHAT", "")
    fail_mode = os.environ.get("FEISHU_BRIDGE_FAIL", "closed").lower()

    # "Bridge-driven" is determined purely by env vars the bridge sets when it
    # spawns cursor-agent. Absent -> normal IDE/CLI usage -> never block.
    if not sock_path or not chat:
        _emit({"continue": True})
        return
    # Bridge-driven but socket gone => broker crashed; fall through to fail-mode.

    try:
        timeout = float(os.environ.get("FEISHU_BRIDGE_HOOK_TIMEOUT", "3500"))
    except ValueError:
        timeout = 3500.0

    request = {
        "chat": chat,
        "hook_event_name": payload.get("hook_event_name", ""),
        "payload": payload,
    }

    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(sock_path)
        s.sendall((json.dumps(request) + "\n").encode("utf-8"))
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        s.close()
        _emit(json.loads(buf.decode("utf-8")))
    except Exception as exc:
        if fail_mode == "open":
            _emit({"continue": True, "permission": "allow"})
        else:
            _emit({
                "continue": True,
                "permission": "deny",
                "user_message": f"审批桥不可用，已拒绝（{exc}）。",
                "agent_message": "Feishu approval bridge unavailable; action denied.",
            })


if __name__ == "__main__":
    main()
