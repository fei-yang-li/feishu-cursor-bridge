"""Configuration + path resolution for the Feishu <-> Cursor bridge.

Portable layout (for `feishu-cursor` deployed on any machine):

    $FEISHU_CURSOR_HOME            (default: ~/.feishu_cursor_bridge)
      ├── config.env               main configuration (written by `init`)
      ├── state/sessions.json      per-chat session + settings
      ├── logs/bridge.out          daemon log
      └── run/supervisor.pid       daemon pidfile

Backward compatible: if a legacy `feishu_bridge/.env` (next to this package)
exists and no home config is present, it is used and state stays under the
package's `.state/` dir, so an existing dev deployment keeps working as-is.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from . import ipc

PACKAGE_DIR = Path(__file__).resolve().parent
LEGACY_ENV = PACKAGE_DIR / ".env"
LEGACY_STATE = PACKAGE_DIR / ".state"


def home_dir() -> Path:
    """Per-user data/config directory for the bridge."""
    env = os.environ.get("FEISHU_CURSOR_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".feishu_cursor_bridge"


def config_file() -> Path:
    return home_dir() / "config.env"


def resolve_env_file(explicit: Optional[str] = None) -> Optional[Path]:
    """Pick which .env-style config file to load, by priority."""
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_override = os.environ.get("FEISHU_CURSOR_ENV")
    if env_override:
        candidates.append(Path(env_override).expanduser())
    candidates.append(config_file())
    candidates.append(LEGACY_ENV)
    for c in candidates:
        if c and c.exists():
            return c
    return None


def _load_dotenv(env_file: Optional[Path]) -> Optional[Path]:
    if not env_file or not env_file.exists():
        return None
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(env_file)
    except Exception:
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))
    return env_file


def _csv(value: str) -> List[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _bool(value: str, default: bool = False) -> bool:
    if value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


@dataclass
class Config:
    app_id: str
    app_secret: str
    domain: str
    cursor_api_key: str
    cursor_model: str
    allowed_open_ids: List[str] = field(default_factory=list)
    allowed_chat_ids: List[str] = field(default_factory=list)
    workspace: str = ""
    default_perm_mode: str = "smart"
    approval_timeout: int = 1800
    approval_timeout_decision: str = "deny"
    post_tool_calls: bool = True
    max_msg_chars: int = 3500
    send_images: bool = True
    max_images: int = 9
    sock_path: str = ""
    state_dir: str = ""
    home: str = ""
    env_file: str = ""

    @property
    def lark_domain(self):
        import lark_oapi as lark

        return lark.LARK_DOMAIN if self.domain.lower() == "lark" else lark.FEISHU_DOMAIN

    @property
    def log_dir(self) -> str:
        return str(Path(self.state_dir) / "logs")

    def validate(self) -> List[str]:
        problems = []
        if not self.app_id or self.app_id.startswith("cli_xxx"):
            problems.append("LARK_APP_ID is not set")
        if not self.app_secret or self.app_secret.startswith("xxx"):
            problems.append("LARK_APP_SECRET is not set")
        if not self.cursor_api_key or self.cursor_api_key.startswith(("cursor_xxx", "crsr_xxx")):
            problems.append("CURSOR_API_KEY is not set")
        if self.default_perm_mode not in {"smart", "ask", "yolo"}:
            problems.append(f"DEFAULT_PERM_MODE invalid: {self.default_perm_mode}")
        if not self.workspace or not Path(self.workspace).is_dir():
            problems.append(f"BRIDGE_WORKSPACE is not a directory: {self.workspace}")
        return problems


def load_config(env_file: Optional[str] = None) -> Config:
    used = _load_dotenv(resolve_env_file(env_file))
    legacy = used is not None and Path(used).resolve() == LEGACY_ENV.resolve()

    home = home_dir()
    if legacy and not os.environ.get("BRIDGE_STATE_DIR"):
        default_state = str(LEGACY_STATE)
    else:
        default_state = str(home / "state")
    state_dir = os.environ.get("BRIDGE_STATE_DIR", default_state)

    # IPC endpoint for the approval broker <-> hook channel. On POSIX this is a
    # Unix-domain-socket path; on Windows it is a ``tcp://host:port`` string
    # (resolved to a real port at broker start). See ``ipc.py``.
    default_sock = ipc.default_endpoint()

    workspace = os.environ.get("BRIDGE_WORKSPACE", "").strip() or os.getcwd()

    return Config(
        app_id=os.environ.get("LARK_APP_ID", "").strip(),
        app_secret=os.environ.get("LARK_APP_SECRET", "").strip(),
        domain=os.environ.get("LARK_DOMAIN", "feishu").strip(),
        cursor_api_key=os.environ.get("CURSOR_API_KEY", "").strip(),
        cursor_model=os.environ.get("CURSOR_MODEL", "").strip(),
        allowed_open_ids=_csv(os.environ.get("ALLOWED_OPEN_IDS", "")),
        allowed_chat_ids=_csv(os.environ.get("ALLOWED_CHAT_IDS", "")),
        workspace=workspace,
        default_perm_mode=os.environ.get("DEFAULT_PERM_MODE", "smart").strip().lower(),
        approval_timeout=int(os.environ.get("APPROVAL_TIMEOUT", "1800") or "1800"),
        approval_timeout_decision=os.environ.get("APPROVAL_TIMEOUT_DECISION", "deny").strip().lower(),
        post_tool_calls=_bool(os.environ.get("POST_TOOL_CALLS", "true"), True),
        max_msg_chars=int(os.environ.get("MAX_MSG_CHARS", "3500") or "3500"),
        send_images=_bool(os.environ.get("SEND_IMAGES", "true"), True),
        max_images=int(os.environ.get("MAX_IMAGES", "9") or "9"),
        sock_path=os.environ.get("BRIDGE_SOCK", default_sock).strip() or default_sock,
        state_dir=state_dir,
        home=str(home),
        env_file=str(used) if used else "",
    )
