"""AI_PROVIDER=openai: LLM and embeddings go to OpenAI directly, requests are rewritten
from the Gateway form; the admin catalog keeps only openai/… models."""

import json
from typing import Any

import httpx
import pytest

from app.llm.gateway_catalog import GatewayCatalog
from app.llm.openai_client import (
    LLMRequestError,
    OpenAIDirectBackend,
    OpenAIGatewayBackend,
    make_backend,
    openai_model,
    to_openai_request,
)
from app.settings import Settings

KEY = "sk-test-direct"

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "gpt-6-luna",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "OK"},
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
}

EMBEDDING = {
    "object": "list",
    "model": "text-embedding-3-small",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 1, "total_tokens": 1},
}


class OpenAI:
    """MockTransport handler: records requests, answers like OpenAI."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = EMBEDDING if request.url.path.endswith("/embeddings") else COMPLETION
        return httpx.Response(200, json=body)

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)


def direct(openai: OpenAI) -> OpenAIDirectBackend:
    http = httpx.AsyncClient(transport=httpx.MockTransport(openai))
    return OpenAIDirectBackend("https://api.openai.com/v1", KEY, http)


# --- request rewrite ---------------------------------------------------------------------


def test_model_names():
    assert openai_model("openai/gpt-6-luna") == "gpt-6-luna"
    assert openai_model("gpt-6-luna") == "gpt-6-luna"
    with pytest.raises(LLMRequestError):
        openai_model("anthropic/claude-x")


def test_gateway_request_becomes_openai_request():
    request = {
        "model": "openai/gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning": {"effort": "none"},
        "providerOptions": {"gateway": {"only": ["openai"]}},
        "max_tokens": 50,
        "temperature": 0.2,
    }
    original = dict(request)
    assert to_openai_request(request) == {
        "model": "gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "none",
        "max_completion_tokens": 50,
        "temperature": 0.2,
    }
    assert request == original  # the caller's request (logged as is) is not changed


def test_no_reasoning_no_effort():
    assert to_openai_request({"model": "openai/gpt-x", "messages": []}) == {
        "model": "gpt-x",
        "messages": [],
    }


# --- calls -------------------------------------------------------------------------------


async def test_chat_goes_to_openai_in_its_form():
    openai = OpenAI()
    raw = await direct(openai).chat(
        {
            "model": "openai/gpt-6-luna",
            "messages": [{"role": "user", "content": "ping"}],
            "reasoning": {"effort": "low"},
        },
        timeout=5,
    )
    request = openai.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = openai.body()
    assert body["model"] == "gpt-6-luna"
    assert body["reasoning_effort"] == "low"
    assert "reasoning" not in body and "providerOptions" not in body
    assert raw["choices"][0]["message"]["content"] == "OK"


async def test_embed_drops_the_gateway_prefix():
    openai = OpenAI()
    raw = await direct(openai).embed("openai/text-embedding-3-small", ["ping"], timeout=5)
    assert str(openai.requests[0].url) == "https://api.openai.com/v1/embeddings"
    assert openai.body()["model"] == "text-embedding-3-small"
    assert raw["data"][0]["embedding"] == [0.1, 0.2]


async def test_other_provider_model_is_a_bad_request_without_a_call():
    openai = OpenAI()
    with pytest.raises(LLMRequestError):
        await direct(openai).chat({"model": "anthropic/claude-x", "messages": []}, timeout=5)
    assert openai.requests == []


def test_backend_by_setting():
    gateway = make_backend(Settings(_env_file=None))
    assert type(gateway) is OpenAIGatewayBackend
    assert str(gateway.client.base_url).startswith("https://ai-gateway.vercel.sh/v1")
    openai = make_backend(Settings(_env_file=None, ai_provider="openai", openai_api_key=KEY))
    assert type(openai) is OpenAIDirectBackend
    assert str(openai.client.base_url).startswith("https://api.openai.com/v1")
    assert openai.client.api_key == KEY


# --- catalog -----------------------------------------------------------------------------


async def test_catalog_prefix_keeps_only_openai_models():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "openai/gpt-6-luna", "type": "language"},
                    {"id": "anthropic/claude-x", "type": "language"},
                    {"id": "openai/text-embedding-3-small", "type": "embedding"},
                ]
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    every = GatewayCatalog(http, "https://gw/v1", "")
    only_openai = GatewayCatalog(http, "https://gw/v1", "", prefix="openai/")
    assert [m.name for m in await every.list_models()] == [
        "anthropic/claude-x",
        "openai/gpt-6-luna",
        "openai/text-embedding-3-small",
    ]
    assert [m.name for m in await only_openai.list_models()] == [
        "openai/gpt-6-luna",
        "openai/text-embedding-3-small",
    ]
