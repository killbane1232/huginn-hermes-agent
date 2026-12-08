import json

import httpx
import pytest

from hermes_huginn.client import HuginnAPIError, HuginnClient


@pytest.mark.parametrize("url", ["", "file:///tmp/a", "http://u:p@host", "https://host?q=token", "https://host#x", "https://host:bad"])
def test_invalid_urls(url):
    with pytest.raises(ValueError):
        HuginnClient(url, "secret")


async def test_http_contract_and_timeout(tmp_path):
    requests = []

    async def route(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer secret"
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"username": "hermes", "peer_id": "bot:key"})
        if request.url.path.endswith("/updates"):
            assert request.url.params["timeout"] == "25"
            assert request.extensions["timeout"]["read"] == 35
            return httpx.Response(200, json={"event": None})
        return httpx.Response(200, json={"status": "ok"})

    client = HuginnClient("http://bot.test/prefix/", "secret", transport=httpx.MockTransport(route))
    try:
        assert (await client.get_me())["username"] == "hermes"
        assert await client.get_update() is None
        await client.send_text("alice:key", "Привет")
        assert json.loads(requests[-1].content) == {"chat_id": "alice:key", "text": "Привет"}
        file = tmp_path / "report.txt"
        file.write_text("file content")
        await client.send_file("alice:key", str(file), "caption")
        assert b'filename="report.txt"' in requests[-1].content
        assert b"file content" in requests[-1].content
        assert b"caption" in requests[-1].content
        reply = {"message_id": "original"}
        await client.send_text("alice:key", "reply", reply_parameters=reply)
        assert json.loads(requests[-1].content) == {"chat_id": "alice:key", "text": "reply", "reply_parameters": reply}
        await client.send_file("alice:key", str(file), reply_parameters=reply)
        assert b'name="reply_parameters"' in requests[-1].content
        assert json.dumps(reply).encode() in requests[-1].content
        assert all(request.url.path.startswith("/prefix/api/v1/") for request in requests)
    finally:
        await client.close()


@pytest.mark.parametrize("payload", [{}, [], {"event": []}, {"event": "bad"}])
async def test_invalid_update_envelope(payload):
    client = HuginnClient("http://bot.test", "secret", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    try:
        with pytest.raises(HuginnAPIError):
            await client.get_update()
    finally:
        await client.close()


@pytest.mark.parametrize("status", [302, 401, 403, 500, 502])
async def test_errors_are_sanitized_and_not_retried(status):
    calls = []

    def route(request):
        calls.append(request)
        return httpx.Response(status, text="test-secret", headers={"Location": "http://elsewhere.test"})

    client = HuginnClient("http://bot.test", "test-secret", transport=httpx.MockTransport(route))
    try:
        with pytest.raises(HuginnAPIError) as error:
            await client.send_text("alice:key", "hello")
        assert error.value.status_code == status
        assert "test-secret" not in str(error.value)
        assert len(calls) == 1
    finally:
        await client.close()


async def test_ambiguous_post_timeout_is_not_retried():
    calls = []

    def route(request):
        calls.append(request)
        raise httpx.ReadTimeout("sensitive URL and token", request=request)

    client = HuginnClient("http://bot.test", "secret", transport=httpx.MockTransport(route))
    try:
        with pytest.raises(HuginnAPIError, match="ReadTimeout") as error:
            await client.send_text("alice:key", "hello")
        assert "sensitive" not in str(error.value)
        assert len(calls) == 1
    finally:
        await client.close()


@pytest.mark.parametrize("response", [httpx.Response(200, text="not json"), httpx.Response(200, json={"error": "failed"})])
async def test_success_requires_valid_acknowledgement(response):
    client = HuginnClient("http://bot.test", "secret", transport=httpx.MockTransport(lambda r: response))
    try:
        with pytest.raises(HuginnAPIError):
            await client.send_text("alice:key", "hello")
    finally:
        await client.close()
