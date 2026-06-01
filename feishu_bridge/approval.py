"""Approval broker.

A small Unix-domain-socket server that the ``beforeShellExecution`` /
``beforeMCPExecution`` / ``preToolUse`` hook talks to. For each gated action it
applies the per-chat permission policy and, when needed, pushes an interactive
approval card to Feishu and *blocks* until the user taps a button (or replies
``yes``/``no``), or a timeout elapses.

Threading model: the socket server runs one handler thread per hook
connection. Each handler blocks on a ``threading.Event`` that is set either by
a card-action callback or a text reply (both arrive on the lark WS thread and
are dispatched into this broker via ``resolve`` / ``resolve_chat``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import socketserver
import threading
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional

from . import cards

log = logging.getLogger("feishu_bridge.approval")

# --- shell command classification (smart mode) -----------------------------
SAFE_CMDS = {
    "ls", "pwd", "echo", "cat", "head", "tail", "wc", "grep", "rg", "find",
    "which", "type", "file", "stat", "du", "df", "tree", "date", "env",
    "printenv", "whoami", "hostname", "uname", "ps", "sort", "uniq", "cut",
    "basename", "dirname", "realpath", "readlink", "jq", "column", "diff",
    "cmp", "true", "false", "sleep", "id", "groups", "nl", "tac", "seq",
    "expr", "test", "wc", "md5sum", "sha256sum", "yes",
}
GIT_SAFE = {
    "status", "diff", "log", "show", "branch", "remote", "rev-parse",
    "describe", "blame", "ls-files", "ls-tree", "cat-file", "shortlog",
    "whatchanged", "reflog", "tag", "config",
}

RISKY = re.compile(
    r"(?:^|[\s;&|()`])(sudo|doas|rm|rmdir|mv|dd|mkfs\w*|fdisk|parted|chmod|chown|"
    r"chgrp|kill|killall|pkill|shutdown|reboot|halt|poweroff|truncate|tee|ln|"
    r"mkfifo|crontab|systemctl|service|mount|umount)\b"
    r"|>>?\s*\S"  # output redirection into a file
    r"|\bgit\s+(push|reset|clean|checkout|switch|restore|rebase|merge|cherry-pick|"
    r"commit|am|apply|rm|mv|filter-branch|gc|prune)\b"
    r"|\bgit\b[^\n;|&]*--force"
    r"|\b(pip|pip3|pipx|conda|poetry|uv)\s+(install|uninstall|remove|add|sync)\b"
    r"|\b(apt|apt-get|yum|dnf|brew|pacman|zypper|snap)\b"
    r"|\b(npm|yarn|pnpm|bun)\s+(install|i|add|ci|remove|rm|uninstall|update)\b"
    r"|\b(curl|wget|nc|ncat|netcat|ssh|scp|sftp|rsync|ftp|telnet)\b"
    r"|\b(docker|podman|kubectl|helm|terraform|ansible|aws|gcloud|az)\b"
    r"|\bmake\b",
    re.IGNORECASE,
)
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass
class PendingApproval:
    token: str
    chat_id: Optional[str]
    kind: str
    detail: str
    event: threading.Event = field(default_factory=threading.Event)
    result: Optional[str] = None
    by: str = ""
    card_msg_id: Optional[str] = None


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):  # noqa: D401
        broker: "ApprovalBroker" = self.server.broker  # type: ignore[attr-defined]
        try:
            line = self.rfile.readline()
            if not line:
                return
            req = json.loads(line.decode("utf-8"))
        except Exception as exc:
            log.warning("bad hook request: %s", exc)
            self._reply({"permission": "deny", "agent_message": "bridge: bad request"})
            return
        try:
            decision = broker.handle_request(req)
        except Exception as exc:
            log.exception("approval handling failed")
            decision = {"permission": "deny", "agent_message": f"bridge error: {exc}"}
        self._reply(decision)

    def _reply(self, decision: dict):
        try:
            self.wfile.write((json.dumps(decision) + "\n").encode("utf-8"))
            self.wfile.flush()
        except Exception:
            pass


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class ApprovalBroker:
    def __init__(self, sock_path: str, feishu, sessions, config):
        self.sock_path = sock_path
        self.feishu = feishu
        self.sessions = sessions
        self.config = config
        self._lock = threading.RLock()
        self._by_token: Dict[str, PendingApproval] = {}
        self._by_chat: Dict[str, PendingApproval] = {}
        self._server: Optional[_Server] = None

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass
        os.makedirs(os.path.dirname(self.sock_path) or ".", exist_ok=True)
        self._server = _Server(self.sock_path, _Handler)
        self._server.broker = self  # type: ignore[attr-defined]
        try:
            os.chmod(self.sock_path, 0o600)
        except OSError:
            pass
        threading.Thread(target=self._server.serve_forever, name="approval-broker", daemon=True).start()
        log.info("approval broker listening on %s", self.sock_path)

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if os.path.exists(self.sock_path):
            try:
                os.unlink(self.sock_path)
            except OSError:
                pass

    # -- request handling ---------------------------------------------------
    def handle_request(self, req: dict) -> dict:
        chat = req.get("chat")
        event_name = req.get("hook_event_name", "")
        payload = req.get("payload", {}) or {}
        kind, detail, cwd = self._describe(event_name, payload)

        mode = self.sessions.get_mode(chat) if chat else self.config.default_perm_mode
        if mode == "yolo":
            return self._decision_dict("allow", kind)

        if not self._should_ask(mode, event_name, payload):
            return self._decision_dict("allow", kind)

        agent_reason = payload.get("agent_reason") or payload.get("reason")
        return self._ask_feishu(chat, kind, detail, cwd, agent_reason)

    def _describe(self, event_name: str, payload: dict):
        tool_input = payload.get("tool_input", {}) or {}
        cwd = payload.get("cwd") or tool_input.get("working_directory")
        if event_name == "beforeShellExecution":
            cmd = payload.get("command") or tool_input.get("command") or ""
            return "Shell 命令", cmd, cwd
        if event_name == "beforeMCPExecution":
            tool = payload.get("tool_name") or tool_input.get("tool_name") or "MCP"
            args = tool_input or payload.get("arguments") or {}
            return f"MCP 调用 · {tool}", json.dumps(args, ensure_ascii=False)[:1500], cwd
        if event_name == "preToolUse":
            tool = payload.get("tool_name", "Tool")
            path = tool_input.get("path") or tool_input.get("file_path") or json.dumps(tool_input, ensure_ascii=False)
            return f"{tool}", str(path), cwd
        return event_name or "操作", json.dumps(payload, ensure_ascii=False)[:1500], cwd

    def _should_ask(self, mode: str, event_name: str, payload: dict) -> bool:
        if event_name == "beforeMCPExecution":
            return True  # MCP can do anything; always confirm in smart/ask
        if event_name == "preToolUse":
            return payload.get("tool_name") == "Delete"
        # beforeShellExecution
        if mode == "ask":
            return True
        command = payload.get("command") or (payload.get("tool_input", {}) or {}).get("command") or ""
        return self._shell_should_ask(command)

    @staticmethod
    def _shell_should_ask(command: str) -> bool:
        if not command or not command.strip():
            return True
        if RISKY.search(command):
            return True
        segments = re.split(r"&&|\|\||[;\n|]", command)
        for seg in segments:
            toks = seg.strip().split()
            i = 0
            while i < len(toks) and ENV_ASSIGN.match(toks[i]):
                i += 1
            if i >= len(toks):
                continue
            cmd0 = os.path.basename(toks[i])
            if cmd0 == "git":
                sub = toks[i + 1] if i + 1 < len(toks) else ""
                if sub not in GIT_SAFE:
                    return True
            elif cmd0 not in SAFE_CMDS:
                return True
        return False

    def _ask_feishu(self, chat, kind, detail, cwd, agent_reason) -> dict:
        token = uuid.uuid4().hex
        pending = PendingApproval(token=token, chat_id=chat, kind=kind, detail=detail)
        with self._lock:
            self._by_token[token] = pending
            if chat:
                self._by_chat[chat] = pending

        if chat and self.feishu:
            try:
                card = cards.approval_card(token, kind, detail, cwd=cwd, agent_reason=agent_reason)
                pending.card_msg_id = self.feishu.send_card(chat, card)
            except Exception:
                log.exception("failed to send approval card")

        got = pending.event.wait(self.config.approval_timeout)

        with self._lock:
            self._by_token.pop(token, None)
            if chat and self._by_chat.get(chat) is pending:
                self._by_chat.pop(chat, None)

        if not got:
            self._finalize_card(pending, "timeout", "")
            decision = self.config.approval_timeout_decision
            return self._decision_dict(decision, kind, timed_out=True)

        decision = pending.result or "deny"
        if decision == "allow_yolo":
            if chat:
                self.sessions.set_mode(chat, "yolo")
            decision = "allow"
        return self._decision_dict(decision, kind)

    # -- resolution (called from WS thread via bridge) ----------------------
    def has_pending(self, chat_id: str) -> bool:
        with self._lock:
            return chat_id in self._by_chat

    def resolve(self, token: str, decision: str, by: str = "") -> Optional[PendingApproval]:
        with self._lock:
            pending = self._by_token.get(token)
        if not pending:
            return None
        pending.result = decision
        pending.by = by
        pending.event.set()
        self._finalize_card(pending, decision, by)
        return pending

    def resolve_chat(self, chat_id: str, decision: str, by: str = "") -> Optional[PendingApproval]:
        with self._lock:
            pending = self._by_chat.get(chat_id)
        if not pending:
            return None
        return self.resolve(pending.token, decision, by)

    def _finalize_card(self, pending: PendingApproval, decision: str, by: str) -> None:
        if not (pending.card_msg_id and self.feishu):
            return
        try:
            self.feishu.update_card(
                pending.card_msg_id, cards.decided_card(pending.kind, pending.detail, decision, by)
            )
        except Exception:
            log.exception("failed to finalize approval card")

    @staticmethod
    def _decision_dict(decision: str, kind: str, timed_out: bool = False) -> dict:
        if decision == "allow":
            return {"continue": True, "permission": "allow"}
        if timed_out:
            msg = "审批超时，已自动拒绝该操作。"
        else:
            msg = "用户已拒绝该操作。"
        return {
            "continue": True,
            "permission": "deny",
            "user_message": msg,
            "agent_message": f"User denied via Feishu ({kind}). {msg} 请尝试其他方案或先征求用户同意。",
        }
