"""OpenAI-compatible and plain HTTP model clients."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping

import httpx
from openai import AsyncOpenAI, OpenAI

logger = logging.getLogger(__name__)


class HttpClientError(RuntimeError):
    """Raised when the configured HTTP chat endpoint cannot be used."""


class HttpStreamUnsupported(HttpClientError):
    """对端明确拒绝流式参数；可安全降级为非流式重试。"""


_STREAM_REJECT_STATUS = {400, 404, 405, 415, 422}


def _stream_chunk_content(chunk: Any) -> str | None:
    """Extract text from a streaming chunk without assuming choices is populated."""
    choices = getattr(chunk, "choices", None)
    if choices is None and isinstance(chunk, Mapping):
        choices = chunk.get("choices")
    if not choices:
        # Some providers emit a final usage/metadata chunk with no choices.
        return None
    if not isinstance(choices, (list, tuple)):
        logger.warning(
            "Ignoring streaming chunk with invalid choices type %s",
            type(choices).__name__,
        )
        return None

    first_choice = choices[0]
    delta = getattr(first_choice, "delta", None)
    if delta is None and isinstance(first_choice, Mapping):
        delta = first_choice.get("delta")
    if delta is None:
        logger.warning("Ignoring streaming chunk without delta: %r", chunk)
        return None

    content = getattr(delta, "content", None)
    if content is None and isinstance(delta, Mapping):
        content = delta.get("content")
    if content is not None and not isinstance(content, str):
        logger.warning(
            "Ignoring streaming chunk with non-text content of type %s",
            type(content).__name__,
        )
        return None
    return content


@dataclass(frozen=True)
class _TransportConfig:
    call_type: str
    openai: Mapping[str, Any]
    http: Mapping[str, Any]


def _transport_config(config: Mapping[str, Any]) -> _TransportConfig:
    call_type = str(config.get("call_type", "openai")).lower()
    if call_type not in {"openai", "http"}:
        raise ValueError(f"Unsupported call_type: {call_type}")
    openai_config = config.get("openai") or {
        "API_KEY": config.get("API_KEY", "dummy"),
        "BASE_URL": config.get("BASE_URL"),
        "MODEL": config.get("MODEL", "gpt-3.5-turbo"),
        "connection_timeout": config.get("connection_timeout", 5.0),
        "process_timeout": config.get("process_timeout", 300.0),
    }
    http_config = config.get("http") or {}
    if call_type == "http":
        missing = [field for field in ("address", "MODEL") if not http_config.get(field)]
        if missing:
            raise ValueError(f"HTTP model configuration missing: {', '.join(missing)}")
    return _TransportConfig(call_type, openai_config, http_config)


def _resolve_value(value: Any) -> Any:
    if not isinstance(value, str) or not value.startswith("${") or not value.endswith("}"):
        return value
    return os.environ.get(value[2:-1], "")


def get_model_name(config: Mapping[str, Any]) -> str:
    """Return the model name belonging to the selected transport."""
    transport = _transport_config(config)
    selected = transport.http if transport.call_type == "http" else transport.openai
    return str(selected.get("MODEL") or config.get("MODEL") or "gpt-3.5-turbo")


class _Breaker:
    """Process-wide circuit breaker keyed by the primary model endpoint."""

    def __init__(self, key: str, failure_threshold: int = 2, cooldown: float = 60.0) -> None:
        self.key = key
        self._failure_threshold = failure_threshold
        self._cooldown = cooldown
        self._failures = 0
        self._opened_at: float | None = None
        self._probe_inflight = False
        self._lock = threading.Lock()

    def allow_primary(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at < self._cooldown:
                return False
            if self._probe_inflight:
                return False
            self._probe_inflight = True
            return True

    def on_success(self) -> None:
        with self._lock:
            was_open = self._opened_at is not None or self._probe_inflight
            self._failures = 0
            self._opened_at = None
            self._probe_inflight = False
        if was_open:
            logger.warning("模型熔断恢复: %s", self.key)

    def on_failure(self) -> None:
        with self._lock:
            was_open = self._opened_at is not None
            self._probe_inflight = False
            just_opened = False
            if was_open:
                self._opened_at = time.monotonic()
            else:
                self._failures += 1
                if self._failures >= self._failure_threshold:
                    self._opened_at = time.monotonic()
                    just_opened = True
            failures = self._failures
        if just_opened:
            logger.warning(
                "模型熔断打开: %s（连续失败 %d 次，冷却 %.0fs）",
                self.key,
                failures,
                self._cooldown,
            )
        elif was_open:
            logger.warning("模型熔断探测失败，重新打开: %s", self.key)


_BREAKERS: dict[str, _Breaker] = {}
_BREAKERS_LOCK = threading.Lock()


def _breaker_for(key: str) -> _Breaker:
    with _BREAKERS_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = _Breaker(key)
            _BREAKERS[key] = breaker
        return breaker


def _breaker_key(config: Mapping[str, Any]) -> str:
    transport = _transport_config(config)
    if transport.call_type == "http":
        return f"http|{transport.http.get('address', '')}|{transport.http.get('MODEL', '')}"
    return f"openai|{transport.openai.get('BASE_URL', '')}|{transport.openai.get('MODEL', '')}"


def _ensure_matching_transport(primary: Mapping[str, Any], fallback: Mapping[str, Any]) -> None:
    primary_type = _transport_config(primary).call_type
    fallback_type = _transport_config(fallback).call_type
    if primary_type != fallback_type:
        raise ValueError(
            f"fallback call_type ({fallback_type}) must match primary call_type ({primary_type})"
        )


def _timeout(config: Mapping[str, Any]) -> httpx.Timeout:
    return httpx.Timeout(
        float(config.get("process_timeout", 300.0)),
        connect=float(config.get("connection_timeout", 5.0)),
    )


def _contains_image(messages: Any) -> bool:
    if not isinstance(messages, list):
        return False
    return any(
        isinstance(part, Mapping)
        and part.get("type") in {"image_url", "image", "image_base64"}
        for message in messages
        if isinstance(message, Mapping)
        for content in (message.get("content"),)
        if isinstance(content, list)
        for part in content
    )


def _as_completion(data: Mapping[str, Any]) -> Any:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise HttpClientError(
            "HTTP response must contain choices[0].message.content"
        ) from exc
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _http_stream_chunk(data: Mapping[str, Any]) -> Any:
    """把 OpenAI 兼容的 SSE JSON 块转成与 SDK chunk 同构的对象。"""
    choices = []
    for choice in data.get("choices") or []:
        if not isinstance(choice, Mapping):
            continue
        delta = choice.get("delta")
        delta = delta if isinstance(delta, Mapping) else {}
        choices.append(
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=delta.get("content"),
                    reasoning_content=delta.get("reasoning_content"),
                    reasoning=delta.get("reasoning"),
                ),
                finish_reason=choice.get("finish_reason"),
            )
        )
    return SimpleNamespace(choices=choices)


def _http_stream_chunk_from_text(text: str) -> Any:
    return _http_stream_chunk({"choices": [{"delta": {"content": text}}]})


def _sse_data(line: str) -> str | None:
    line = line.strip()
    if not line.startswith("data:"):
        return None
    return line[len("data:"):].strip()


def _iter_sse_payloads(body: str) -> Any:
    for line in body.splitlines():
        data = _sse_data(line)
        if data is None or data == "[DONE]":
            continue
        try:
            yield json.loads(data)
        except ValueError:
            continue


def _customize_multimodal_messages(messages: Any) -> Any:
    if not isinstance(messages, list):
        return messages
    customized = []
    for message in messages:
        if not isinstance(message, Mapping) or not isinstance(
            message.get("content"), list
        ):
            customized.append(message)
            continue
        content = []
        for part in message["content"]:
            if (
                isinstance(part, Mapping)
                and part.get("type") == "image_url"
                and isinstance(part.get("image_url"), Mapping)
            ):
                content.append(
                    {
                        "type": "image_base64",
                        "image": part["image_url"].get("url", ""),
                    }
                )
            else:
                content.append(part)
        customized.append({**message, "content": content})
    return customized


def _request_payload(model: str, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    payload = {key: value for key, value in kwargs.items() if value is not None}
    payload["model"] = model
    extra_body = payload.pop("extra_body", None)
    if isinstance(extra_body, Mapping):
        payload.update(extra_body)
    if _contains_image(payload.get("messages")):
        payload["messages"] = _customize_multimodal_messages(payload["messages"])
        payload.update(
            {
                "stream": False,
                "temperature": 0.9,
                "top_p": 0.8,
                "presence_penalty": 1,
            }
        )
    return payload


def _validate_request(config: Mapping[str, Any], kwargs: Mapping[str, Any]) -> None:
    has_image = _contains_image(kwargs.get("messages"))
    if kwargs.get("stream") and not has_image and not config.get("supports_stream", False):
        raise HttpClientError(
            "HTTP streaming is not implemented; use an explicit streaming adapter"
        )
    if has_image and not config.get("supports_multimodal", False):
        raise HttpClientError("HTTP transport does not support multimodal messages")


def _parse_response(response: Any) -> Any:
    if not 200 <= response.status_code < 300:
        raise HttpClientError(f"HTTP chat request failed with status {response.status_code}")
    try:
        data = response.json()
    except (ValueError, TypeError) as exc:
        raise HttpClientError("HTTP response is not valid JSON") from exc
    return _as_completion(data)


class _HttpCompletions:
    def __init__(self, client: "HttpClient") -> None:
        self._client = client

    def create(self, **kwargs: Any) -> Any:
        return self._client._create(**kwargs)


class _HttpChat:
    def __init__(self, client: "HttpClient") -> None:
        self.completions = _HttpCompletions(client)


class HttpClient:
    """Synchronous client exposing the subset used by chat processing code."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        self._http_config = _transport_config(config).http
        self._http = httpx.Client(timeout=_timeout(self._http_config))
        self._http_transport = True
        self.chat = _HttpChat(self)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._http_config.get('Authentication', '')}",
            "Content-Type": "application/json",
        }

    def _create(self, **kwargs: Any) -> Any:
        _validate_request(self._http_config, kwargs)
        payload = _request_payload(str(self._http_config["MODEL"]), kwargs)
        if payload.get("stream"):
            return self._stream(payload)
        response = self._http.post(
            str(self._http_config["address"]),
            headers=self._headers(),
            json=payload,
        )
        return _parse_response(response)

    def _stream(self, payload: Mapping[str, Any]) -> Any:
        """流式请求；对端忽略 stream 时合成单 chunk，保证调用方迭代语义不变。"""
        address = str(self._http_config["address"])
        with self._http.stream(
            "POST", address, headers=self._headers(), json=payload
        ) as response:
            if response.status_code in _STREAM_REJECT_STATUS:
                response.read()
                raise HttpStreamUnsupported(
                    f"streaming rejected with status {response.status_code}"
                )
            if not 200 <= response.status_code < 300:
                response.read()
                raise HttpClientError(
                    f"HTTP chat request failed with status {response.status_code}"
                )
            if "text/event-stream" not in response.headers.get("content-type", ""):
                body = response.read().decode("utf-8", errors="replace")
                try:
                    completion = _as_completion(json.loads(body))
                except (ValueError, HttpClientError) as exc:
                    payloads = list(_iter_sse_payloads(body))
                    if not payloads:
                        raise HttpClientError(
                            "HTTP streaming response is not valid SSE or JSON"
                        ) from exc
                    for item in payloads:
                        yield _http_stream_chunk(item)
                    return
                yield _http_stream_chunk_from_text(
                    completion.choices[0].message.content
                )
                return
            for line in response.iter_lines():
                data = _sse_data(line)
                if data is None:
                    continue
                if data == "[DONE]":
                    return
                try:
                    item = json.loads(data)
                except ValueError:
                    continue
                yield _http_stream_chunk(item)

    def close(self) -> None:
        self._http.close()


class _AsyncHttpCompletions:
    def __init__(self, client: "AsyncHttpClient") -> None:
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        return await self._client._create(**kwargs)


class _AsyncHttpChat:
    def __init__(self, client: "AsyncHttpClient") -> None:
        self.completions = _AsyncHttpCompletions(client)


class AsyncHttpClient:
    """Asynchronous HTTP client with explicit connection-pool ownership."""

    def __init__(self, config: Mapping[str, Any], max_connections: int = 100) -> None:
        self._http_config = _transport_config(config).http
        self._http = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=max_connections,
                max_keepalive_connections=min(max_connections, 20),
            ),
            timeout=_timeout(self._http_config),
        )
        self._http_transport = True
        self.chat = _AsyncHttpChat(self)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._http_config.get('Authentication', '')}",
            "Content-Type": "application/json",
        }

    async def _create(self, **kwargs: Any) -> Any:
        _validate_request(self._http_config, kwargs)
        payload = _request_payload(str(self._http_config["MODEL"]), kwargs)
        if payload.get("stream"):
            return self._stream(payload)
        response = await self._http.post(
            str(self._http_config["address"]),
            headers=self._headers(),
            json=payload,
        )
        return _parse_response(response)

    async def _stream(self, payload: Mapping[str, Any]) -> Any:
        """流式请求；对端忽略 stream 时合成单 chunk，保证调用方迭代语义不变。"""
        address = str(self._http_config["address"])
        async with self._http.stream(
            "POST", address, headers=self._headers(), json=payload
        ) as response:
            if response.status_code in _STREAM_REJECT_STATUS:
                await response.aread()
                raise HttpStreamUnsupported(
                    f"streaming rejected with status {response.status_code}"
                )
            if not 200 <= response.status_code < 300:
                await response.aread()
                raise HttpClientError(
                    f"HTTP chat request failed with status {response.status_code}"
                )
            if "text/event-stream" not in response.headers.get("content-type", ""):
                body = (await response.aread()).decode("utf-8", errors="replace")
                try:
                    completion = _as_completion(json.loads(body))
                except (ValueError, HttpClientError) as exc:
                    payloads = list(_iter_sse_payloads(body))
                    if not payloads:
                        raise HttpClientError(
                            "HTTP streaming response is not valid SSE or JSON"
                        ) from exc
                    for item in payloads:
                        yield _http_stream_chunk(item)
                    return
                yield _http_stream_chunk_from_text(
                    completion.choices[0].message.content
                )
                return
            async for line in response.aiter_lines():
                data = _sse_data(line)
                if data is None:
                    continue
                if data == "[DONE]":
                    return
                try:
                    item = json.loads(data)
                except ValueError:
                    continue
                yield _http_stream_chunk(item)

    async def close(self) -> None:
        await self._http.aclose()


class _FallbackCompletions:
    def __init__(self, client: "_FallbackClient") -> None:
        self._client = client

    def create(self, **kwargs: Any) -> Any:
        return self._client._create(**kwargs)


class _FallbackChat:
    def __init__(self, client: "_FallbackClient") -> None:
        self.completions = _FallbackCompletions(client)


class _FallbackClient:
    """Sync client that retries a failed primary call on the fallback endpoint."""

    def __init__(
        self,
        primary: Any,
        fallback: Any,
        primary_model: str,
        fallback_model: str,
        breaker: _Breaker,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._breaker = breaker
        self._http_transport = bool(getattr(primary, "_http_transport", False))
        self._stream_enabled = getattr(primary, "_stream_enabled", True)
        self.chat = _FallbackChat(self)
        responses = getattr(primary, "responses", None)
        if responses is not None:
            self.responses = responses

    def _create(self, **kwargs: Any) -> Any:
        last_error: Exception | None = None
        if self._breaker.allow_primary():
            try:
                response = self._primary.chat.completions.create(
                    **{**kwargs, "model": self._primary_model}
                )
            except Exception as exc:  # noqa: BLE001 - any provider error triggers fallback
                self._breaker.on_failure()
                last_error = exc
                logger.warning("主模型调用失败，切换备用模型: %s | %r", self._breaker.key, exc)
            else:
                self._breaker.on_success()
                return response
        else:
            logger.info("主模型处于熔断冷却期，直接使用备用模型: %s", self._breaker.key)

        try:
            return self._fallback.chat.completions.create(
                **{**kwargs, "model": self._fallback_model}
            )
        except Exception as exc:
            if last_error is not None:
                raise exc from last_error
            raise

    def close(self) -> None:
        self._primary.close()
        self._fallback.close()


class _AsyncFallbackCompletions:
    def __init__(self, client: "_AsyncFallbackClient") -> None:
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        return await self._client._create(**kwargs)


class _AsyncFallbackChat:
    def __init__(self, client: "_AsyncFallbackClient") -> None:
        self.completions = _AsyncFallbackCompletions(client)


class _AsyncFallbackClient:
    """Async client that retries a failed primary call on the fallback endpoint."""

    def __init__(
        self,
        primary: Any,
        fallback: Any,
        primary_model: str,
        fallback_model: str,
        breaker: _Breaker,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._primary_model = primary_model
        self._fallback_model = fallback_model
        self._breaker = breaker
        self._http_transport = bool(getattr(primary, "_http_transport", False))
        self._stream_enabled = getattr(primary, "_stream_enabled", True)
        self.chat = _AsyncFallbackChat(self)
        responses = getattr(primary, "responses", None)
        if responses is not None:
            self.responses = responses

    async def _create(self, **kwargs: Any) -> Any:
        last_error: Exception | None = None
        if self._breaker.allow_primary():
            try:
                response = await self._primary.chat.completions.create(
                    **{**kwargs, "model": self._primary_model}
                )
            except Exception as exc:  # noqa: BLE001 - any provider error triggers fallback
                self._breaker.on_failure()
                last_error = exc
                logger.warning("主模型调用失败，切换备用模型: %s | %r", self._breaker.key, exc)
            else:
                self._breaker.on_success()
                return response
        else:
            logger.info("主模型处于熔断冷却期，直接使用备用模型: %s", self._breaker.key)

        try:
            return await self._fallback.chat.completions.create(
                **{**kwargs, "model": self._fallback_model}
            )
        except Exception as exc:
            if last_error is not None:
                raise exc from last_error
            raise

    async def close(self) -> None:
        await self._primary.close()
        await self._fallback.close()


def _openai_client(config: Mapping[str, Any], *, asynchronous: bool) -> Any:
    transport = _transport_config(config).openai
    client_type = AsyncOpenAI if asynchronous else OpenAI
    kwargs = {
        "base_url": transport.get("BASE_URL"),
        "api_key": _resolve_value(transport.get("API_KEY", "dummy")) or "dummy",
        "timeout": _timeout(transport),
    }
    if asynchronous:
        kwargs["http_client"] = httpx.AsyncClient(timeout=_timeout(transport))
    return client_type(**kwargs)


def _build_sync_client(config: Mapping[str, Any], *, require_multimodal: bool = False) -> Any:
    transport = _transport_config(config)
    if transport.call_type == "http" and require_multimodal and not transport.http.get(
        "supports_multimodal", False
    ):
        logger.warning("HTTP multimodal capability is disabled; falling back to OpenAI")
        return _openai_client(config, asynchronous=False)
    if transport.call_type == "http":
        client = HttpClient(config)
        client._stream_enabled = bool(transport.http.get("supports_stream", False))
        return client
    client = _openai_client(config, asynchronous=False)
    client._stream_enabled = True  # openai 通道仅本地测试，保持流式
    return client


def _build_async_client(
    config: Mapping[str, Any],
    *,
    max_connections: int = 100,
    require_multimodal: bool = False,
) -> Any:
    transport = _transport_config(config)
    if transport.call_type == "http" and require_multimodal and not transport.http.get(
        "supports_multimodal", False
    ):
        logger.warning("HTTP multimodal capability is disabled; falling back to OpenAI")
        return _openai_client(config, asynchronous=True)
    if transport.call_type == "http":
        client = AsyncHttpClient(config, max_connections=max_connections)
        client._stream_enabled = bool(transport.http.get("supports_stream", False))
        return client
    client = _openai_client(config, asynchronous=True)
    client._stream_enabled = True  # openai 通道仅本地测试，保持流式
    return client


def create_client(config: Mapping[str, Any], *, require_multimodal: bool = False) -> Any:
    """Create a sync client; uses ``config['fallback']`` when the primary fails."""
    fallback_config = config.get("fallback")
    if not fallback_config:
        return _build_sync_client(config, require_multimodal=require_multimodal)
    _ensure_matching_transport(config, fallback_config)
    primary = _build_sync_client(config, require_multimodal=require_multimodal)
    fallback = _build_sync_client(fallback_config, require_multimodal=require_multimodal)
    return _FallbackClient(
        primary,
        fallback,
        get_model_name(config),
        get_model_name(fallback_config),
        _breaker_for(_breaker_key(config)),
    )


def create_async_client(
    config: Mapping[str, Any],
    *,
    max_connections: int = 100,
    require_multimodal: bool = False,
) -> Any:
    """Create an async client; uses ``config['fallback']`` when the primary fails."""
    fallback_config = config.get("fallback")
    if not fallback_config:
        return _build_async_client(
            config,
            max_connections=max_connections,
            require_multimodal=require_multimodal,
        )
    _ensure_matching_transport(config, fallback_config)
    primary = _build_async_client(
        config,
        max_connections=max_connections,
        require_multimodal=require_multimodal,
    )
    fallback = _build_async_client(
        fallback_config,
        max_connections=max_connections,
        require_multimodal=require_multimodal,
    )
    return _AsyncFallbackClient(
        primary,
        fallback,
        get_model_name(config),
        get_model_name(fallback_config),
        _breaker_for(_breaker_key(config)),
    )


def create_legacy_client(
    base_url: str,
    api_key: str = "dummy",
    model_name: str = "gpt-3.5-turbo",
    connect_timeout: float = 5.0,
    read_timeout: float = 300.0,
) -> OpenAI:
    """Compatibility helper for scripts that still pass individual fields."""
    return _openai_client(
        {
            "openai": {
                "BASE_URL": base_url,
                "API_KEY": api_key,
                "MODEL": model_name,
                "connection_timeout": connect_timeout,
                "process_timeout": read_timeout,
            }
        },
        asynchronous=False,
    )


def stream_enabled(client: Any) -> bool:
    """该 client 当前是否允许流式调用（http 读 http.supports_stream，openai 恒为 True）。"""
    return bool(getattr(client, "_stream_enabled", True))


def iter_text(client: Any, *, model: str, messages: Any, extra_body: Any = None):
    """统一文本调用入口：流式可用则逐块产出，否则一次性产出完整文本。

    对端明确拒绝流式（HttpStreamUnsupported）时自动降级为非流式，
    并把该 client 标记为非流式（进程内粘滞）。
    """
    want_stream = stream_enabled(client) and not (
        getattr(client, "_http_transport", False) and _contains_image(messages)
    )
    if want_stream:
        kwargs: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
        if extra_body is not None:
            kwargs["extra_body"] = extra_body
        try:
            for chunk in client.chat.completions.create(**kwargs):
                content = _stream_chunk_content(chunk)
                if content:
                    yield content
            return
        except HttpStreamUnsupported as exc:
            logger.warning("对端不支持流式，自动降级为非流式: %r", exc)
            client._stream_enabled = False
    kwargs = {"model": model, "messages": messages, "stream": False}
    if extra_body is not None:
        kwargs["extra_body"] = extra_body
    response = client.chat.completions.create(**kwargs)
    content = response.choices[0].message.content
    if content:
        yield content


async def iter_text_async(client: Any, *, model: str, messages: Any, extra_body: Any = None):
    """iter_text 的异步版本。"""
    want_stream = stream_enabled(client) and not (
        getattr(client, "_http_transport", False) and _contains_image(messages)
    )
    if want_stream:
        kwargs: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
        if extra_body is not None:
            kwargs["extra_body"] = extra_body
        try:
            stream = await client.chat.completions.create(**kwargs)
            async for chunk in stream:
                content = _stream_chunk_content(chunk)
                if content:
                    yield content
            return
        except HttpStreamUnsupported as exc:
            logger.warning("对端不支持流式，自动降级为非流式: %r", exc)
            client._stream_enabled = False
    kwargs = {"model": model, "messages": messages, "stream": False}
    if extra_body is not None:
        kwargs["extra_body"] = extra_body
    response = await client.chat.completions.create(**kwargs)
    content = response.choices[0].message.content
    if content:
        yield content


def chat_text(client: Any, *, model: str, messages: Any, extra_body: Any = None) -> str:
    return "".join(
        iter_text(client, model=model, messages=messages, extra_body=extra_body)
    )


async def chat_text_async(
    client: Any, *, model: str, messages: Any, extra_body: Any = None
) -> str:
    parts = []
    async for part in iter_text_async(
        client, model=model, messages=messages, extra_body=extra_body
    ):
        parts.append(part)
    return "".join(parts)


def stream_text(client: Any, prompt: str, model: str = "qwen3-14b"):
    yield from iter_text(
        client, model=model, messages=[{"role": "user", "content": prompt}]
    )


def _image_messages(base64_image: str, prompt: str) -> list[dict[str, Any]]:
    image_input = f"data:image/jpeg;base64,{base64_image}"
    return [{
        "role": "user",
        "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_input}},
        ],
    }]


def stream_image_description(
    client: Any,
    base64_image: str,
    prompt: str = "图片是什么？",
    model: str = "SGGM_VL_27B_R3_6",
):
    extra_body = None if getattr(client, "_http_transport", False) else {
        "chat_template_kwargs": {"enable_thinking": False}
    }
    yield from iter_text(
        client,
        model=model,
        messages=_image_messages(base64_image, prompt),
        extra_body=extra_body,
    )


async def stream_image_description_async(
    client: Any,
    base64_image: str,
    prompt: str = "图片是什么？",
    model: str = "SGGM_VL_27B_R3_6",
):
    extra_body = None if getattr(client, "_http_transport", False) else {
        "chat_template_kwargs": {"enable_thinking": False}
    }
    async for part in iter_text_async(
        client,
        model=model,
        messages=_image_messages(base64_image, prompt),
        extra_body=extra_body,
    ):
        yield part


async def _collect_stream_async(client: Any, base64_image: str, prompt: str, model_name: str) -> str:
    parts = []
    async for chunk in stream_image_description_async(client, base64_image, prompt, model_name):
        parts.append(chunk)
    return "".join(parts)
