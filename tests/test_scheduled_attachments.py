"""Partial sends must retain progress without retrying an ambiguous POST."""

import httpx
import pytest

from hermes_huginn.adapter import HuginnAdapter, MAX_MESSAGE_LENGTH, _standalone_send
from hermes_huginn.client import HuginnClient


@pytest.fixture
def documents(tmp_path):
    files = [tmp_path / f"private-{i}.txt" for i in range(3)]
    for file in files:
        file.write_text("private contents")
    return [(str(file), False) for file in files]


def use_client(monkeypatch, route):
    client = HuginnClient("http://bot.test", "dummy", transport=httpx.MockTransport(route))
    monkeypatch.setattr(HuginnAdapter, "_make_client", lambda self: client)
    return client


def accepted(message_id):
    return httpx.Response(200, json={"status": "ok", "message_id": message_id})


def saved_error():
    return httpx.Response(200, json={
        "status": "ok",
        "message": {"msg_id": "saved", "send_error": "sensitive server details"},
    })


@pytest.mark.parametrize("outcome", ["saved_error", "unknown", "rejected"])
async def test_second_attachment_failure(config, documents, monkeypatch, caplog, outcome):
    calls = []

    def upload(request):
        calls.append(request.url.path)
        if len(calls) <= 2:
            return accepted("text" if len(calls) == 1 else "file")
        if outcome == "unknown":
            raise httpx.ReadTimeout("sensitive server details", request=request)
        if outcome == "rejected":
            return httpx.Response(413)
        return saved_error()

    client = use_client(monkeypatch, upload)
    result = await _standalone_send(config, "alice:key", "private text", media_files=documents)
    assert calls == ["/api/v1/messages", "/api/v1/files", "/api/v1/files"]
    assert client._http.is_closed
    assert not result["success"] and not result["retryable"]
    assert result["message_ids"] == ["text", "file"]
    assert result["accepted_chunks"] == result["accepted_attachments"] == 1
    assert result["failed_part"] == "attachment" and result["failed_index"] == 2
    assert result["skipped_attachments"] == 1 and result["skipped_chunks"] == 0
    assert result["outcome"] == outcome
    assert result["saved_message_id"] == ("saved" if outcome == "saved_error" else None)
    assert "attachment 2" in result["error"]
    for secret in ("sensitive", "private", "alice:key"):
        assert secret not in repr(result) + caplog.text


async def test_multichunk_failure_skips_all_files(config, documents, monkeypatch):
    replies = iter([accepted("first"), saved_error()])
    use_client(monkeypatch, lambda request: next(replies))
    result = await _standalone_send(config, "alice:key", "a" * (2 * MAX_MESSAGE_LENGTH + 1),
                                    media_files=documents)
    assert result["message_ids"] == ["first"]
    assert result["failed_part"] == "text" and result["failed_index"] == 2
    assert result["skipped_chunks"] == 1 and result["skipped_attachments"] == 3
    assert result["saved_message_id"] == "saved"


async def test_files_only_progress_and_missing_file(config, documents, monkeypatch):
    replies = iter([accepted("first"), accepted("second")])
    use_client(monkeypatch, lambda request: next(replies))
    result = await _standalone_send(config, "alice:key", "", media_files=documents[:2])
    assert result["success"] and result["message_ids"] == ["first", "second"]
    assert result["accepted_chunks"] == 0 and result["accepted_attachments"] == 2

    use_client(monkeypatch, lambda request: pytest.fail("unexpected request"))
    result = await _standalone_send(config, "alice:key", None, media_files=["missing", *documents])
    assert result["outcome"] == "not_sent"
    assert result["failed_index"] == 1 and result["skipped_attachments"] == 3
    assert not result["message_ids"]


async def test_failed_clarify_card_never_becomes_active(config, monkeypatch):
    calls = []

    def submit(request):
        calls.append(request.url.path)
        return saved_error()

    adapter = HuginnAdapter(config)
    adapter._client = use_client(monkeypatch, submit)
    try:
        result = await adapter.send_clarify("alice:key", "Choose", ["A", "B"], "id", "session")
        assert not result.success and not result.retryable and result.message_id == "saved"
        assert not adapter._cards and calls == ["/api/v1/messages"]
    finally:
        await adapter._client.close()
