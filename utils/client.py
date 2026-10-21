"""OpenAI-compatible and plain HTTP model clients."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping

import httpx
from openai import AsyncOpenAI, OpenAI

logger = logging.getLogger(__name__)


class HttpClientError(RuntimeError):
    """Raised when the configured HTTP chat endpoint cannot be used."""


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
        self.chat = _HttpChat(self)

    def _create(self, **kwargs: Any) -> Any:
        _validate_request(self._http_config, kwargs)
        response = self._http.post(
            str(self._http_config["address"]),
            headers={
                "Authorization": f"Bearer {self._http_config.get('Authentication', '')}",
                "Content-Type": "application/json",
            },
            json=_request_payload(str(self._http_config["MODEL"]), kwargs),
        )
        return _parse_response(response)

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
        self.chat = _AsyncHttpChat(self)

    async def _create(self, **kwargs: Any) -> Any:
        _validate_request(self._http_config, kwargs)
        response = await self._http.post(
            str(self._http_config["address"]),
            headers={
                "Authorization": f"Bearer {self._http_config.get('Authentication', '')}",
                "Content-Type": "application/json",
            },
            json=_request_payload(str(self._http_config["MODEL"]), kwargs),
        )
        return _parse_response(response)

    async def close(self) -> None:
        await self._http.aclose()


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


def create_client(config: Mapping[str, Any], *, require_multimodal: bool = False) -> Any:
    """Create a sync client from one complete model configuration."""
    transport = _transport_config(config)
    if transport.call_type == "http" and require_multimodal and not transport.http.get(
        "supports_multimodal", False
    ):
        logger.warning("HTTP multimodal capability is disabled; falling back to OpenAI")
        return _openai_client(config, asynchronous=False)
    if transport.call_type == "http":
        return HttpClient(config)
    return _openai_client(config, asynchronous=False)


def create_async_client(
    config: Mapping[str, Any],
    *,
    max_connections: int = 100,
    require_multimodal: bool = False,
) -> Any:
    """Create an async client from one complete model configuration."""
    transport = _transport_config(config)
    if transport.call_type == "http" and require_multimodal and not transport.http.get(
        "supports_multimodal", False
    ):
        logger.warning("HTTP multimodal capability is disabled; falling back to OpenAI")
        return _openai_client(config, asynchronous=True)
    if transport.call_type == "http":
        return AsyncHttpClient(config, max_connections=max_connections)
    return _openai_client(config, asynchronous=True)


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


def stream_text(client: Any, prompt: str, model: str = "qwen3-14b"):
    stream = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        stream=True,
    )
    for chunk in stream:
        content = _stream_chunk_content(chunk)
        if content:
            yield content


def stream_image_description(
    client: Any,
    base64_image: str,
    prompt: str = "图片是什么？",
    model: str = "SGGM_VL_27B_R3_6",
):
    image_input = f"data:image/jpeg;base64,{base64_image}"
    if isinstance(client, HttpClient):
        response = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_input}},
                    ],
                }
            ],
            stream=True,
        )
        content = response.choices[0].message.content
        if content:
            yield content
        return
    stream = client.chat.completions.create(
        model=model,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_input}},
            ],
        }],
        stream=True,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    for chunk in stream:
        content = _stream_chunk_content(chunk)
        if content:
            yield content


async def stream_image_description_async(
    client: Any,
    base64_image: str,
    prompt: str = "图片是什么？",
    model: str = "SGGM_VL_27B_R3_6",
):
    image_input = f"data:image/jpeg;base64,{base64_image}"
    if isinstance(client, AsyncHttpClient):
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_input}},
                    ],
                }
            ],
            stream=True,
        )
        content = response.choices[0].message.content
        if content:
            yield content
        return
    stream = await client.chat.completions.create(
        model=model,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_input}},
            ],
        }],
        stream=True,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
    )
    async for chunk in stream:
        content = _stream_chunk_content(chunk)
        if content:
            yield content


async def _collect_stream_async(client: Any, base64_image: str, prompt: str, model_name: str) -> str:
    parts = []
    async for chunk in stream_image_description_async(client, base64_image, prompt, model_name):
        parts.append(chunk)
    return "".join(parts)
