"""Hermes gateway adapter: Huginn long polling in, Bot API messages out."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import json
from collections import OrderedDict
from datetime import datetime, timezone
from os import PathLike
from uuid import UUID

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import extra_or_secret, get_scoped_secret, seed_extra_from_env
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType

from .buttons import HuginnButtonsMixin
from .client import HuginnAPIError, HuginnClient, validate_url

# A stable gateway namespace also works with Hermes versions whose gateway.log
# filter does not include third-party plugin module names.
logger = logging.getLogger("gateway.platforms.huginn")
MAX_MESSAGE_LENGTH = 16000


def _settings(config) -> tuple[str, str, int, float]:
    extra = getattr(config, "extra", None) or {}
    url = validate_url(extra_or_secret(extra, "base_url", "HUGINN_BOT_API_URL"))
    token = extra_or_secret(extra, "token", "HUGINN_BOT_API_TOKEN")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("HUGINN_BOT_API_TOKEN is required")
    try:
        poll = int(extra_or_secret(extra, "poll_timeout", "HUGINN_POLL_TIMEOUT", 25))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("HUGINN_POLL_TIMEOUT must be an integer between 1 and 30 seconds") from None
    try:
        timeout = float(extra_or_secret(extra, "request_timeout", "HUGINN_REQUEST_TIMEOUT", 10))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("HUGINN_REQUEST_TIMEOUT must be a number between 1 and 120 seconds") from None
    if not 1 <= poll <= 30:
        raise ValueError("HUGINN_POLL_TIMEOUT must be between 1 and 30 seconds")
    if not 1 <= timeout <= 120:
        raise ValueError("HUGINN_REQUEST_TIMEOUT must be between 1 and 120 seconds")
    return url, token.strip(), poll, timeout


def validate_config(config) -> bool:
    try:
        _settings(config)
        return True
    except (TypeError, ValueError, OverflowError) as exc:
        logger.warning("Huginn configuration rejected: %s", exc)
        return False


def _env_enablement() -> dict | None:
    missing = [name for name in ("HUGINN_BOT_API_URL", "HUGINN_BOT_API_TOKEN")
               if not str(get_scoped_secret(name, "") or "").strip()]
    if missing:
        logger.info("Huginn env auto-enable skipped: missing %s; YAML configuration may still enable the channel",
                    ", ".join(missing))
        return None
    logger.info("Huginn environment configuration found")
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


def _failed_send(exc, **progress) -> SendResult:
    """Keep ambiguous POST outcomes distinct from local validation failures."""
    outcome = exc.outcome if isinstance(exc, HuginnAPIError) else "not_sent"
    saved_id = exc.saved_message_id if isinstance(exc, HuginnAPIError) else None
    return SendResult(success=False, message_id=saved_id, error=str(exc), retryable=False,
                      raw_response={**progress, "outcome": outcome})


def _queue_owner(me: dict) -> tuple[str, str, str]:
    """Include the account key even when a replacement database reuses a device."""
    device = me.get("peer_id") or me.get("id") or ""
    key = me.get("peer_key", "")
    if not isinstance(device, str) or not isinstance(key, str) or not (device or key):
        raise HuginnAPIError("Huginn Bot API returned no usable bot identity")
    return device, key, me["username"]


class HuginnAdapter(HuginnButtonsMixin, BasePlatformAdapter):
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
        self._pending_event: dict | None = None
        self._owner: tuple[str, str, str] | None = None
        self._verified = asyncio.Event()
        self._cards = OrderedDict()
        self._button_lock = asyncio.Lock()
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()

    def _make_client(self) -> HuginnClient:
        return HuginnClient(self._url, self._token, self._request_timeout)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._running:
            return True
        await self.disconnect()
        logger.info("Huginn connecting to Bot API (poll_timeout=%ss, request_timeout=%ss, reconnect=%s)",
                    self._poll_timeout, self._request_timeout, is_reconnect)
        self._client = self._make_client()
        try:
            me = await self._client.get_me()
            owner = _queue_owner(me)
            identity = owner[0] or self._url
            if not self._acquire_platform_lock("huginn", identity, "Huginn Bot API event consumer"):
                logger.error("Huginn connection stopped: could not acquire the Bot API consumer lock")
                await self._client.close()
                self._client = None
                return False
            # Only replace local state after the new consumer lock succeeds.
            if owner != self._owner:
                self._queue = asyncio.Queue(maxsize=self._queue.maxsize)
                self._pending_event = None
                self._seen.clear()
                self._owner = owner
            self._username = me["username"]
            self._verified.set()
            self._mark_connected()
            self._wire_plugin_handlers(None)
            self._worker_task = asyncio.create_task(self._work(), name="huginn-messages")
            self._poll_task = asyncio.create_task(self._poll(), name="huginn-poll")
            logger.info("Huginn connected: Bot API authentication succeeded; long polling started")
            return True
        except HuginnAPIError as exc:
            await self.disconnect()
            self._set_fatal_error("huginn_connect", str(exc), retryable=exc.status_code not in {401, 403, 404})
            logger.error("Huginn connection failed: %s", exc)
            return False
        except asyncio.CancelledError:
            await self.disconnect()
            raise
        except Exception:
            logger.exception("Huginn connection failed unexpectedly")
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        was_active = self._running or self._client is not None or self._poll_task is not None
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
        self._cards.clear()
        self._release_platform_lock()
        if was_active:
            logger.info("Huginn disconnected: polling stopped and HTTP client closed")

    async def _poll(self) -> None:
        delay = 1
        healthy = False
        while self._running:
            try:
                if self._owner is not None and not self._verified.is_set():
                    if _queue_owner(await self._client.get_me()) != self._owner:
                        reason = "Huginn bot changed during polling. Check the Bot API and reconnect"
                        logger.error(reason)
                        self._set_fatal_error("huginn_account", reason, retryable=False)
                        await self.disconnect()
                        await self._notify_fatal_error()
                        return
                    self._verified.set()
                event = await self._client.get_update(self._poll_timeout)
                if not healthy:
                    logger.info("Huginn polling active: Bot API returned a valid update response")
                healthy = True
                delay = 1
                if event is not None:
                    data = event.get("data")
                    if isinstance(data, dict) and isinstance(data.get("callback_query"), dict) and str(data["callback_query"].get("data", "")).startswith("h:"):
                        # Prompt answers must never wait behind an agent blocked on clarify/approval.
                        try:
                            await self._receive(event)
                        except Exception:
                            logger.warning("Huginn button processing failed")
                    else:
                        await self._queue.put(event)
            except HuginnAPIError as exc:
                self._verified.clear()
                healthy = False
                if exc.status_code in {401, 403, 404}:
                    logger.error("Huginn polling stopped: %s; check Bot API URL/token and restart the gateway", exc)
                    self._set_fatal_error("huginn_poll", str(exc), retryable=False)
                    await self.disconnect()
                    await self._notify_fatal_error()
                    return
                logger.warning("Huginn polling failed; retrying in %s seconds: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _work(self) -> None:
        while self._running:
            if self._pending_event is None:
                self._pending_event = await self._queue.get()
            # A poll may have failed while get() was asleep. Retain the head
            # of the queue if disconnected while waiting to verify the owner.
            while not self._verified.is_set():
                await self._verified.wait()
            event, self._pending_event = self._pending_event, None
            try:
                await self._receive(event)
            except Exception:
                # The Bot API queue has no ack/replay operation; keep other chats alive.
                logger.exception("Huginn message processing failed")
            finally:
                self._queue.task_done()

    async def _receive(self, event: dict) -> None:
        if event.get("type") != "message":
            logger.debug("Huginn event ignored: not a message")
            return
        if not isinstance(event.get("data"), dict):
            logger.warning("Huginn message ignored: invalid data object")
            return
        data = event["data"]
        sender, chat_id, text = data.get("from"), data.get("chat_id"), data.get("text")
        if not all(isinstance(value, str) and value for value in (sender, chat_id)):
            logger.debug("Huginn message ignored: missing sender or chat_id")
            return
        if sender == self._username:
            logger.debug("Huginn message ignored: own outgoing message")
            return
        if data.get("send_error"):
            logger.debug("Huginn message ignored: saved send_error")
            return
        chat_type = _chat_type(chat_id, sender)
        if chat_type is None or not isinstance(text, str):
            logger.debug("Huginn message ignored: unsupported chat identity or invalid text")
            return
        if data.get("files"):
            # file_path belongs to the API host, never to the Hermes filesystem.
            text = (text + "\n\n[Вложение Huginn: содержимое недоступно через Bot API.]").strip()
        query = data.get("callback_query")
        if query is not None:
            if not isinstance(query, dict) or not isinstance(query.get("data"), str) or not 1 <= len(query["data"].encode("utf-8")) <= 64:
                return
            if await self._handle_button(data):
                return
            label = query.get("button_text", "")
            text = "Нажата кнопка Huginn: " + json.dumps({"text": label, "callback_data": query["data"]}, ensure_ascii=False)
        markup = data.get("reply_markup")
        if isinstance(markup, dict) and isinstance(markup.get("inline_keyboard"), list):
            labels = [[{k: b[k] for k in ("text", "callback_data") if k in b} for b in row if isinstance(b, dict)] for row in markup["inline_keyboard"] if isinstance(row, list)]
            text += "\n\nКнопки сообщения: " + json.dumps(labels, ensure_ascii=False)
        if not text.strip():
            logger.debug("Huginn message ignored: empty text and no attachments")
            return
        msg_id = data.get("msg_id")
        if not isinstance(msg_id, str) or not msg_id:
            logger.debug("Huginn message ignored: missing msg_id")
            return
        key = (chat_id, msg_id)
        if key in self._seen:
            logger.debug("Huginn message ignored: duplicate msg_id")
            return
        user_id = chat_id if chat_type == "dm" else sender
        author = data.get("author_key")
        if chat_type == "group" and isinstance(author, str) and author.startswith(sender + ":"):
            user_id = author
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
            reply_to_message_id=data["reply_parameters"].get("message_id") if isinstance(data.get("reply_parameters"), dict) else None,
            metadata={"huginn_callback": {"data": query["data"], "button_text": query.get("button_text", "")}} if isinstance(query, dict) else {},
        )
        # Core owns authorization, command handling, sessions and agent execution.
        logger.info("Huginn incoming message (%s): forwarding to Hermes authorization and message handling", chat_type)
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
        ids = []
        markup = (metadata or {}).get("reply_markup")
        try:
            for offset in range(0, len(content), MAX_MESSAGE_LENGTH):
                part = content[offset:offset + MAX_MESSAGE_LENGTH]
                options = {"reply_parameters": {"message_id": reply_to}} if reply_to is not None else {}
                # Attach a keyboard to the final chunk only.
                if markup is not None and offset + MAX_MESSAGE_LENGTH >= len(content):
                    options["reply_markup"] = markup
                result = await self._client.send_text(chat_id, part, **options)
                if isinstance(result.get("message_id"), str):
                    ids.append(result["message_id"])
                accepted += 1
            # Old Bot API versions do not return IDs; retain their text-only compatibility.
            logger.info("Huginn outgoing text accepted by Bot API (chunks=%s; remote delivery unconfirmed)", accepted)
            return SendResult(success=True, message_id=ids[-1] if ids else None, raw_response={"status": "ok", "accepted_chunks": accepted, "message_ids": ids})
        except (HuginnAPIError, ValueError) as exc:
            # POST may already have committed: retrying blindly would duplicate a reply.
            logger.warning("Huginn outgoing text failed after %s accepted chunks: %s", accepted, exc)
            return _failed_send(exc, accepted_chunks=accepted, message_ids=ids)

    async def send_document(self, chat_id, file_path, caption=None, file_name=None,
                            reply_to=None, metadata=None, **kwargs) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Huginn is not connected")
        try:
            kwargs = {"reply_markup": metadata["reply_markup"]} if metadata and "reply_markup" in metadata else {}
            if reply_to is not None:
                kwargs["reply_parameters"] = {"message_id": reply_to}
            data = await self._client.send_file(chat_id, file_path, caption or "", file_name, **kwargs)
            logger.info("Huginn outgoing document accepted by Bot API (remote delivery unconfirmed)")
            return SendResult(success=True, message_id=data.get("message_id"), raw_response=data)
        except OSError:
            logger.warning("Huginn outgoing document failed: cannot read the attachment")
            return SendResult(success=False, error="Cannot read the attachment")
        except (HuginnAPIError, ValueError) as exc:
            logger.warning("Huginn outgoing document failed: %s", exc)
            return _failed_send(exc)

    async def edit_message(self, chat_id, message_id, content, *, finalize=False) -> SendResult:
        if not self._client:
            return SendResult(success=False, error="Huginn is not connected")
        if len(content) > MAX_MESSAGE_LENGTH:
            return SendResult(success=False, error="Edited text exceeds message limit")
        try:
            result = await self._client.edit_message(chat_id, message_id, text=content)
            return SendResult(success=True, message_id=message_id, raw_response=result)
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
    attachments = list(media_files or ())
    if not message and not attachments:
        return {"error": "Message text and attachments are empty"}
    adapter = HuginnAdapter(pconfig)
    adapter._client = adapter._make_client()
    progress = {"accepted_chunks": 0, "accepted_attachments": 0, "message_ids": []}

    def failed(result, part, index):
        # Some Hermes callers only display "error". Include the safe counts there too.
        outcome = (result.raw_response or {}).get("outcome", "not_sent")
        remaining = len(attachments) - (index if part == "attachment" else 0)
        total_chunks = (len(message or "") + MAX_MESSAGE_LENGTH - 1) // MAX_MESSAGE_LENGTH
        skipped_chunks = total_chunks - index if part == "text" else 0
        error = (
            f"Huginn {part} {index} failed ({outcome}). "
            f"Accepted {progress['accepted_chunks']} text chunks and "
            f"{progress['accepted_attachments']} attachments. "
            f"Skipped {skipped_chunks} text chunks and {remaining} attachments. {result.error}"
        )
        if outcome == "unknown" or progress["accepted_chunks"] or progress["accepted_attachments"]:
            error += " Check history before resending."
        return {**progress, "success": False, "error": error, "retryable": False,
                "failed_part": part, "failed_index": index, "outcome": outcome,
                "saved_message_id": result.message_id, "skipped_chunks": skipped_chunks,
                "skipped_attachments": remaining}

    try:
        if message:
            result = await adapter.send(chat_id, message)
            details = result.raw_response or {}
            progress["accepted_chunks"] = details.get("accepted_chunks", 0)
            progress["message_ids"].extend(details.get("message_ids", []))
            if not result.success:
                return failed(result, "text", progress["accepted_chunks"] + 1)
        for index, item in enumerate(attachments, 1):
            # Hermes outbound routing carries (path, is_voice) pairs.
            path = item[0] if isinstance(item, (tuple, list)) and item else item
            if not isinstance(path, (str, PathLike)) or not path:
                return failed(SendResult(success=False, error="Invalid attachment"), "attachment", index)
            result = await adapter.send_document(chat_id, path)
            if not result.success:
                return failed(result, "attachment", index)
            progress["accepted_attachments"] += 1
            if isinstance(result.message_id, str):
                progress["message_ids"].append(result.message_id)
        return {**progress, "success": True, "platform": "huginn", "chat_id": chat_id}
    finally:
        await adapter._client.close()


def register(ctx) -> None:
    ctx.register_platform(
        name="huginn", label="Huginn", adapter_factory=HuginnAdapter,
        check_fn=lambda: True, validate_config=validate_config, is_connected=validate_config,
        required_env=["HUGINN_BOT_API_URL", "HUGINN_BOT_API_TOKEN"],
        env_enablement_fn=_env_enablement,
        allowed_users_env="HUGINN_ALLOWED_USERS", allow_all_env="HUGINN_ALLOW_ALL_USERS",
        group_allowed_chats_env="HUGINN_GROUP_ALLOWED_CHATS", allowlist_suppresses_pairing=True,
        cron_deliver_env_var="HUGINN_HOME_CHANNEL", standalone_sender_fn=_standalone_send,
        target_ref_syntax_fn=_parse_target_ref, parse_target_ref_fn=_parse_target_ref,
        max_message_length=MAX_MESSAGE_LENGTH, emoji="🐦", display_tier="minimal",
        platform_hint=(
            "You are chatting through Huginn Messenger. Use clarify for questions with choices: it shows inline buttons and returns the selected answer. "
            "Incoming button presses include the button label, callback_data and the original message id. "
            "Local documents can be uploaded, but incoming attachments cannot be read. "
            "Sending confirms local acceptance, not delivery to the recipient."
        ),
    )
