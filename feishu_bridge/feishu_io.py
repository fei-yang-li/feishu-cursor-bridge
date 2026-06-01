"""Thin wrapper around the lark OpenAPI client for sending/updating messages."""
from __future__ import annotations

import json
import logging
from typing import List, Optional

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    PatchMessageRequest,
    PatchMessageRequestBody,
)

log = logging.getLogger("feishu_bridge.feishu_io")


class FeishuIO:
    def __init__(self, app_id: str, app_secret: str, domain, max_msg_chars: int = 3500):
        self.client = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(domain)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self.max_msg_chars = max_msg_chars

    # -- low level ----------------------------------------------------------
    def _create(self, chat_id: str, msg_type: str, content: str) -> Optional[str]:
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type(msg_type)
            .content(content)
            .build()
        )
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(body)
            .build()
        )
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            log.error(
                "send message failed: code=%s msg=%s log_id=%s",
                resp.code,
                resp.msg,
                getattr(resp, "get_log_id", lambda: "?")(),
            )
            return None
        return resp.data.message_id

    # -- text ---------------------------------------------------------------
    def _chunks(self, text: str) -> List[str]:
        if not text:
            return [""]
        limit = self.max_msg_chars
        out: List[str] = []
        remaining = text
        while len(remaining) > limit:
            # Prefer to break on a newline within the last 20% of the window.
            window = remaining[:limit]
            cut = window.rfind("\n", int(limit * 0.6))
            if cut <= 0:
                cut = limit
            out.append(remaining[:cut])
            remaining = remaining[cut:]
        out.append(remaining)
        return out

    def send_text(self, chat_id: str, text: str) -> Optional[str]:
        last_id = None
        for chunk in self._chunks(text):
            last_id = self._create(chat_id, "text", json.dumps({"text": chunk}))
        return last_id

    # -- interactive cards --------------------------------------------------
    def send_card(self, chat_id: str, card: dict) -> Optional[str]:
        return self._create(chat_id, "interactive", json.dumps(card))

    def update_card(self, message_id: str, card: dict) -> bool:
        if not message_id:
            return False
        body = PatchMessageRequestBody.builder().content(json.dumps(card)).build()
        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(body)
            .build()
        )
        resp = self.client.im.v1.message.patch(req)
        if not resp.success():
            log.error("patch card failed: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    # -- images -------------------------------------------------------------
    def upload_image(self, path: str) -> Optional[str]:
        try:
            with open(path, "rb") as f:
                body = CreateImageRequestBody.builder().image_type("message").image(f).build()
                req = CreateImageRequest.builder().request_body(body).build()
                resp = self.client.im.v1.image.create(req)
        except Exception:
            log.exception("upload image failed: %s", path)
            return None
        if not resp.success():
            log.error("upload image failed: code=%s msg=%s path=%s", resp.code, resp.msg, path)
            return None
        return resp.data.image_key

    def send_image(self, chat_id: str, image_key: str) -> Optional[str]:
        return self._create(chat_id, "image", json.dumps({"image_key": image_key}))

    def send_image_file(self, chat_id: str, path: str) -> bool:
        key = self.upload_image(path)
        if not key:
            return False
        return self.send_image(chat_id, key) is not None
