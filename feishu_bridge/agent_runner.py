"""Run a headless cursor-agent and translate its stream-json into Feishu posts.

We keep one persistent cursor "chat" per Feishu chat (created lazily via
``cursor-agent create-chat`` and reused with ``--resume``), so multi-turn
context is preserved across messages.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import proc

log = logging.getLogger("feishu_bridge.agent_runner")

_ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_IMG_TOKEN = re.compile(r"[\w./~\-]+\.(?:png|jpe?g|gif|webp|bmp)", re.IGNORECASE)
_MAX_IMG_BYTES = 10 * 1024 * 1024  # Feishu image upload limit


def _strip_ansi(text: str) -> str:
    return _ANSI.sub("", text or "")


def _resolve_images(tokens, workspace: str, max_n: int):
    """Map image-like tokens from agent output to real files under workspace."""
    ws = Path(workspace).resolve()
    out, seen = [], set()
    for tok in tokens:
        tok = tok.strip().strip("`'\"")
        if not tok:
            continue
        cand = None
        try:
            p = Path(os.path.expanduser(tok))
            if p.is_absolute() and p.is_file():
                cand = p.resolve()
            elif (ws / tok).is_file():
                cand = (ws / tok).resolve()
            elif "/" not in tok:  # bare filename -> search workspace (first match)
                cand = next((m for m in ws.rglob(tok) if m.is_file()), None)
                cand = cand.resolve() if cand else None
        except Exception:
            cand = None
        if not cand or cand in seen:
            continue
        try:
            if (
                cand.suffix.lower() in IMG_EXTS
                and str(cand).startswith(str(ws))   # keep inside workspace
                and cand.stat().st_size <= _MAX_IMG_BYTES
            ):
                seen.add(cand)
                out.append(str(cand))
        except Exception:
            pass
        if len(out) >= max_n:
            break
    return out


class AgentRunner:
    def __init__(self, config, sessions):
        self.config = config
        self.sessions = sessions
        self.log_dir = Path(config.state_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)

    # -- executable resolution ---------------------------------------------
    def _agent_argv(self) -> list:
        """Resolve cursor-agent into a runnable argv prefix.

        On Windows the launcher is typically ``cursor-agent.cmd``/``.exe`` and
        bare ``Popen("cursor-agent")`` (CreateProcess) won't find it, so we
        resolve the full path via PATH/PATHEXT. Batch launchers (``.cmd`` /
        ``.bat``) additionally need ``cmd /c`` because CreateProcess cannot run
        them directly. On POSIX a bare name is fine (PATH lookup handles it).
        """
        exe = shutil.which("cursor-agent") or "cursor-agent"
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            return ["cmd", "/c", exe]
        return [exe]

    # -- environment --------------------------------------------------------
    def _agent_env(self, chat_id: str) -> dict:
        env = dict(os.environ)
        env["CURSOR_API_KEY"] = self.config.cursor_api_key
        env["FEISHU_BRIDGE_CHAT"] = chat_id
        env["FEISHU_BRIDGE_SOCK"] = self.config.sock_path
        env["FEISHU_BRIDGE_FAIL"] = "closed"
        # Make sure ~/.local/bin (cursor-agent) is on PATH.
        local_bin = os.path.expanduser("~/.local/bin")
        if local_bin not in env.get("PATH", ""):
            env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")
        return env

    # -- session bootstrap --------------------------------------------------
    def ensure_session(self, chat_id: str) -> Optional[str]:
        existing = self.sessions.get_cursor_chat(chat_id)
        if existing:
            return existing
        try:
            result = subprocess.run(
                self._agent_argv() + ["create-chat"],
                cwd=self.config.workspace,
                env=self._agent_env(chat_id),
                capture_output=True,
                text=True,
                timeout=60,
            )
        except Exception as exc:
            log.warning("create-chat failed: %s", exc)
            return None
        out = _strip_ansi((result.stdout or "").strip())
        if result.returncode != 0 or not out:
            log.warning("create-chat returncode=%s out=%r err=%r", result.returncode, out, result.stderr)
            return None
        cursor_chat_id = out.splitlines()[-1].strip()
        self.sessions.set_cursor_chat(chat_id, cursor_chat_id)
        log.info("created cursor chat %s for feishu chat %s", cursor_chat_id, chat_id)
        return cursor_chat_id

    def reset_session(self, chat_id: str) -> None:
        self.sessions.set_cursor_chat(chat_id, None)

    # -- run ----------------------------------------------------------------
    def build_cmd(self, chat_id: str, cursor_chat_id: Optional[str], prompt: str):
        cmd = self._agent_argv() + [
            "-p",
            "--output-format",
            "stream-json",
            "--force",
            "--trust",
            "--workspace",
            self.config.workspace,
        ]
        if cursor_chat_id:
            cmd += ["--resume", cursor_chat_id]
        model = self.sessions.get_model(chat_id) or self.config.cursor_model
        if model:
            cmd += ["--model", model]
        cmd += [prompt]
        return cmd

    def run(
        self,
        chat_id: str,
        prompt: str,
        post: Callable[[str], None],
        proc_sink: Callable[[Optional[subprocess.Popen]], None],
        post_image: Optional[Callable[[str], None]] = None,
    ) -> None:
        cursor_chat_id = self.ensure_session(chat_id)
        cmd = self.build_cmd(chat_id, cursor_chat_id, prompt)
        env = self._agent_env(chat_id)

        debug_path = self.log_dir / f"run_{chat_id}_{int(time.time())}.jsonl"
        debug = open(debug_path, "w", encoding="utf-8")

        try:
            process = subprocess.Popen(
                cmd,
                cwd=self.config.workspace,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                **proc.group_kwargs(),
            )
        except Exception as exc:
            post(f"❌ 启动 cursor-agent 失败: {exc}")
            debug.close()
            proc_sink(None)
            return

        proc_sink(process)
        # Drain stderr in the background (and capture for diagnostics).
        stderr_lines: list = []

        def _drain_stderr():
            for ln in process.stderr:  # type: ignore[union-attr]
                stderr_lines.append(ln)
                debug.write("STDERR " + ln)

        threading.Thread(target=_drain_stderr, daemon=True).start()

        state = _StreamState(post, self.config.post_tool_calls)
        try:
            for raw in process.stdout:  # type: ignore[union-attr]
                debug.write(raw if raw.endswith("\n") else raw + "\n")
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    state.handle(ev)
                except Exception:
                    log.exception("error handling stream event")
        finally:
            process.wait()
            state.flush_assistant()
            debug.close()
            proc_sink(None)

        if process.returncode not in (0, None) and not state.saw_result:
            err = _strip_ansi("".join(stderr_lines))[-1200:]
            post(f"⚠️ 运行结束（退出码 {process.returncode}）。\n{err}".strip())

        if post_image and getattr(self.config, "send_images", False):
            try:
                imgs = _resolve_images(state.image_tokens(), self.config.workspace, self.config.max_images)
                for img in imgs:
                    post_image(img)
            except Exception:
                log.exception("failed to send images")


class _StreamState:
    """Turns the cursor-agent stream-json into concise Feishu posts.

    Within a turn, ``assistant`` events arrive as *cumulative snapshots* of the
    message-so-far (and reset after a tool call). We therefore keep the longest
    snapshot of the current message and flush it once, instead of appending
    every snapshot (which would duplicate text).
    """

    def __init__(self, post: Callable[[str], None], post_tool_calls: bool):
        self.post = post
        self.post_tool_calls = post_tool_calls
        self._cur = ""  # text of the in-progress assistant message
        self._last_post = ""  # last assistant/result text posted (for dedup)
        self.posted_any = False
        self.saw_result = False
        self._all_text = []  # everything emitted (for image detection)

    def _emit(self, text: str):
        self.post(text)
        self._last_post = text
        self.posted_any = True
        self._all_text.append(text)

    def image_tokens(self):
        return _IMG_TOKEN.findall("\n".join(self._all_text))

    def _ingest_assistant(self, txt: str):
        if not txt:
            return
        if self._cur and (txt == self._cur or self._cur.startswith(txt)):
            return  # same or shorter snapshot of current message
        if not self._cur or txt.startswith(self._cur):
            self._cur = txt  # growth of current message
        else:
            self.flush_assistant()  # a genuinely new message started
            self._cur = txt

    def flush_assistant(self):
        text = (self._cur or "").strip()
        self._cur = ""
        if text:
            self._emit(text)

    def handle(self, ev: dict):
        etype = ev.get("type")
        if etype == "assistant":
            blocks = (ev.get("message", {}) or {}).get("content", []) or []
            txt = "".join(
                b.get("text", "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            self._ingest_assistant(txt)
        elif etype == "tool_call":
            if ev.get("subtype") == "started":
                summary = self._summarize_tool_call(ev.get("tool_call") or {})
                if summary:
                    self._all_text.append(summary)
                    if self.post_tool_calls:
                        self.flush_assistant()
                        self.post(summary)
            elif ev.get("subtype") == "completed":
                err = self._tool_error(ev.get("tool_call") or {})
                if err and self.post_tool_calls:
                    self.post(f"⚠️ {err}")
        elif etype == "result":
            self.saw_result = True
            self.flush_assistant()
            result_text = (ev.get("result") or "").strip()
            is_error = ev.get("is_error") or ev.get("subtype") == "error"
            if is_error and result_text:
                self._emit(f"❌ {result_text}")
            elif result_text and result_text != self._last_post:
                self._emit(result_text)
        elif etype == "error":
            msg = ev.get("message") or ev.get("error") or json.dumps(ev, ensure_ascii=False)
            self._emit(f"❌ {msg}")

    @staticmethod
    def _summarize_tool_call(tc: dict) -> Optional[str]:
        for key, val in tc.items():
            if not isinstance(val, dict):
                continue
            args = val.get("args", {}) or {}
            k = key.lower()
            if "terminal" in k or "shell" in k or "command" in k:
                cmd = args.get("command") or args.get("cmd") or ""
                return f"💻 运行: `{_clip(cmd, 200)}`"
            if "write" in k or "edit" in k or "create" in k:
                path = args.get("path") or args.get("file_path") or ""
                return f"✏️ 编辑: {path}"
            if "delete" in k or "remove" in k:
                path = args.get("path") or args.get("file_path") or ""
                return f"🗑️ 删除: {path}"
            if "mcp" in k:
                return f"🔌 MCP: {key}"
        return None

    @staticmethod
    def _tool_error(tc: dict) -> Optional[str]:
        for _key, val in tc.items():
            if not isinstance(val, dict):
                continue
            result = val.get("result")
            if not isinstance(result, dict):
                continue
            # Explicit failure/error envelope.
            fail = result.get("failure") or result.get("error")
            if fail:
                if isinstance(fail, dict):
                    msg = fail.get("error") or fail.get("stderr") or fail.get("message") or "tool failed"
                else:
                    msg = fail
                return _clip(str(msg), 300)
            # Success envelope with a non-zero exit code.
            succ = result.get("success")
            if isinstance(succ, dict):
                ec = succ.get("exitCode")
                if isinstance(ec, int) and ec != 0:
                    stderr = (succ.get("stderr") or "").strip()
                    return _clip(f"命令退出码 {ec}" + (f": {stderr}" if stderr else ""), 300)
        return None


def _clip(text: str, n: int) -> str:
    text = (text or "").replace("\n", " ")
    return text if len(text) <= n else text[:n] + "…"
