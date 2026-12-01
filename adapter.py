"""Hermes gateway adapter: Huginn long polling in, Bot API messages out."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from uuid import UUID

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import extra_or_secret, get_scoped_secret, seed_extra_from_env
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from .client import HuginnAPIError, HuginnClient, validate_url

logger = logging.getLogger(__name__)
MAX_MESSAGE_LENGTH = 16000


def _settings(config) -> tuple[str, str, int, float]:
    extra = getattr(config, "extra", None) or {}
    url = validate_url(extra_or_secret(extra, "base_url", "HUGINN_BOT_API_URL"))
    token = extra_or_secret(extra, "token", "HUGINN_BOT_API_TOKEN")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("HUGINN_BOT_API_TOKEN is required")
    poll = int(extra_or_secret(extra, "poll_timeout", "HUGINN_POLL_TIMEOUT", 25))
    timeout = float(extra_or_secret(extra, "request_timeout", "HUGINN_REQUEST_TIMEOUT", 10))
    if not 1 <= poll <= 30:
        raise ValueError("HUGINN_POLL_TIMEOUT must be between 1 and 30 seconds")
    if not 1 <= timeout <= 120:
        raise ValueError("HUGINN_REQUEST_TIMEOUT must be between 1 and 120 seconds")
    return url, token.strip(), poll, timeout


def validate_config(config) -> bool:
    try:
        _settings(config)
        return True
    except (TypeError, ValueError, OverflowError):
        return False


def _env_enablement() -> dict | None:
    if not all(get_scoped_secret(name, "") for name in ("HUGINN_BOT_API_URL", "HUGINN_BOT_API_TOKEN")):
        return None
    return seed_extra_from_env(
        (("HUGINN_BOT_API_URL", "base_url", None), ("HUGINN_BOT_API_TOKEN", "token", None),
         ("HUGINN_POLL_TIMEOUT", "poll_timeout", None), ("HUGINN_REQUEST_TIMEOUT", "request_timeout", None)),
        home_env="HUGINN_HOME_CHANNEL",
    )


def _chat_type(chat_id: str, sender: str) -> str | None:
    # Core emits group UUIDs and full login:signature keys for direct messages.
    # Never authorize a DM using the display login alone.
    if ":" in chat_id:
        login, signature = chat_id.split(":", 1)
        return "dm" if login == sender and signature else None
    try:
        UUID(chat_id)
        return "group"
    except ValueError:
        return None


def _parse_target_ref(ref: str) -> tuple[str, None] | None:
    ref = ref.strip()
    if ":" in ref:
        login, signature = ref.split(":", 1)
        return (ref, None) if login and signature else None
    try:
        UUID(ref)
        return ref, None
    except ValueError:
        return None


class HuginnAdapter(BasePlatformAdapter):
    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    serial_receive_loop = True

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("huginn"))
        self._url, self._token, self._poll_timeout, self._request_timeout = _settings(config)
        self._client: HuginnClient | None = None
        self._username = ""
        self._poll_task: asyncio.Task | None = None
        self._worker_task: asyncio.Task | None = None
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    def _make_client(self) -> HuginnClient:
        return HuginnClient(self._url, self._token, self._request_timeout)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._running:
            return True
        await self.disconnect()
        self._client = self._make_client()
        try:
            me = await self._client.get_me()
            self._username = me["username"]
            identity = me.get("peer_id") or me.get("id") or self._url
            if not self._acquire_platform_lock("huginn", identity, "Huginn Bot API event consumer"):
                await self._client.close()
                self._client = None
                return False
            self._mark_connected()
            self._wire_plugin_handlers(None)
            self._worker_task = asyncio.create_task(self._work(), name="huginn-messages")
            self._poll_task = asyncio.create_task(self._poll(), name="huginn-poll")
            return True
        except HuginnAPIError as exc:
            await self.disconnect()
            self._set_fatal_error("huginn_connect", str(exc), retryable=exc.status_code not in {401, 403, 404})
            logger.error("Huginn connection failed: %s", exc)
            return False
        except BaseException:
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        self._mark_disconnected()
        tasks = [t for t in (self._poll_task, self._worker_task) if t and t is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._poll_task = self._worker_task = None
        await self.cancel_background_tasks()
        if self._client:
            await self._client.close()
            self._client = None
        self._release_platform_lock()

    async def _poll(self) -> None:
        delay = 1
        while self._running:
            try:
                event = await self._client.get_update(self._poll_timeout)
                delay = 1
                if event is not None:
                    await self._queue.put(event)
            except HuginnAPIError as exc:
                if exc.status_code in {401, 403, 404}:
                    self._set_fatal_error("huginn_poll", str(exc), retryable=False)
                    await self.disconnect()
                    await self._notify_fatal_error()
                    return
                logger.warning("Huginn polling failed; retrying in %s seconds: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _work(self) -> None:
        while self._running:
            event = await self._queue.get()
            try:
                await self._receive(event)
            except Exception:
                # The Bot API queue has no ack/replay operation; keep other chats alive.
                logger.exception("Huginn message processing failed")
            finally:
                self._queue.task_done()

    async def _receive(self, event: dict) -> None:
        if event.get("type") != "message" or not isinstance(event.get("data"), dict):
            return
        data = event["data"]
        sender, chat_id, text = data.get("from"), data.get("chat_id"), data.get("text")
        if not all(isinstance(value, str) and value for value in (sender, chat_id)):
            return
        if sender == self._username or data.get("send_error"):
            return
        chat_type = _chat_type(chat_id, sender)
        if chat_type is None or not isinstance(text, str):
            return
        if data.get("files"):
            # file_path belongs to the API host, never to the Hermes filesystem.
            text = (text + "\n\n[Вложение Huginn: содержимое недоступно через Bot API.]").strip()
        if not text.strip():
            return
        msg_id = data.get("msg_id")
        if not isinstance(msg_id, str) or not msg_id:
            return
        key = (chat_id, msg_id)
        if key in self._seen:
            return
        user_id = chat_id if chat_type == "dm" else sender
        source = self.build_source(
            chat_id=chat_id, chat_type=chat_type,
            chat_name=chat_id if chat_type == "group" else sender,
            user_id=user_id, user_name=sender, message_id=msg_id,
        )
        timestamp = datetime.now(timezone.utc)
        raw_timestamp = data.get("timestamp")
        if isinstance(raw_timestamp, str):
            with contextlib.suppress(ValueError):
                timestamp = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00"))
        message = MessageEvent(
            text=text, message_type=MessageType.TEXT, source=source,
            user_id=user_id, user_name=sender, message_id=msg_id, timestamp=timestamp,
        )
        # Core owns authorization, command handling, sessions and agent execution.
        await self.handle_message(message)
        self._seen[key] = None
        if len(self._seen) > 2048:
            self._seen.popitem(last=False)

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Huginn is not connected")
        if not content:
            return SendResult(success=False, error="Message text is empty")
        accepted = 0
        try:
            for offset in range(0, len(content), MAX_MESSAGE_LENGTH):
                await self._client.send_text(chat_id, content[offset:offset + MAX_MESSAGE_LENGTH])
                accepted += 1
            # Bot API does not return a message ID. Do not invent one for edits/receipts.
            return SendResult(success=True, raw_response={"status": "ok", "accepted_chunks": accepted})
        except (HuginnAPIError, ValueError) as exc:
            # POST may already have committed: retrying blindly would duplicate a reply.
            return SendResult(success=False, error=str(exc), retryable=False,
                              raw_response={"accepted_chunks": accepted})

    async def send_document(self, chat_id, file_path, caption=None, file_name=None,
                            reply_to=None, metadata=None, **kwargs) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Huginn is not connected")
        try:
            data = await self._client.send_file(chat_id, file_path, caption or "", file_name)
            return SendResult(success=True, raw_response=data)
        except OSError:
            return SendResult(success=False, error="Cannot read the attachment")
        except (HuginnAPIError, ValueError) as exc:
            return SendResult(success=False, error=str(exc), retryable=False)

    async def get_chat_info(self, chat_id):
        try:
            UUID(chat_id)
            kind = "group"
        except ValueError:
            kind = "dm"
        return {"name": chat_id, "type": kind}


async def _standalone_send(pconfig, chat_id, message, *, thread_id=None,
                           media_files=None, force_document=False) -> dict:
    # Outbound-only: never connect/poll, which would steal the gateway's events.
    adapter = HuginnAdapter(pconfig)
    adapter._client = adapter._make_client()
    try:
        if message:
            result = await adapter.send(chat_id, message)
            if not result.success:
                return {"error": result.error}
        for item in media_files or []:
            # Hermes outbound routing carries (path, is_voice) pairs.
            path = item[0] if isinstance(item, (tuple, list)) else item
            result = await adapter.send_document(chat_id, path)
            if not result.success:
                return {"error": result.error}
        if not message and not media_files:
            return {"error": "Message text and attachments are empty"}
        return {"success": True, "platform": "huginn", "chat_id": chat_id}
    finally:
        await adapter._client.close()


def register(ctx) -> None:
    ctx.register_platform(
        name="huginn", label="Huginn", adapter_factory=HuginnAdapter,
        check_fn=lambda: True, validate_config=validate_config,
        required_env=["HUGINN_BOT_API_URL", "HUGINN_BOT_API_TOKEN"],
        env_enablement_fn=_env_enablement,
        allowed_users_env="HUGINN_ALLOWED_USERS", allow_all_env="HUGINN_ALLOW_ALL_USERS",
        group_allowed_chats_env="HUGINN_GROUP_ALLOWED_CHATS", allowlist_suppresses_pairing=True,
        cron_deliver_env_var="HUGINN_HOME_CHANNEL", standalone_sender_fn=_standalone_send,
        target_ref_syntax_fn=_parse_target_ref, parse_target_ref_fn=_parse_target_ref,
        max_message_length=MAX_MESSAGE_LENGTH, emoji="🐦", display_tier="minimal",
        platform_hint=(
            "You are chatting through Huginn Messenger. Replies are plain text. "
            "Local documents can be uploaded, but incoming attachments cannot be read. "
            "Sending confirms local acceptance, not delivery to the recipient."
        ),
    )
