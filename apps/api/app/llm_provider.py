import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
import httpx

from .config import get_settings
from .services.prompt_builder import CANONICAL_PROMPT_MARKER

log = logging.getLogger("aipal.llm")
settings = get_settings()


class LLMProviderError(RuntimeError):
    def __init__(self, reason_code: str, message: str):
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class LLMProviderStatus:
    configured_provider: str
    active_provider: str | None
    active_model: str | None
    provider_ready: bool
    fallback_active: bool
    fallback_reason: str | None
    streaming_supported: bool
    api_base_url: str | None
    timeout_seconds: float
    retry_policy: str
    secret_configured: bool


def provider_status() -> LLMProviderStatus:
    provider = (settings.llm_provider or "").strip().lower() or "ollama"
    if provider == "deepseek":
        ready = bool(settings.deepseek_api_key)
        return LLMProviderStatus(
            configured_provider=provider,
            active_provider="deepseek" if ready else None,
            active_model=settings.deepseek_model if ready else None,
            provider_ready=ready,
            fallback_active=not ready,
            fallback_reason=None if ready else "provider_not_configured",
            streaming_supported=True,
            api_base_url=settings.deepseek_api_base.rstrip("/"),
            timeout_seconds=settings.deepseek_timeout_seconds,
            retry_policy="single_attempt_no_retry",
            secret_configured=ready,
        )
    if provider in {"openai", "openai_compatible"}:
        ready = bool(settings.openai_api_key)
        return LLMProviderStatus(
            configured_provider=provider,
            active_provider=provider if ready else None,
            active_model=settings.openai_model if ready else None,
            provider_ready=ready,
            fallback_active=not ready,
            fallback_reason=None if ready else "provider_not_configured",
            streaming_supported=True,
            api_base_url=settings.openai_base_url.rstrip("/"),
            timeout_seconds=settings.openai_timeout_seconds,
            retry_policy="single_attempt_no_retry",
            secret_configured=ready,
        )
    if provider == "ollama":
        return LLMProviderStatus(
            configured_provider=provider,
            active_provider="ollama",
            active_model=settings.ollama_model,
            provider_ready=True,
            fallback_active=False,
            fallback_reason=None,
            streaming_supported=True,
            api_base_url=settings.ollama_base_url.rstrip("/"),
            timeout_seconds=settings.ollama_timeout_seconds,
            retry_policy="single_attempt_no_retry",
            secret_configured=False,
        )
    return LLMProviderStatus(
        configured_provider=provider,
        active_provider=None,
        active_model=None,
        provider_ready=False,
        fallback_active=True,
        fallback_reason="provider_not_configured",
        streaming_supported=False,
        api_base_url=None,
        timeout_seconds=0,
        retry_policy="single_attempt_no_retry",
        secret_configured=False,
    )


def _require_provider_ready(status: LLMProviderStatus) -> None:
    if not status.provider_ready or status.active_provider is None:
        raise LLMProviderError(
            status.fallback_reason or "provider_initialization_failed",
            f"LLM provider '{status.configured_provider}' is not ready",
        )


def _reason_for_http_status(status_code: int, *, streaming: bool = False) -> str:
    if status_code in {401, 403}:
        return "provider_authentication_failed"
    if status_code == 402:
        return "provider_insufficient_balance"
    if status_code == 429:
        return "provider_rate_limited"
    if 500 <= status_code:
        return "provider_stream_failed" if streaming else "provider_connection_failed"
    return "provider_stream_failed" if streaming else "provider_invalid_response"


async def llm_chat(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
    response_schema: dict | None = None,
) -> str:
    messages = _validated_messages(messages)
    status = provider_status()
    _require_provider_ready(status)
    provider = status.active_provider
    try:
        if provider in {"openai", "openai_compatible"} and settings.openai_api_key:
            return await _openai_chat(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                response_schema=response_schema,
            )
        if provider == "deepseek" and settings.deepseek_api_key:
            return await _deepseek_chat(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                response_schema=response_schema,
            )
        if provider == "ollama":
            return await _ollama_chat(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
                response_schema=response_schema,
            )
        raise LLMProviderError(
            "provider_not_configured",
            f"Unsupported LLM provider: {status.configured_provider}",
        )
    except LLMProviderError:
        raise
    except httpx.TimeoutException as exc:
        log.exception("LLM provider timed out")
        raise LLMProviderError("provider_timeout", "LLM provider timed out") from exc
    except httpx.HTTPStatusError as exc:
        reason = _reason_for_http_status(exc.response.status_code)
        log.exception("LLM provider returned an error")
        raise LLMProviderError(reason, "LLM provider returned an error") from exc
    except (httpx.HTTPError, OSError) as exc:
        log.exception("LLM provider unavailable")
        raise LLMProviderError("provider_connection_failed", "LLM provider unavailable") from exc


async def llm_chat_stream(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
) -> AsyncIterator[str]:
    messages = _validated_messages(messages)
    status = provider_status()
    _require_provider_ready(status)
    provider = status.active_provider
    try:
        if provider in {"openai", "openai_compatible"} and settings.openai_api_key:
            async for chunk in _openai_chat_stream(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            ):
                yield chunk
            return
        if provider == "deepseek" and settings.deepseek_api_key:
            async for chunk in _deepseek_chat_stream(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            ):
                yield chunk
            return
        if provider == "ollama":
            async for chunk in _ollama_chat_stream(
                messages,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            ):
                yield chunk
            return
        raise LLMProviderError(
            "provider_not_configured",
            f"Unsupported LLM provider: {status.configured_provider}",
        )
    except LLMProviderError:
        raise
    except httpx.TimeoutException as exc:
        log.exception("Streaming LLM provider timed out")
        raise LLMProviderError("provider_timeout", "Streaming LLM provider timed out") from exc
    except httpx.HTTPStatusError as exc:
        reason = _reason_for_http_status(exc.response.status_code, streaming=True)
        log.exception("Streaming LLM provider returned an error")
        raise LLMProviderError(reason, "Streaming LLM provider returned an error") from exc
    except (httpx.HTTPError, OSError) as exc:
        log.exception("Streaming LLM provider unavailable")
        raise LLMProviderError("provider_stream_failed", "Streaming LLM provider unavailable") from exc
async def _deepseek_chat(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
    response_schema: dict | None = None,
) -> str:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.deepseek_timeout_seconds
    ) as client:
        payload = {
            "model": settings.deepseek_model,
            "messages": messages,
            "max_tokens": max_tokens or settings.deepseek_max_tokens,
            "temperature": 0.25,
        }
        if response_schema is not None:
            payload["response_format"] = {"type": "json_object"}
        resp = await client.post(
            f"{settings.deepseek_api_base.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.deepseek_api_key}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


async def _deepseek_chat_stream(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
) -> AsyncIterator[str]:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.deepseek_timeout_seconds
    ) as client:
        async with client.stream(
            "POST",
            f"{settings.deepseek_api_base.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.deepseek_api_key}"},
            json={
                "model": settings.deepseek_model,
                "messages": messages,
                "max_tokens": max_tokens or settings.deepseek_max_tokens,
                "temperature": 0.25,
                "stream": True,
            },
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    break
                try:
                    data = json.loads(payload)
                    delta = data["choices"][0].get("delta", {}).get("content")
                    if delta:
                        yield delta
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue


async def _openai_chat(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
    response_schema: dict | None = None,
) -> str:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.openai_timeout_seconds
    ) as client:
        payload = {
            "model": settings.openai_model,
            "messages": messages,
            "max_tokens": max_tokens or settings.openai_max_tokens,
        }
        if response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "aipal_reasoning_decision",
                    "strict": True,
                    "schema": response_schema,
                },
            }
        resp = await client.post(
            f"{settings.openai_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.openai_api_key}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]


async def _openai_chat_stream(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
) -> AsyncIterator[str]:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.openai_timeout_seconds
    ) as client:
        async with client.stream(
            "POST",
            f"{settings.openai_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.openai_api_key}"},
            json={
                "model": settings.openai_model,
                "messages": messages,
                "max_tokens": max_tokens or settings.openai_max_tokens,
                "stream": True,
            },
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if payload == "[DONE]":
                    break
                try:
                    data = json.loads(payload)
                    delta = data["choices"][0].get("delta", {}).get("content")
                    if delta:
                        yield delta
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue


async def llm_chat_json(messages: list[dict[str, str]]) -> dict:
    import re

    text = await llm_chat(messages)
    text = text.strip()
    if m := re.search(r"\{[\s\S]*\}", text):
        text = m.group(0)
    return json.loads(text)


async def _ollama_chat(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
    response_schema: dict | None = None,
) -> str:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.ollama_timeout_seconds
    ) as client:
        payload = {
            "model": settings.ollama_model,
            "messages": messages,
            "stream": False,
            "options": {
                "num_predict": max_tokens or max(48, settings.ollama_num_predict),
                "temperature": settings.ollama_temperature,
            },
        }
        if response_schema is not None:
            payload["format"] = response_schema
        resp = await client.post(
            f"{settings.ollama_base_url}/api/chat",
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()["message"]["content"]


async def _ollama_chat_stream(
    messages: list[dict[str, str]],
    *,
    max_tokens: int | None = None,
    timeout_seconds: float | None = None,
) -> AsyncIterator[str]:
    async with httpx.AsyncClient(
        timeout=timeout_seconds or settings.ollama_timeout_seconds
    ) as client:
        async with client.stream(
            "POST",
            f"{settings.ollama_base_url}/api/chat",
            json={
                "model": settings.ollama_model,
                "messages": messages,
                "stream": True,
                "options": {
                    "num_predict": max_tokens or max(48, settings.ollama_num_predict),
                    "temperature": settings.ollama_temperature,
                },
            },
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                content = str((payload.get("message") or {}).get("content") or "")
                if content:
                    yield content
                if payload.get("done"):
                    break


def _validated_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Reject any call that bypasses the canonical prompt authority."""
    system_indexes = [
        index for index, message in enumerate(messages) if message.get("role") == "system"
    ]
    if system_indexes != [0]:
        raise ValueError("LLM messages require exactly one leading system prompt")
    if len(messages) < 2 or not str(messages[0].get("content") or "").strip():
        raise ValueError("LLM messages require a non-empty canonical prompt envelope")
    if CANONICAL_PROMPT_MARKER not in str(messages[0]["content"]):
        raise ValueError("LLM system message was not produced by the canonical prompt builder")
    return messages
