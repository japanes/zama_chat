"""Thin client over the official `openai` SDK.

- OpenAIGatewayBackend: the Vercel AI Gateway (AI_PROVIDER=gateway);
- OpenAIDirectBackend: OpenAI itself (AI_PROVIDER=openai). Requests are built in the
  Gateway form, so it rewrites them: `openai/gpt-…` → `gpt-…`, `reasoning.effort` →
  `reasoning_effort`, no `providerOptions`, `max_tokens` → `max_completion_tokens`.
  A model of another provider (anthropic/…) fails as a bad request: the role's fallback
  model is tried next.

`ChatBackend` is the seam tests replace with a fake: it takes a plain request and
returns the raw response dict.
"""

from typing import TYPE_CHECKING, Any, Protocol

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

if TYPE_CHECKING:
    from app.settings import Settings


class LLMTransportError(Exception):
    """Network / timeout / 5xx / 429 — worth a retry or a fallback model."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class LLMRequestError(Exception):
    """4xx (bad request, unknown model…) — a retry will not help."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ChatBackend(Protocol):
    async def chat(self, request: dict[str, Any], *, timeout: float) -> dict[str, Any]: ...

    async def embed(self, model: str, inputs: list[str], *, timeout: float) -> dict[str, Any]: ...


class OpenAIGatewayBackend:
    def __init__(self, base_url: str, api_key: str, http: httpx.AsyncClient | None = None) -> None:
        self.client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key or "missing",
            max_retries=0,  # retries are ours (LLMService), with logging per attempt
            http_client=http,
        )

    async def chat(self, request: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        request = dict(request)
        extra_body: dict[str, Any] = {}
        # Gateway-only fields go through extra_body (not in the SDK types)
        for key in ("reasoning", "providerOptions"):
            if key in request:
                extra_body[key] = request.pop(key)
        try:
            completion = await self.client.chat.completions.create(
                **request, extra_body=extra_body or None, timeout=timeout
            )
        except (APITimeoutError, APIConnectionError) as exc:
            raise LLMTransportError(type(exc).__name__) from exc
        except APIStatusError as exc:
            message = _error_message(exc)
            if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                raise LLMTransportError(message, status=exc.status_code) from exc
            raise LLMRequestError(message, status=exc.status_code) from exc
        return completion.model_dump(mode="json", exclude_none=False)

    async def embed(self, model: str, inputs: list[str], *, timeout: float) -> dict[str, Any]:
        try:
            result = await self.client.embeddings.create(model=model, input=inputs, timeout=timeout)
        except (APITimeoutError, APIConnectionError) as exc:
            raise LLMTransportError(type(exc).__name__) from exc
        except APIStatusError as exc:
            message = _error_message(exc)
            if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                raise LLMTransportError(message, status=exc.status_code) from exc
            raise LLMRequestError(message, status=exc.status_code) from exc
        return result.model_dump(mode="json")

    async def close(self) -> None:
        await self.client.close()


GATEWAY_OPENAI_PREFIX = "openai/"


def openai_model(name: str) -> str:
    """A Gateway model name → the OpenAI one: openai/gpt-6-luna → gpt-6-luna."""
    if name.startswith(GATEWAY_OPENAI_PREFIX):
        return name.removeprefix(GATEWAY_OPENAI_PREFIX)
    if "/" in name:
        raise LLMRequestError(f"{name}: with AI_PROVIDER=openai only openai/… models work")
    return name


def to_openai_request(request: dict[str, Any]) -> dict[str, Any]:
    """A request in the Gateway form → the same request for OpenAI directly."""
    request = dict(request)
    request.pop("providerOptions", None)
    request["model"] = openai_model(request["model"])
    reasoning = request.pop("reasoning", None)
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        request["reasoning_effort"] = reasoning["effort"]
    if "max_tokens" in request:
        request["max_completion_tokens"] = request.pop("max_tokens")
    return request


class OpenAIDirectBackend(OpenAIGatewayBackend):
    """OpenAI without the Gateway; the cost of a call is counted by the model prices in
    the DB (OpenAI does not return it)."""

    async def chat(self, request: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        return await super().chat(to_openai_request(request), timeout=timeout)

    async def embed(self, model: str, inputs: list[str], *, timeout: float) -> dict[str, Any]:
        return await super().embed(openai_model(model), inputs, timeout=timeout)


def make_backend(settings: "Settings") -> OpenAIGatewayBackend:
    if settings.ai_provider == "openai":
        return OpenAIDirectBackend(
            settings.openai_base_url, settings.openai_api_key.get_secret_value()
        )
    return OpenAIGatewayBackend(
        settings.ai_gateway_url, settings.ai_gateway_api_key.get_secret_value()
    )


def _error_message(exc: APIStatusError) -> str:
    try:
        body = exc.response.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and err.get("message"):
            return f"{exc.status_code}: {err['message']}"[:500]
    except Exception:
        pass
    return f"{exc.status_code}: {exc.message}"[:500]
