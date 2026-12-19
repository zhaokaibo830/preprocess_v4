import asyncio
from types import SimpleNamespace

import pytest

from utils.client import (
    HttpClientError,
    chat_text,
    chat_text_async,
    create_async_client,
    create_client,
    get_model_name,
    stream_enabled,
)


def model_config(call_type="openai", *, multimodal=False, stream=False):
    return {
        "call_type": call_type,
        "API_KEY": "legacy-key",
        "BASE_URL": "https://openai.example/v1",
        "MODEL": "legacy-model",
        "connection_timeout": 3,
        "process_timeout": 9,
        "openai": {
            "API_KEY": "openai-key",
            "BASE_URL": "https://openai.example/v1",
            "MODEL": "openai-model",
            "connection_timeout": 4,
            "process_timeout": 10,
        },
        "http": {
            "address": "https://http.example/chat",
            "Authentication": "http-token",
            "MODEL": "http-model",
            "connection_timeout": 5,
            "process_timeout": 11,
            "supports_multimodal": multimodal,
            "supports_stream": stream,
        },
    }


def test_default_and_explicit_openai_use_openai_configuration(monkeypatch):
    created = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr("utils.client.OpenAI", FakeOpenAI)

    client = create_client(model_config())
    explicit = create_client({**model_config(), "call_type": "openai"})

    assert isinstance(client, FakeOpenAI)
    assert isinstance(explicit, FakeOpenAI)
    assert created[0]["api_key"] == "openai-key"
    assert created[0]["base_url"] == "https://openai.example/v1"


def test_get_model_name_is_independent_for_each_transport():
    assert get_model_name(model_config("openai")) == "openai-model"
    assert get_model_name(model_config("http")) == "http-model"


def test_http_sync_call_posts_chat_completion(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class FakeHttpClient:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        def post(self, address, **kwargs):
            captured["address"] = address
            captured["kwargs"] = kwargs
            return FakeResponse()

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http"))
    response = client.chat.completions.create(
        messages=[{"role": "user", "content": "hello"}],
    )

    assert response.choices[0].message.content == "ok"
    assert captured["address"] == "https://http.example/chat"
    assert captured["kwargs"]["headers"]["Authorization"] == "Bearer http-token"
    assert captured["kwargs"]["json"] == {
        "model": "http-model",
        "messages": [{"role": "user", "content": "hello"}],
    }
    client.close()
    assert captured["closed"] is True


def test_http_multimodal_call_uses_custom_non_streaming_payload(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "图片"}}]}

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def post(self, address, **kwargs):
            captured["json"] = kwargs["json"]
            return FakeResponse()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http", multimodal=True))
    client.chat.completions.create(
        model="SGGM_VL_27B_R3_6",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "图片是什么？"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64,xxxxxx"},
                    },
                ],
            }
        ],
        stream=True,
        extra_body={
            "temperature": 0.9,
            "top_p": 0.8,
            "presence_penalty": 1,
        },
    )

    assert captured["json"] == {
        "model": "http-model",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "图片是什么？"},
                    {
                        "type": "image_base64",
                        "image": "data:image/jpeg;base64,xxxxxx",
                    },
                ],
            }
        ],
        "stream": False,
        "temperature": 0.9,
        "top_p": 0.8,
        "presence_penalty": 1,
    }


def test_http_rejects_stream_without_capability(monkeypatch):
    monkeypatch.setattr("utils.client.httpx.Client", lambda **kwargs: None)
    client = create_client(model_config("http"))

    with pytest.raises(HttpClientError, match="stream"):
        client.chat.completions.create(
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
        )


def test_http_rejects_image_without_capability(monkeypatch):
    monkeypatch.setattr("utils.client.httpx.Client", lambda **kwargs: None)
    client = create_client(model_config("http"))

    with pytest.raises(HttpClientError, match="multimodal"):
        client.chat.completions.create(
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "x"}}],
                }
            ]
        )


def test_multimodal_http_configuration_falls_back_to_openai(monkeypatch):
    created = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr("utils.client.OpenAI", FakeOpenAI)
    monkeypatch.setattr(
        "utils.client.httpx.Client",
        lambda **kwargs: pytest.fail("HTTP should not be created"),
    )

    client = create_client(model_config("http"), require_multimodal=True)

    assert isinstance(client, FakeOpenAI)
    assert created[0]["api_key"] == "openai-key"


def test_http_non_2xx_is_reported(monkeypatch):
    class FakeResponse:
        status_code = 503
        text = "service unavailable"

        def json(self):
            return {"error": "down"}

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def post(self, address, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http"))

    with pytest.raises(HttpClientError, match="503"):
        client.chat.completions.create(messages=[])


def test_async_http_call_posts_and_parses_response(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "async ok"}}]}

    class FakeAsyncHttpClient:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        async def post(self, address, **kwargs):
            captured["address"] = address
            captured["kwargs"] = kwargs
            return FakeResponse()

        async def aclose(self):
            captured["closed"] = True

    monkeypatch.setattr("utils.client.httpx.AsyncClient", FakeAsyncHttpClient)
    client = create_async_client(model_config("http"))

    async def run():
        response = await client.chat.completions.create(
            messages=[{"role": "user", "content": "hello"}]
        )
        await client.close()
        return response

    response = asyncio.run(run())
    assert response.choices[0].message.content == "async ok"
    assert captured["address"] == "https://http.example/chat"
    assert captured["kwargs"]["headers"]["Authorization"] == "Bearer http-token"
    assert captured["closed"] is True


def test_http_invalid_json_is_reported(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            raise ValueError("invalid json")

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def post(self, address, **kwargs):
            return FakeResponse()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http"))

    with pytest.raises(HttpClientError, match="JSON"):
        client.chat.completions.create(messages=[])


class FakeChatClient:
    def __init__(self, name, *, fail=False):
        self.name = name
        self.fail = fail
        self.calls = []
        self.closed = False
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError(f"{self.name} down")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.name))]
        )

    def close(self):
        self.closed = True


class AsyncFakeChatClient(FakeChatClient):
    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError(f"{self.name} down")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.name))]
        )

    async def close(self):
        self.closed = True


def fallback_config(model, url):
    return {
        "call_type": "openai",
        "openai": {
            "API_KEY": "fallback-key",
            "BASE_URL": url,
            "MODEL": model,
            "connection_timeout": 1,
            "process_timeout": 2,
        },
    }


def test_fallback_switches_to_backup_and_overrides_model(monkeypatch):
    primary_cfg = model_config()
    primary_cfg["openai"]["MODEL"] = "primary-fallback-1"
    primary_cfg["openai"]["BASE_URL"] = "https://primary-fallback-1.example/v1"
    primary_cfg["fallback"] = fallback_config(
        "fallback-1", "https://fallback-1.example/v1"
    )
    primary = FakeChatClient("primary", fail=True)
    fallback = FakeChatClient("fallback")

    def build(config, *, require_multimodal=False):
        return primary if config is primary_cfg else fallback

    monkeypatch.setattr("utils.client._build_sync_client", build)

    client = create_client(primary_cfg)
    response = client.chat.completions.create(
        messages=[{"role": "user", "content": "hi"}]
    )

    assert response.choices[0].message.content == "fallback"
    assert primary.calls[0]["model"] == "primary-fallback-1"
    assert fallback.calls[0]["model"] == "fallback-1"
    client.close()
    assert primary.closed and fallback.closed


def test_fallback_raises_when_both_fail(monkeypatch):
    primary_cfg = model_config()
    primary_cfg["openai"]["MODEL"] = "primary-fallback-2"
    primary_cfg["fallback"] = fallback_config("fallback-2", "https://fallback-2.example/v1")
    primary = FakeChatClient("primary", fail=True)
    fallback = FakeChatClient("fallback", fail=True)

    def build(config, *, require_multimodal=False):
        return primary if config is primary_cfg else fallback

    monkeypatch.setattr("utils.client._build_sync_client", build)
    client = create_client(primary_cfg)

    with pytest.raises(RuntimeError, match="fallback down") as excinfo:
        client.chat.completions.create(messages=[])
    assert "primary down" in str(excinfo.value.__cause__)


def test_breaker_skips_primary_after_repeated_failures(monkeypatch):
    primary_cfg = model_config()
    primary_cfg["openai"]["MODEL"] = "primary-fallback-3"
    primary_cfg["fallback"] = fallback_config("fallback-3", "https://fallback-3.example/v1")
    primary = FakeChatClient("primary", fail=True)
    fallback = FakeChatClient("fallback")

    def build(config, *, require_multimodal=False):
        return primary if config is primary_cfg else fallback

    monkeypatch.setattr("utils.client._build_sync_client", build)
    client = create_client(primary_cfg)

    for _ in range(3):
        client.chat.completions.create(messages=[])

    assert len(primary.calls) == 2
    assert len(fallback.calls) == 3


def test_fallback_call_type_must_match_primary():
    primary_cfg = model_config()
    primary_cfg["fallback"] = {
        "call_type": "http",
        "http": {"address": "https://fallback.example/chat", "MODEL": "http-model"},
    }

    with pytest.raises(ValueError, match="must match"):
        create_client(primary_cfg)


def test_http_stream_parses_sse_when_enabled(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        def iter_lines(self):
            return iter([
                'data: {"choices": [{"delta": {"content": "你"}}]}',
                "",
                ": keep-alive",
                'data: {"choices": [{"delta": {"content": "好"}}]}',
                "data: [DONE]",
            ])

    class FakeStream:
        def __enter__(self):
            return FakeResponse()

        def __exit__(self, *args):
            return False

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def stream(self, method, url, **kwargs):
            return FakeStream()

        def post(self, address, **kwargs):
            pytest.fail("should not fall back to non-stream")

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http", stream=True))

    assert stream_enabled(client) is True
    assert chat_text(
        client, model="http-model", messages=[{"role": "user", "content": "hi"}]
    ) == "你好"


def test_http_stream_accepts_full_json_when_gateway_ignores_stream(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}

        def read(self):
            return b'{"choices": [{"message": {"content": "ok"}}]}'

    class FakeStream:
        def __enter__(self):
            return FakeResponse()

        def __exit__(self, *args):
            return False

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def stream(self, method, url, **kwargs):
            return FakeStream()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http", stream=True))

    assert chat_text(
        client, model="http-model", messages=[{"role": "user", "content": "hi"}]
    ) == "ok"


def test_http_stream_rejection_degrades_to_non_stream(monkeypatch):
    calls = []

    class RejectResponse:
        status_code = 400
        headers = {}

        def read(self):
            return b"stream not supported"

    class OkResponse:
        status_code = 200
        headers = {}

        def json(self):
            return {"choices": [{"message": {"content": "fallback"}}]}

    class FakeStream:
        def __enter__(self):
            return RejectResponse()

        def __exit__(self, *args):
            return False

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def stream(self, method, url, **kwargs):
            calls.append("stream")
            return FakeStream()

        def post(self, address, **kwargs):
            calls.append(("post", kwargs["json"].get("stream")))
            return OkResponse()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http", stream=True))

    assert chat_text(
        client, model="http-model", messages=[{"role": "user", "content": "hi"}]
    ) == "fallback"
    assert calls == ["stream", ("post", False)]
    assert stream_enabled(client) is False


def test_http_stream_disabled_by_config_uses_non_stream(monkeypatch):
    captured = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class FakeHttpClient:
        def __init__(self, **kwargs):
            pass

        def post(self, address, **kwargs):
            captured.append(kwargs["json"].get("stream"))
            return FakeResponse()

    monkeypatch.setattr("utils.client.httpx.Client", FakeHttpClient)
    client = create_client(model_config("http"))

    assert stream_enabled(client) is False
    assert chat_text(
        client, model="http-model", messages=[{"role": "user", "content": "hi"}]
    ) == "ok"
    assert captured == [False]


def test_async_http_stream_parses_sse_when_enabled(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_lines(self):
            for line in [
                'data: {"choices": [{"delta": {"content": "ok"}}]}',
                "data: [DONE]",
            ]:
                yield line

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, *args):
            return False

    class FakeAsyncHttpClient:
        def __init__(self, **kwargs):
            pass

        def stream(self, method, url, **kwargs):
            return FakeStream()

        async def aclose(self):
            pass

    monkeypatch.setattr("utils.client.httpx.AsyncClient", FakeAsyncHttpClient)
    client = create_async_client(model_config("http", stream=True))

    async def run():
        return await chat_text_async(
            client, model="http-model", messages=[{"role": "user", "content": "hi"}]
        )

    assert asyncio.run(run()) == "ok"


def test_async_fallback_switches_to_backup(monkeypatch):
    primary_cfg = model_config()
    primary_cfg["openai"]["MODEL"] = "primary-fallback-4"
    primary_cfg["fallback"] = fallback_config("fallback-4", "https://fallback-4.example/v1")
    primary = AsyncFakeChatClient("primary", fail=True)
    fallback = AsyncFakeChatClient("fallback")

    def build(config, *, max_connections=100, require_multimodal=False):
        return primary if config is primary_cfg else fallback

    monkeypatch.setattr("utils.client._build_async_client", build)
    client = create_async_client(primary_cfg)

    async def run():
        response = await client.chat.completions.create(messages=[])
        await client.close()
        return response

    response = asyncio.run(run())
    assert response.choices[0].message.content == "fallback"
    assert fallback.calls[0]["model"] == "fallback-4"
    assert primary.closed and fallback.closed