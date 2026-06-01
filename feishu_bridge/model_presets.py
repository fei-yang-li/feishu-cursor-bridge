"""Curated, friendly model presets for the `/model` command.

Each entry: (alias, model_id, display_name). `/model <alias-or-id>` accepts a
short alias OR any raw model id; `/model_names` lists these presets.
Run `cursor-agent --list-models` (or `feishu-cursor models`) for the full set.
"""
from __future__ import annotations

from typing import List, Tuple

PRESETS: List[Tuple[str, str, str]] = [
    ("composer", "composer-2.5-fast", "Composer 2.5 Fast"),
    ("opus", "claude-opus-4-8-max", "Opus 4.8 1M Max"),
    ("opus-thinking", "claude-opus-4-8-thinking-max", "Opus 4.8 1M Max Thinking"),
    ("gpt", "gpt-5.5-extra-high", "GPT-5.5 1M Extra High"),
    ("sonnet", "claude-4.6-sonnet-medium", "Sonnet 4.6 1M Medium"),
    ("sonnet-thinking", "claude-4.6-sonnet-medium-thinking", "Sonnet 4.6 1M Thinking"),
    ("codex", "gpt-5.3-codex-high-fast", "Codex 5.3 High Fast"),
    ("auto", "auto", "Auto (服务端自动选)"),
]

_ALIAS = {alias: mid for alias, mid, _ in PRESETS}


def resolve(name: str) -> str:
    """Map a short alias to its model id; pass through any other value as a raw id."""
    if not name:
        return ""
    key = name.strip()
    return _ALIAS.get(key.lower(), key)


def display_for(model_id: str) -> str:
    for _alias, mid, disp in PRESETS:
        if mid == model_id:
            return disp
    return model_id or "(默认)"


def list_text(current: str = "") -> str:
    lines = ["🧠 可选模型（用 `/model <名称或ID>` 切换）：", ""]
    for alias, mid, disp in PRESETS:
        mark = " ←当前" if current and (current == mid or current == alias) else ""
        lines.append(f"• `{alias}` → {disp}{mark}\n   `{mid}`")
    lines.append("")
    lines.append("也可直接用任意完整模型 ID；完整列表见 `cursor-agent --list-models`。")
    return "\n".join(lines)
