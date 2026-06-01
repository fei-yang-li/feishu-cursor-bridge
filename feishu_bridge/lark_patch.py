"""Runtime patch for a known lark-oapi bug.

In lark-oapi (observed through 1.6.7), the long-connection WebSocket client
silently drops ``CARD`` frames in ``Client._handle_data_frame`` -- it hits an
``elif message_type == MessageType.CARD: return`` branch. As a result,
``register_p2_card_action_trigger`` callbacks (i.e. interactive card button
clicks) NEVER fire when receiving events over a long connection.

Upstream issue: larksuite/oapi-sdk-python#126.

This module reinstalls a corrected ``_handle_data_frame`` that dispatches CARD
frames through the same event handler path as EVENT frames, then writes the
response frame back to the platform. We patch in-memory only (no edits to the
installed package). Safe to call multiple times.
"""
from __future__ import annotations

import logging

log = logging.getLogger("feishu_bridge.lark_patch")

_PATCHED = False


def apply_patch() -> bool:
    """Patch lark's WS client so CARD frames are dispatched. Returns True if a
    patch was installed (or already active), False if it couldn't be applied."""
    global _PATCHED
    if _PATCHED:
        return True

    try:
        import http
        import base64
        import time

        from lark_oapi.ws import client as wsmod
    except Exception as exc:  # pragma: no cover - import guard
        log.warning("lark ws client not importable, skipping patch: %s", exc)
        return False

    Client = wsmod.Client
    MessageType = wsmod.MessageType
    Frame = wsmod.Frame  # noqa: F841 (kept for parity / debugging)
    Response = wsmod.Response
    JSON = wsmod.JSON
    UTF_8 = wsmod.UTF_8
    _get_by_key = wsmod._get_by_key
    HEADER_MESSAGE_ID = wsmod.HEADER_MESSAGE_ID
    HEADER_TRACE_ID = wsmod.HEADER_TRACE_ID
    HEADER_SUM = wsmod.HEADER_SUM
    HEADER_SEQ = wsmod.HEADER_SEQ
    HEADER_TYPE = wsmod.HEADER_TYPE
    HEADER_BIZ_RT = wsmod.HEADER_BIZ_RT
    module_logger = wsmod.logger

    async def _handle_data_frame(self, frame):  # type: ignore[no-untyped-def]
        hs = frame.headers
        msg_id = _get_by_key(hs, HEADER_MESSAGE_ID)
        trace_id = _get_by_key(hs, HEADER_TRACE_ID)
        sum_ = _get_by_key(hs, HEADER_SUM)
        seq = _get_by_key(hs, HEADER_SEQ)
        type_ = _get_by_key(hs, HEADER_TYPE)

        pl = frame.payload
        if int(sum_) > 1:
            pl = self._combine(msg_id, int(sum_), int(seq), pl)
            if pl is None:
                return

        message_type = MessageType(type_)
        module_logger.debug(
            self._fmt_log(
                "receive message, message_type: {}, message_id: {}, trace_id: {}, payload: {}",
                message_type.value,
                msg_id,
                trace_id,
                pl.decode(UTF_8),
            )
        )

        resp = Response(code=http.HTTPStatus.OK)
        try:
            start = int(round(time.time() * 1000))
            # PATCH: dispatch BOTH EVENT and CARD frames. The dispatcher routes
            # card.action.trigger payloads to register_p2_card_action_trigger.
            if message_type == MessageType.CARD:
                log.info("received CARD frame over WS (card.action.trigger / button tap)")
            if message_type in (MessageType.EVENT, MessageType.CARD):
                result = self._event_handler._do_without_validation(pl)
            else:
                return
            end = int(round(time.time() * 1000))
            header = hs.add()
            header.key = HEADER_BIZ_RT
            header.value = str(end - start)
            if result is not None:
                resp.data = base64.b64encode(JSON.marshal(result).encode(UTF_8))
        except Exception as e:
            module_logger.error(
                self._fmt_log(
                    "handle message failed, message_type: {}, message_id: {}, trace_id: {}, err: {}",
                    message_type.value,
                    msg_id,
                    trace_id,
                    e,
                )
            )
            resp = Response(code=http.HTTPStatus.INTERNAL_SERVER_ERROR)

        frame.payload = JSON.marshal(resp).encode(UTF_8)
        await self._write_message(frame.SerializeToString())

    Client._handle_data_frame = _handle_data_frame

    # --- Fix 2: stabilize the long connection --------------------------------
    # Feishu frontier servers use application-level ping/pong (lark's own
    # _ping_loop + server CONTROL ping frames). The websockets library's default
    # protocol-level keepalive (ping_interval=20s, ping_timeout=20s) intermittently
    # false-times-out on this transport and tears down an otherwise-healthy idle
    # connection every few minutes ("keepalive ping timeout; sent 1011"). Disable
    # the websockets-level keepalive so liveness is governed by the app layer;
    # the recv loop + app-ping failures still trigger auto-reconnect if the socket
    # is genuinely dead.
    try:
        _orig_kwargs = wsmod._ws_connect_kwargs

        def _ws_connect_kwargs_patched():
            kw = dict(_orig_kwargs())
            kw["ping_interval"] = None
            return kw

        wsmod._ws_connect_kwargs = _ws_connect_kwargs_patched
        log.info("Disabled websockets-level keepalive (rely on lark app-level ping).")
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("could not patch ws keepalive (non-fatal): %s", exc)

    _PATCHED = True
    log.info("Applied lark CARD-frame patch (card.action.trigger now delivered over WS).")
    return True
