"""Interactive Feishu card builders (card JSON v1 schema).

Button ``value`` payloads are echoed back in ``card.action.trigger`` events
(``data.event.action.value``), which is how we correlate a tap to a pending
approval token.
"""
from __future__ import annotations

from typing import Optional


def _truncate(text: str, limit: int = 1500) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n… (truncated)"


def _code_block(text: str) -> str:
    # lark_md renders fenced code blocks.
    return "```\n" + _truncate(text) + "\n```"


def approval_card(
    token: str,
    kind: str,
    detail: str,
    cwd: Optional[str] = None,
    agent_reason: Optional[str] = None,
) -> dict:
    """Approval request with Allow / Deny / Allow-all-this-session buttons."""
    elements = [
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**操作类型 / Action:** {kind}"},
        },
        {"tag": "div", "text": {"tag": "lark_md", "content": _code_block(detail)}},
    ]
    if cwd:
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "lark_md", "content": f"📁 `{cwd}`"}],
            }
        )
    if agent_reason:
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "lark_md", "content": f"💬 {_truncate(agent_reason, 300)}"}],
            }
        )
    elements.append({"tag": "hr"})
    elements.append(
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✅ 允许 Allow"},
                    "type": "primary",
                    "value": {"token": token, "decision": "allow"},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "⛔ 拒绝 Deny"},
                    "type": "danger",
                    "value": {"token": token, "decision": "deny"},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "⚡ 本会话全允许"},
                    "type": "default",
                    "value": {"token": token, "decision": "allow_yolo"},
                },
            ],
        }
    )
    elements.append(
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "lark_md",
                    "content": "也可直接回复 `yes`/`no` 进行确认。",
                }
            ],
        }
    )
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": "🔐 审批请求 · Approval needed"},
        },
        "elements": elements,
    }


def decided_card(kind: str, detail: str, decision: str, by: str = "") -> dict:
    """Replacement card shown after a decision is made (buttons removed)."""
    mapping = {
        "allow": ("green", "✅ 已允许 · Allowed"),
        "allow_yolo": ("green", "⚡ 已允许（本会话全允许）"),
        "deny": ("red", "⛔ 已拒绝 · Denied"),
        "timeout": ("grey", "⏱️ 审批超时"),
    }
    template, title = mapping.get(decision, ("grey", "已处理"))
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": f"**操作类型:** {kind}"}},
        {"tag": "div", "text": {"tag": "lark_md", "content": _code_block(detail)}},
    ]
    if by:
        elements.append(
            {"tag": "note", "elements": [{"tag": "lark_md", "content": f"由 {by} 处理"}]}
        )
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": template, "title": {"tag": "plain_text", "content": title}},
        "elements": elements,
    }


def help_card() -> dict:
    content = (
        "**可用指令 / Commands**\n"
        "• 直接发送需求文字 → 交给 Cursor agent 执行\n"
        "• `/new` 开启新会话（清空上下文）\n"
        "• `/stop` 中断当前运行\n"
        "• `/status` 查看会话与权限模式\n"
        "• `/mode smart|ask|yolo` 设置审批模式\n"
        "• `/model <名称|ID>` 切换模型（如 `/model opus`）\n"
        "• `/model_names` 查看所有可选模型\n"
        "• `/help` 显示本帮助\n\n"
        "**审批 / Approvals**\n"
        "遇到风险操作会弹出审批卡片，点 `允许`/`拒绝`，或回复 `yes`/`no`。"
    )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": "🤖 Feishu ↔ Cursor Bridge"},
        },
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
    }
