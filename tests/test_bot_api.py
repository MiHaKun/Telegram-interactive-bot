"""Tests for the minimal Telegram Bot API transport (Task 1)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import httpx
import pytest

errors = importlib.import_module("interactive-bot.runtime.bot_api")
BotAPI = errors.BotAPI


def make_api(handler, *, token="123456:SECRET_TOKEN") -> BotAPI:
    return BotAPI(
        token,
        transport=httpx.MockTransport(handler),
        base_url="https://api.telegram.org",
    )


def json_response(payload, status_code=200):
    return httpx.Response(status_code, json=payload)


@pytest.mark.asyncio
async def test_copy_reply_wire_payload():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return json_response({"ok": True, "result": {"message_id": 10}})

    api = make_api(handler)
    try:
        result = await api.call(
            "copyMessage",
            {
                "chat_id": 123,
                "from_chat_id": 456,
                "message_id": 7,
                "message_thread_id": 8,
                "reply_parameters": {"message_id": 9, "allow_sending_without_reply": True},
            },
        )
    finally:
        await api.close()

    assert result == {"message_id": 10}
    assert seen["body"]["message_thread_id"] == 8
    assert seen["body"]["reply_parameters"] == {
        "message_id": 9,
        "allow_sending_without_reply": True,
    }
    assert "reply_to_message_id" not in seen["body"]


@pytest.mark.asyncio
async def test_photo_path_uses_multipart_but_file_id_uses_json(tmp_path: Path):
    bodies = []

    def handler(request):
        bodies.append(
            {
                "content_type": request.headers.get("content-type", ""),
                "body": request.content,
            }
        )
        return json_response({"ok": True, "result": {"message_id": 11}})

    image = tmp_path / "captcha.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    api = make_api(handler)
    try:
        await api.call(
            "sendPhoto",
            {"chat_id": 123, "photo": image, "caption": "hello"},
            upload=image,
        )
        await api.call("sendPhoto", {"chat_id": 123, "photo": "existing-file-id"})
    finally:
        await api.close()

    assert bodies[0]["content_type"].startswith("multipart/form-data")
    assert b'name="photo"' in bodies[0]["body"]
    assert b"existing-file-id" not in bodies[0]["body"]
    assert bodies[1]["content_type"].startswith("application/json")
    assert json.loads(bodies[1]["body"]) == {
        "chat_id": 123,
        "photo": "existing-file-id",
    }


@pytest.mark.asyncio
async def test_rate_limit_and_conflict_mapping():
    def handler(request):
        if request.url.path.endswith("/getUpdates"):
            return json_response(
                {
                    "ok": False,
                    "error_code": 409,
                    "description": "Conflict: terminated by other getUpdates request",
                },
                status_code=409,
            )
        return json_response(
            {
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 1.5",
                "parameters": {"retry_after": 1.5},
            },
            status_code=429,
        )

    api = make_api(handler)
    try:
        with pytest.raises(errors.RateLimited) as caught:
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
        assert caught.value.retry_after == 1.5

        with pytest.raises(errors.Conflict) as conflict:
            await api.get_updates(offset=5)
        assert "SECRET_TOKEN" not in str(conflict.value)
        assert "123456" not in str(conflict.value)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_non_json_502_is_transient():
    def handler(request):
        return httpx.Response(502, content=b"<html>bad gateway</html>")

    api = make_api(handler)
    try:
        with pytest.raises(errors.TransientError):
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_json_502_error_code_is_transient():
    """An upstream proxy answers with JSON ``ok:false``; it is still a 5xx."""

    def handler(request):
        return json_response(
            {"ok": False, "error_code": 502, "description": "Bad Gateway"},
            status_code=502,
        )

    api = make_api(handler)
    try:
        with pytest.raises(errors.TransientError):
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_json_5xx_without_error_code_is_transient():
    def handler(request):
        return json_response(
            {"ok": False, "description": "Service Unavailable"},
            status_code=503,
        )

    api = make_api(handler)
    try:
        with pytest.raises(errors.TransientError):
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_401_is_auth_error_and_redacts_token():
    def handler(request):
        return json_response(
            {"ok": False, "error_code": 401, "description": "Unauthorized"},
            status_code=401,
        )

    api = make_api(handler)
    try:
        with pytest.raises(errors.AuthError) as caught:
            await api.call("getMe", {})
        assert "SECRET_TOKEN" not in str(caught.value)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_explicit_ok_false_bad_request():
    def handler(request):
        return json_response(
            {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: chat not found",
            },
            status_code=400,
        )

    api = make_api(handler)
    try:
        with pytest.raises(errors.BadRequest) as caught:
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
        assert "chat not found" in str(caught.value)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_malformed_response_missing_ok_is_bot_api_error():
    def handler(request):
        return json_response({"result": {"message_id": 1}})

    api = make_api(handler)
    try:
        with pytest.raises(errors.BotAPIError):
            await api.call("sendMessage", {"chat_id": 1, "text": "x"})
    finally:
        await api.close()
