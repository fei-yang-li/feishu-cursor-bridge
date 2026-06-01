"""Main entry point: Feishu long-connection bridge to a headless cursor-agent.

Run with:  python -m feishu_bridge
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Optional

import lark_oapi as lark

from . import cards, lark_patch, model_presets, proc
from .agent_runner import AgentRunner
from .approval import ApprovalBroker
from .config import load_config
from .feishu_io import FeishuIO
from .session_store import SessionStore

log = logging.getLogger("feishu_bridge")

YES = {"y", "yes", "ok", "好", "可以", "同意", "允许", "approve", "allow", "👍"}
NO = {"n", "no", "不", "否", "拒绝", "deny", "reject", "👎"}
MENTION = re.compile(r"@_(user|all)_\w+\s*")


class ChatWorker:
    """Serializes agent runs for one Feishu chat (keeps multi-turn context)."""

    def __init__(self, chat_id: str, bridge: "Bridge"):
        self.chat_id = chat_id
        self.bridge = bridge
        self.queue: "queue.Queue[str]" = queue.Queue()
        self._proc = None
        self._proc_lock = threading.Lock()
        self._running = False
        self.thread = threading.Thread(target=self._loop, name=f"chat-{chat_id}", daemon=True)
        self.thread.start()

    def busy(self) -> bool:
        return self._running or not self.queue.empty()

    def submit(self, prompt: str) -> None:
        self.queue.put(prompt)

    def _set_proc(self, proc) -> None:
        with self._proc_lock:
            self._proc = proc

    def cancel(self) -> bool:
        with self._proc_lock:
            process = self._proc
        if process and process.poll() is None:
            try:
                return proc.terminate_process(process)
            except Exception:
                log.exception("failed to terminate agent process")
        return False

    def _loop(self):
        while True:
            prompt = self.queue.get()
            self._running = True
            try:
                self.bridge.run_prompt(self.chat_id, prompt, self._set_proc)
            except Exception:
                log.exception("agent run failed")
                self.bridge.feishu.send_text(self.chat_id, "❌ 运行出错，请查看服务端日志。")
            finally:
                self._running = False
                self.queue.task_done()


class Bridge:
    def __init__(self, config, feishu: FeishuIO, sessions: SessionStore, broker: ApprovalBroker, runner: AgentRunner):
        self.config = config
        self.feishu = feishu
        self.sessions = sessions
        self.broker = broker
        self.runner = runner
        self.workers: Dict[str, ChatWorker] = {}
        self.executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ws")
        self._seen: "OrderedDict[str, bool]" = OrderedDict()
        self._seen_lock = threading.Lock()

    # -- helpers ------------------------------------------------------------
    def _worker(self, chat_id: str) -> ChatWorker:
        w = self.workers.get(chat_id)
        if w is None:
            w = ChatWorker(chat_id, self)
            self.workers[chat_id] = w
        return w

    def _authorized(self, open_id: Optional[str], chat_id: Optional[str]) -> bool:
        if self.config.allowed_open_ids:
            if open_id not in self.config.allowed_open_ids:
                return False
        else:
            locked = self.sessions.locked_open_id()
            if locked is None and open_id:
                self.sessions.lock_open_id(open_id)
                locked = open_id
                log.info("locked bridge to first user open_id=%s", open_id)
            if open_id != locked:
                return False
        if self.config.allowed_chat_ids and chat_id and chat_id not in self.config.allowed_chat_ids:
            return False
        return True

    def _dedup(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._seen_lock:
            if message_id in self._seen:
                return True
            self._seen[message_id] = True
            while len(self._seen) > 512:
                self._seen.popitem(last=False)
        return False

    def run_prompt(self, chat_id: str, prompt: str, set_proc) -> None:
        def post(text: str):
            self.feishu.send_text(chat_id, text)

        def post_image(path: str):
            self.feishu.send_image_file(chat_id, path)

        self.runner.run(chat_id, prompt, post, set_proc, post_image=post_image)
        self.feishu.send_text(chat_id, "✅ 本轮完成")

    # -- lark event handlers (called on the WS thread; keep them quick) -----
    def on_message(self, data) -> None:
        try:
            ev = data.event
            msg = ev.message
            chat_id = msg.chat_id
            message_id = msg.message_id
            mtype = msg.message_type
            open_id = ev.sender.sender_id.open_id if ev.sender and ev.sender.sender_id else None
        except Exception:
            log.exception("malformed message event")
            return
        if self._dedup(message_id):
            return
        self.executor.submit(self._process_message, chat_id, open_id, mtype, msg.content)

    def _process_message(self, chat_id, open_id, mtype, content_raw):
        if not self._authorized(open_id, chat_id):
            log.warning("unauthorized message from open_id=%s chat=%s", open_id, chat_id)
            return
        if mtype != "text":
            self.feishu.send_text(chat_id, "目前只支持纯文本消息。请直接输入需求文字。")
            return
        try:
            text = (json.loads(content_raw or "{}").get("text") or "").strip()
        except Exception:
            text = ""
        text = MENTION.sub("", text).strip()
        if not text:
            return

        # 1) Pending approval in this chat takes priority.
        if self.broker.has_pending(chat_id):
            low = text.lower()
            if low in YES:
                self.broker.resolve_chat(chat_id, "allow", _short(open_id))
                return
            if low in NO:
                self.broker.resolve_chat(chat_id, "deny", _short(open_id))
                return
            if low in ("/stop", "/cancel"):
                self._cmd_stop(chat_id)
                self.broker.resolve_chat(chat_id, "deny", _short(open_id))
                return
            self.feishu.send_text(chat_id, "⏳ 有一个操作待审批，请回复 yes/no，或点击卡片按钮。")
            return

        # 2) Slash commands.
        if text.startswith("/"):
            self._handle_command(chat_id, text)
            return

        # 3) Otherwise treat as a prompt for the agent.
        worker = self._worker(chat_id)
        if worker.busy():
            self.feishu.send_text(chat_id, "🟡 正在执行中，已加入队列，将在当前任务后处理。")
        else:
            self.feishu.send_text(chat_id, "🟢 收到，开始处理…")
        worker.submit(text)

    def on_message_read(self, data) -> None:
        # Read receipts (im.message.message_read_v1): intentionally ignored.
        # Registered only so the dispatcher doesn't log "processor not found".
        return None

    def on_card(self, data):
        try:
            action = data.event.action
            value = action.value or {}
            token = value.get("token")
            decision = value.get("decision")
            operator = data.event.operator
            open_id = operator.open_id if operator else None
            chat_id = data.event.context.open_chat_id if data.event.context else None
        except Exception:
            log.exception("malformed card action")
            return _card_toast("处理失败", "error")
        log.info(
            "card action received: token=%s decision=%s open_id=%s chat=%s value=%s",
            token, decision, open_id, chat_id, value,
        )
        if not (token and decision):
            return _card_toast("无效操作", "warning")
        if not self._authorized(open_id, chat_id):
            return _card_toast("无权限操作", "error")
        # card.action.trigger handlers must respond quickly; resolve off-thread.
        self.executor.submit(self.broker.resolve, token, decision, _short(open_id))
        labels = {"allow": "已允许 ✅", "deny": "已拒绝 ⛔", "allow_yolo": "本会话全允许 ⚡"}
        return _card_toast(labels.get(decision, "已处理"), "error" if decision == "deny" else "success")

    # -- commands -----------------------------------------------------------
    def _handle_command(self, chat_id: str, text: str):
        parts = text.split()
        cmd = parts[0].lower()
        arg = parts[1].strip().lower() if len(parts) > 1 else ""
        if cmd in ("/help", "/?"):
            self.feishu.send_card(chat_id, cards.help_card())
        elif cmd == "/new":
            self.runner.reset_session(chat_id)
            self.feishu.send_text(chat_id, "🆕 新会话已开启（上下文已清空）。")
        elif cmd in ("/stop", "/cancel"):
            self._cmd_stop(chat_id)
        elif cmd == "/status":
            self.feishu.send_text(chat_id, self._status_text(chat_id))
        elif cmd == "/mode":
            if arg in ("smart", "ask", "yolo"):
                self.sessions.set_mode(chat_id, arg)
                self.feishu.send_text(chat_id, f"✅ 审批模式已设为 `{arg}`。")
            else:
                self.feishu.send_text(chat_id, "用法: /mode smart|ask|yolo")
        elif cmd in ("/yolo", "/smart", "/ask"):
            mode = cmd[1:]
            self.sessions.set_mode(chat_id, mode)
            self.feishu.send_text(chat_id, f"✅ 审批模式已设为 `{mode}`。")
        elif cmd in ("/model_names", "/models", "/model_name"):
            cur = self.sessions.get_model(chat_id) or self.config.cursor_model
            self.feishu.send_text(chat_id, model_presets.list_text(cur))
        elif cmd == "/model":
            if len(parts) > 1:
                model_id = model_presets.resolve(parts[1])
                self.sessions.set_model(chat_id, model_id)
                self.feishu.send_text(
                    chat_id,
                    f"✅ 模型已设为 {model_presets.display_for(model_id)}（`{model_id}`）。",
                )
            else:
                cur = self.sessions.get_model(chat_id) or self.config.cursor_model
                self.feishu.send_text(
                    chat_id,
                    f"当前模型：{model_presets.display_for(cur)}。\n"
                    "发送 /model_names 查看可选，或 /model <名称|ID> 设置。",
                )
        else:
            self.feishu.send_text(chat_id, "未知指令。发送 /help 查看可用指令。")

    def _cmd_stop(self, chat_id: str):
        worker = self.workers.get(chat_id)
        if worker and worker.cancel():
            self.feishu.send_text(chat_id, "🛑 已发送中断信号。")
        else:
            self.feishu.send_text(chat_id, "当前没有正在运行的任务。")

    def _status_text(self, chat_id: str) -> str:
        mode = self.sessions.get_mode(chat_id)
        model = self.sessions.get_model(chat_id) or self.config.cursor_model or "(默认)"
        cursor_chat = self.sessions.get_cursor_chat(chat_id) or "(未创建)"
        worker = self.workers.get(chat_id)
        busy = "是" if (worker and worker.busy()) else "否"
        return (
            "📊 当前状态\n"
            f"• 审批模式: {mode}\n"
            f"• 模型: {model}\n"
            f"• Cursor 会话: {cursor_chat}\n"
            f"• 正在运行: {busy}\n"
            f"• 工作目录: {self.config.workspace}"
        )


def _short(open_id: Optional[str]) -> str:
    if not open_id:
        return "用户"
    return open_id[-6:]


def _card_toast(content: str, toast_type: str = "info"):
    """Build a card.action.trigger response that shows a toast. Returning a
    proper response (instead of None) is required, otherwise the Feishu client
    reports an error on the tapped button."""
    from lark_oapi.event.callback.model.p2_card_action_trigger import (
        P2CardActionTriggerResponse,
    )

    return P2CardActionTriggerResponse({"toast": {"type": toast_type, "content": content}})


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config()
    problems = config.validate()
    if problems:
        print("配置不完整，请检查 feishu_bridge/.env：")
        for p in problems:
            print("  - " + p)
        raise SystemExit(1)

    lark_patch.apply_patch()

    feishu = FeishuIO(config.app_id, config.app_secret, config.lark_domain, config.max_msg_chars)
    sessions = SessionStore(config.state_dir, config.default_perm_mode)
    broker = ApprovalBroker(config.sock_path, feishu, sessions, config)
    broker.start()
    # The broker may resolve an ephemeral endpoint (e.g. a real TCP port on
    # Windows). Advertise the concrete endpoint to the hook via the runner.
    config.sock_path = broker.endpoint
    runner = AgentRunner(config, sessions)
    bridge = Bridge(config, feishu, sessions, broker, runner)

    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(bridge.on_message)
        .register_p2_card_action_trigger(bridge.on_card)
        .register_p2_im_message_message_read_v1(bridge.on_message_read)
        .build()
    )
    ws = lark.ws.Client(
        config.app_id,
        config.app_secret,
        event_handler=handler,
        domain=config.lark_domain,
        log_level=lark.LogLevel.INFO,
    )

    log.info("workspace=%s perm_mode=%s sock=%s", config.workspace, config.default_perm_mode, config.sock_path)
    log.info("starting Feishu long connection… (Ctrl+C to stop)")
    try:
        ws.start()
    except KeyboardInterrupt:
        pass
    finally:
        broker.stop()
        log.info("bridge stopped.")


if __name__ == "__main__":
    main()
