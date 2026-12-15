"""Small asynchronous client for the Huginn Bot API HTTP contract."""

from __future__ import annotations

import math
import json
from pathlib import Path
from urllib.parse import urlsplit, quote

import httpx


class HuginnAPIError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None,
                 saved_message_id: str | None = None, outcome: str = "unknown"):
        super().__init__(message)
        self.status_code = status_code
        self.saved_message_id = saved_message_id
        self.outcome = outcome


def validate_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("HUGINN_BOT_API_URL must be an HTTP(S) URL")
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        # Accessing port also validates a malformed/non-numeric port.
        _ = url.port
    except ValueError:
        raise ValueError("HUGINN_BOT_API_URL has an invalid hostname or port") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("HUGINN_BOT_API_URL must be an HTTP(S) URL without credentials, query or fragment")
    return value


class HuginnClient:
    # Leave room for multipart headers below the server's 64 MiB request cap.
    MAX_FILE_BYTES = 63 * 1024 * 1024

    def __init__(
        self,
        base_url: str,
        token: str,
        request_timeout: float = 10,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = validate_url(base_url)
        if not isinstance(token, str) or not token.strip():
            raise ValueError("HUGINN_BOT_API_TOKEN is required")
        if not math.isfinite(request_timeout) or not 1 <= request_timeout <= 120:
            raise ValueError("HUGINN_REQUEST_TIMEOUT must be between 1 and 120 seconds")
        self.request_timeout = request_timeout
        self._http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token.strip()}", "Accept": "application/json"},
            timeout=request_timeout,
            follow_redirects=False,
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs):
        try:
            response = await self._http.request(method, self.base_url + path, **kwargs)
        except httpx.RequestError as exc:
            # Never include credentials, full URLs, or arbitrary server bodies in logs.
            raise HuginnAPIError(f"Huginn request failed ({type(exc).__name__})") from None
        if not 200 <= response.status_code < 300:
            raise HuginnAPIError(
                f"Huginn Bot API returned HTTP {response.status_code}",
                status_code=response.status_code,
                outcome="rejected" if 400 <= response.status_code < 500 else "unknown",
            )
        try:
            return response.json()
        except ValueError:
            raise HuginnAPIError("Huginn Bot API returned invalid JSON") from None

    async def get_me(self) -> dict:
        data = await self._request("GET", "/api/v1/me")
        if not isinstance(data, dict) or not isinstance(data.get("username"), str) or not data["username"]:
            raise HuginnAPIError("Huginn Bot API returned an invalid identity")
        return data

    async def get_update(self, timeout: int = 25) -> dict | None:
        if not 1 <= timeout <= 30:
            raise ValueError("HUGINN_POLL_TIMEOUT must be between 1 and 30 seconds")
        data = await self._request(
            "GET", "/api/v1/updates", params={"timeout": timeout},
            timeout=self.request_timeout + timeout,
        )
        if not isinstance(data, dict) or "event" not in data:
            raise HuginnAPIError("Huginn Bot API returned an invalid update envelope")
        event = data["event"]
        if event is not None and not isinstance(event, dict):
            raise HuginnAPIError("Huginn Bot API returned an invalid event")
        return event

    @staticmethod
    def _accepted(data) -> dict:
        if not isinstance(data, dict) or data.get("status") != "ok":
            raise HuginnAPIError("Huginn Bot API did not acknowledge local acceptance")
        message = data.get("message")
        if isinstance(message, dict) and message.get("send_error"):
            saved_id = data.get("message_id") or message.get("msg_id")
            # Never include the raw server error or attachment metadata in logs.
            raise HuginnAPIError(
                "Huginn saved the message but could not queue it for delivery",
                saved_message_id=saved_id if isinstance(saved_id, str) else None,
                outcome="saved_error",
            )
        return data

    async def send_text(self, chat_id: str, text: str, *, reply_markup: dict | None = None, reply_parameters: dict | None = None) -> dict:
        if not chat_id or not text:
            raise ValueError("chat_id and text are required")
        body = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        if reply_parameters is not None:
            body["reply_parameters"] = reply_parameters
        return self._accepted(await self._request(
            "POST", "/api/v1/messages", json=body,
        ))

    async def send_file(self, chat_id: str, file_path: str, caption: str = "", file_name: str | None = None, *, reply_markup: dict | None = None, reply_parameters: dict | None = None) -> dict:
        if not chat_id:
            raise ValueError("chat_id is required")
        path = Path(file_path)
        if path.stat().st_size > self.MAX_FILE_BYTES:
            raise ValueError("Huginn file uploads are limited to 63 MiB")
        fields = {"chat_id": chat_id, "caption": caption}
        if reply_markup is not None:
            fields["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        if reply_parameters is not None:
            fields["reply_parameters"] = json.dumps(reply_parameters, ensure_ascii=False)
        with path.open("rb") as stream:
            return self._accepted(await self._request(
                "POST", "/api/v1/files",
                data=fields,
                files={"file": (Path(file_name).name if file_name else path.name, stream, "application/octet-stream")},
            ))

    async def edit_message(self, chat_id: str, message_id: str, *, text: str | None = None,
                           reply_markup: dict | None = None, expected_revision: int | None = None,
                           expected_revision_id: str = "") -> dict:
        if not chat_id or not message_id or (text is None and reply_markup is None):
            raise ValueError("chat_id, message_id and text or reply_markup are required")
        body = {"chat_id": chat_id}
        if text is not None:
            body["text"] = text
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        if expected_revision is not None:
            body.update(expected_revision=expected_revision, expected_revision_id=expected_revision_id)
        return self._accepted(await self._request("PATCH", "/api/v1/messages/" + quote(message_id, safe=""), json=body))
