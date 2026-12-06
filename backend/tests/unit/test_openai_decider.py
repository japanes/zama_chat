"""OpenAIDecisionsDecider on a fake OpenAI: the Decisions request, the reply parsing, the
cost; the policy, retries and fallback are JevDecider's (test_jev_decider.py)."""

import json
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.db.models import BelowAction, DecisionProvider, DecisionReason, PolicyMode
from app.decisions import jev_decider
from app.decisions.engine import DecideContext
from app.decisions.openai_decider import OpenAIDecisionsDecider, to_decision
from app.decisions.policy import DecisionPolicy, Rule
from app.services import Services
from app.settings import Settings
from tests.decision_helpers import choice, score, yes_no
from tests.unit.test_jev_decider import FakeFallback, Gateway, RecordingLog

KEY = "sk-decisions-xyz"
CTX = DecideContext(tenant_id=uuid.uuid4(), turn_id=uuid.uuid4())


@pytest.fixture(autouse=True)
def jlog(monkeypatch) -> RecordingLog:
    rec = RecordingLog()
    monkeypatch.setattr(jev_decider, "log", rec)
    return rec


def make_decider(openai: Gateway, **kw: Any) -> OpenAIDecisionsDecider:
    http = httpx.AsyncClient(transport=httpx.MockTransport(openai))
    settings = Settings(_env_file=None, ai_provider="openai", openai_api_key=KEY)
    return OpenAIDecisionsDecider(http, settings, retry_delay_s=0, **kw)


def ok(*answers: dict[str, Any], tokens: int = 1000, cached: int = 200) -> tuple:
    return 200, {
        "id": "dec_1",
        "answers": list(answers),
        "usage": {
            "input_tokens": tokens,
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": 0},
            "output_tokens": 4,
            "total_tokens": tokens + 4,
        },
    }


def picked(value: Any, p: float, other: Any) -> dict[str, Any]:
    return {
        "type": "choice",
        "name": None,
        "choice": value,
        "confidence": p,
        "probabilities": [
            {"value": value, "probability": p},
            {"value": other, "probability": round(1 - p, 4)},
        ],
    }


def scored(index: int, p: float) -> dict[str, Any]:
    return {
        "type": "score",
        "name": None,
        "score": index,
        "confidence": p,
        "probabilities": [{"value": index, "label": str(index + 1), "probability": p}],
    }


# --- request -----------------------------------------------------------------------------


def test_questions_in_the_decisions_form():
    assert to_decision(yes_no("wants_human", "Wants a person?")) == {
        "type": "choice",
        "instructions": "Wants a person?",
        "choices": [
            {"value": True, "description": "yes"},
            {"value": False, "description": "no"},
        ],
    }
    assert to_decision(choice("kind", "none", "greeting_only"))["choices"] == [
        {"value": "none", "description": "option none"},
        {"value": "greeting_only", "description": "option greeting_only"},
    ]
    big = score("rate", 10)
    assert [lv["label"] for lv in to_decision(big)["levels"]] == [str(i) for i in range(1, 11)]
    assert to_decision(big)["type"] == "score"


async def test_request_url_auth_and_body():
    openai = Gateway(ok(picked(False, 0.97, True)))
    decider = make_decider(openai)
    await decider.decide("STATE", [yes_no("wants_human")], CTX)

    request = openai.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/decisions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert openai.bodies()[0] == {
        "model": "gpt-6-luna",
        "input": "STATE",
        "questions": [to_decision(yes_no("wants_human"))],
    }


# --- reply -------------------------------------------------------------------------------


async def test_answers_by_order_with_cost_from_tokens():
    openai = Gateway(
        ok(
            picked(False, 0.97, True),
            picked("greeting_only", 0.91, "none"),
            scored(1, 0.8),
        )
    )
    fallback = FakeFallback()
    questions = [yes_no("wants_human"), choice("kind", "none", "greeting_only"), score("rate", 3)]
    result = await make_decider(openai, fallback=fallback).decide("s", questions, CTX)

    assert result.value("wants_human") is False
    assert result.answers["wants_human"].confidence == pytest.approx(0.97)
    assert result.answers["wants_human"].probabilities == {"false": 0.97, "true": 0.03}
    assert result.value("kind") == "greeting_only"
    assert result.value("rate") == 2  # level index 1 → score "2"
    assert result.answers["rate"].probabilities == {"2": 0.8}
    assert all(a.provider == DecisionProvider.JEV for a in result.answers.values())
    assert all(a.model == "gpt-6-luna" for a in result.answers.values())
    assert fallback.calls == []

    rows = result.rows
    assert [r.key for r in rows] == ["wants_human", "kind", "rate"]
    assert all(r.used and r.model == "gpt-6-luna" for r in rows)
    # 800 tokens × $0.10 + 200 cached × $0.01 per 1M; on the first row only
    assert rows[0].cost == Decimal("0.000082")
    assert (rows[0].tokens_in, rows[0].tokens_out) == (1000, 4)
    assert all(r.cost == 0 and r.tokens_in == 0 for r in rows[1:])
    assert {r.generation_id for r in rows} == {"dec_1"}


async def test_refusal_and_missing_answers_go_to_the_fallback():
    openai = Gateway(ok({"type": "refusal", "name": None}))  # the second has no answer
    fallback = FakeFallback({"a": True, "b": False})
    result = await make_decider(openai, fallback=fallback).decide(
        "s", [yes_no("a"), yes_no("b")], CTX
    )
    assert fallback.calls == [["a", "b"]]
    assert result.value("a") is True and result.value("b") is False
    assert {result.answers[k].reason for k in "ab"} == {DecisionReason.JEV_ERROR}


async def test_value_outside_the_question_is_no_answer():
    openai = Gateway(ok(picked("other", 0.99, "none"), scored(7, 0.9)))
    fallback = FakeFallback({"kind": "none", "rate": 1})
    result = await make_decider(openai, fallback=fallback).decide(
        "s", [choice("kind", "none", "greeting_only"), score("rate", 3)], CTX
    )
    assert fallback.calls == [["kind", "rate"]]
    assert result.value("kind") == "none"


async def test_temporary_failure_is_retried_once():
    openai = Gateway((503, {"error": {"message": "overloaded"}}), ok(picked(True, 0.9, False)))
    result = await make_decider(openai).decide("s", [yes_no("a")], CTX)
    assert len(openai.requests) == 2
    assert result.value("a") is True


async def test_below_threshold_follows_the_policy():
    openai = Gateway(ok(picked(True, 0.6, False)))
    fallback = FakeFallback({"a": False})
    ctx = DecideContext(
        tenant_id=uuid.uuid4(),
        turn_id=uuid.uuid4(),
        policy=DecisionPolicy(rules={"a": Rule("a", PolicyMode.JEV, 0.7, BelowAction.LLM)}),
    )
    result = await make_decider(openai, fallback=fallback).decide("s", [yes_no("a")], ctx)
    assert result.value("a") is False
    assert result.answers["a"].reason == DecisionReason.BELOW_THRESHOLD


async def test_key_is_not_in_logs_or_rows(jlog):
    openai = Gateway((400, {"error": {"message": "bad question"}}))
    result = await make_decider(openai, fallback=FakeFallback({"a": True})).decide(
        "s", [yes_no("a")], CTX
    )
    assert KEY not in repr(jlog.events)
    for row in result.rows:
        assert KEY not in json.dumps([row.error, row.answer, row.question], default=str)


# --- wiring ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "kind"),
    [("gateway", jev_decider.JevDecider), ("openai", OpenAIDecisionsDecider)],
)
async def test_services_pick_the_decider_by_provider(provider, kind):
    services = Services.create(Settings(_env_file=None, ai_provider=provider))
    try:
        assert type(services.extra["decider"]) is kind
    finally:
        await services.close()
