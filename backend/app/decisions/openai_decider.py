"""Main decider with AI_PROVIDER=openai: the OpenAI Decisions API in Jev's place,
`POST {openai}/decisions` (gpt-6-luna). Jev is on the Vercel AI Gateway only.

Everything but the request and the reply is JevDecider's: limits, retries, the policy
(modes, thresholds, below-actions), the fallback LLM. The log rows keep provider=jev —
it names the main-classifier slot, not the vendor; the model column says gpt-6-luna.

A question in the Decisions form:
- boolean → choice of true / false, the criteria as their descriptions;
- choice → choice, an option key is the value, its criteria the description;
- score → levels "1".."N" in ascending order; the reply gives the index of the level.
No names are sent: the answers come in the order of the questions. A refusal is no answer
(the fallback LLM is asked, as when Jev fails). OpenAI does not return the cost: it is
counted from the tokens by the Decisions prices.
"""

from decimal import Decimal
from typing import Any

import httpx

from app.db.models import DecisionType
from app.decisions.engine import Question
from app.decisions.jev_decider import JevDecider, Reply, _tokens
from app.llm.pricing import cost_from_prices
from app.settings import Settings

# USD per 1M tokens; the output (the answers) is free
PRICE_INPUT = Decimal("0.10")
PRICE_CACHED_INPUT = Decimal("0.01")
PRICE_OUTPUT = Decimal(0)


def levels(question: Question) -> list[str]:
    """Score keys in ascending order: the Decisions level index → our key."""
    return sorted(question.criteria, key=int)


def to_decision(question: Question) -> dict[str, Any]:
    criteria = question.criteria
    if question.type == DecisionType.SCORE:
        return {
            "type": "score",
            "instructions": question.instructions,
            "levels": [{"label": k, "description": criteria[k]} for k in levels(question)],
        }
    if question.type == DecisionType.BOOLEAN:
        choices = [
            {"value": True, "description": criteria["true"]},
            {"value": False, "description": criteria["false"]},
        ]
    else:
        choices = [{"value": k, "description": text} for k, text in criteria.items()]
    return {"type": "choice", "instructions": question.instructions, "choices": choices}


class OpenAIDecisionsDecider(JevDecider):
    def __init__(self, http: httpx.AsyncClient, settings: Settings, **kw: Any) -> None:
        super().__init__(http, settings, **kw)
        self.url = settings.openai_base_url.rstrip("/") + "/decisions"
        self.model = settings.openai_decisions_model
        self.timeout_s = settings.openai_decisions_timeout_s
        self._api_key = settings.openai_api_key

    def request_body(self, state: str, questions: list[Question]) -> dict[str, Any]:
        return {
            "model": self.model,
            "input": state,
            "questions": [to_decision(q) for q in questions],
        }

    def read_reply(self, data: dict[str, Any], questions: list[Question]) -> Reply:
        answers = data.get("answers")
        usage = data.get("usage") or {}
        tokens_in = _tokens(usage, "input_tokens")
        tokens_out = _tokens(usage, "output_tokens")
        cached = _tokens(usage.get("input_tokens_details") or {}, "cached_tokens")
        return Reply(
            answers={
                q.key: a
                for q, a in zip(
                    questions, answers if isinstance(answers, list) else [], strict=False
                )
                if isinstance(a, dict)
            },
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost=cost_from_prices(
                price_input=PRICE_INPUT,
                price_cached_input=PRICE_CACHED_INPUT,
                price_output=PRICE_OUTPUT,
                tokens_in=tokens_in,
                tokens_cached=cached,
                tokens_out=tokens_out,
            ),
            generation_id=data.get("id") if isinstance(data.get("id"), str) else None,
        )

    def parse(self, question: Question, raw: dict[str, Any]) -> tuple[Any, float, dict]:
        kind = raw.get("type")
        if kind not in ("choice", "score") or raw.get(kind) is None:
            return None, 0.0, {}  # refusal, or nothing usable
        probabilities: dict[str, float] = {}
        for item in raw.get("probabilities") or []:
            p = item.get("probability") if isinstance(item, dict) else None
            key = self._key(question, item.get("value")) if isinstance(p, int | float) else None
            if key is not None:
                probabilities[key] = float(p)
        key = self._key(question, raw[kind])
        if key is None:
            return None, 0.0, probabilities
        confidence = raw.get("confidence")
        if not isinstance(confidence, int | float):
            confidence = probabilities.get(key, 0.0)
        value: Any = key
        if question.type == DecisionType.BOOLEAN:
            value = key == "true"
        elif question.type == DecisionType.SCORE:
            value = int(key)
        return value, float(confidence), probabilities

    @staticmethod
    def _key(question: Question, value: Any) -> str | None:
        """A Decisions value → our criteria key ("true" / an option / a score level)."""
        if question.type == DecisionType.SCORE:
            steps = levels(question)
            if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(steps):
                return steps[value]
            return None
        if question.type == DecisionType.BOOLEAN:
            return ("true" if value else "false") if isinstance(value, bool) else None
        return value if isinstance(value, str) and value in question.criteria else None
