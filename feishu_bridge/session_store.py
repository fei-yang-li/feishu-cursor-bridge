"""Persistent, thread-safe session state.

Maps each Feishu chat to a cursor-agent chat id and per-chat settings
(permission mode, model). Also remembers the "trust on first use" locked
operator when no explicit allowlist is configured.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Dict, Optional


class SessionStore:
    def __init__(self, state_dir: str, default_mode: str = "smart"):
        self.path = Path(state_dir) / "sessions.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.default_mode = default_mode
        self._lock = threading.RLock()
        self._data: Dict = {"chats": {}, "locked_open_id": None}
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
                self._data.setdefault("chats", {})
                self._data.setdefault("locked_open_id", None)
            except Exception:
                pass

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def _chat(self, chat_id: str) -> Dict:
        return self._data["chats"].setdefault(
            chat_id, {"cursor_chat_id": None, "mode": self.default_mode, "model": ""}
        )

    # -- access control -----------------------------------------------------
    def locked_open_id(self) -> Optional[str]:
        with self._lock:
            return self._data.get("locked_open_id")

    def lock_open_id(self, open_id: str) -> None:
        with self._lock:
            self._data["locked_open_id"] = open_id
            self._save()

    # -- cursor session -----------------------------------------------------
    def get_cursor_chat(self, chat_id: str) -> Optional[str]:
        with self._lock:
            return self._chat(chat_id).get("cursor_chat_id")

    def set_cursor_chat(self, chat_id: str, cursor_chat_id: Optional[str]) -> None:
        with self._lock:
            self._chat(chat_id)["cursor_chat_id"] = cursor_chat_id
            self._save()

    # -- per-chat settings --------------------------------------------------
    def get_mode(self, chat_id: str) -> str:
        with self._lock:
            return self._chat(chat_id).get("mode", self.default_mode)

    def set_mode(self, chat_id: str, mode: str) -> None:
        with self._lock:
            self._chat(chat_id)["mode"] = mode
            self._save()

    def get_model(self, chat_id: str) -> str:
        with self._lock:
            return self._chat(chat_id).get("model", "")

    def set_model(self, chat_id: str, model: str) -> None:
        with self._lock:
            self._chat(chat_id)["model"] = model
            self._save()
