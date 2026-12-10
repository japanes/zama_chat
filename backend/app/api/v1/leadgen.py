"""The lead_gen chat: lead_gen's admin and its Telegram bot send what the person wrote,
the bot answers and changes lead_gen's settings through lead_gen's control API.

  POST /v1/leadgen/message   the person's message → [their message, the bot's reply]
  POST /v1/leadgen/button    a button under a bot's message (undo / yes / no) → the same
  POST /v1/leadgen/voice     a voice message (base64) → its words, then as /message
  POST /v1/leadgen/history   the last messages of the person's dialog
  POST /v1/leadgen/telegram  the Telegram bot's webhook (app.leadgen.telegram)

Auth: `Authorization: Bearer <LEADGEN_CONTROL_TOKEN>`, the same token lead_gen uses for
its control API. Who the person is (`actor`) lead_gen says itself; whether they may
command it checks on each call. The webhook is Telegram's: its secret header instead.
"""

import base64
import binascii
import hmac
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, Field, model_validator

from app.api.deps import ServicesDep
from app.errors import AppError, Forbidden, Unauthorized
from app.leadgen import flow, telegram, voice
from app.services import Services

router = APIRouter(prefix="/v1/leadgen", tags=["leadgen"])


async def leadgen_caller(
    services: ServicesDep, authorization: Annotated[str | None, Header()] = None
) -> Services:
    token = services.settings.leadgen_control_token.get_secret_value()
    scheme, _, raw = (authorization or "").partition(" ")
    raw = raw.strip() if scheme.lower() == "bearer" else ""
    if not token or not raw or not hmac.compare_digest(raw.encode(), token.encode()):
        raise Unauthorized("leadgen.bad_token")
    return services


CallerDep = Annotated[Services, Depends(leadgen_caller)]


class Actor(BaseModel):
    via: Literal["admin", "telegram"]
    user: str | None = Field(default=None, max_length=150)
    telegram_id: int | None = None

    @model_validator(mode="after")
    def _who(self) -> "Actor":
        if self.via == "admin" and not self.user:
            raise ValueError("admin actor needs user")
        if self.via == "telegram" and self.telegram_id is None:
            raise ValueError("telegram actor needs telegram_id")
        return self

    def to_dict(self) -> dict[str, Any]:
        if self.via == "admin":
            return {"via": "admin", "user": self.user}
        return {"via": "telegram", "telegram_id": self.telegram_id}


class MessageIn(BaseModel):
    actor: Actor
    text: str = Field(min_length=1, max_length=flow.MESSAGE_LIMIT)


class ButtonIn(BaseModel):
    actor: Actor
    message_id: uuid.UUID
    # N — of a list
    action: str = Field(pattern=r"^(undo|yes|no|back|keep|(?:pick|say):[1-9][0-9]?)$")


class VoiceIn(BaseModel):
    actor: Actor
    audio: str = Field(min_length=1, max_length=voice.MAX_BYTES * 4 // 3 + 4)  # base64
    mime: str = Field(min_length=1, max_length=100)  # what the browser recorded
    seconds: float | None = Field(default=None, ge=0)


class HistoryIn(BaseModel):
    actor: Actor
    limit: int = Field(default=50, ge=1, le=200)


class MessageOut(BaseModel):
    id: str
    role: Literal["user", "bot"]
    text: str
    buttons: list[dict[str, str]]
    links: list[dict[str, str]]
    voice: bool
    at: str


class MessagesOut(BaseModel):
    messages: list[MessageOut]


@router.post("/message", response_model=MessagesOut)
async def message(body: MessageIn, services: CallerDep) -> dict[str, Any]:
    return {"messages": await flow.on_message(services, body.actor.to_dict(), body.text)}


@router.post("/button", response_model=MessagesOut)
async def button(body: ButtonIn, services: CallerDep) -> dict[str, Any]:
    messages = await flow.on_button(services, body.actor.to_dict(), body.message_id, body.action)
    return {"messages": messages}


@router.post("/voice", response_model=MessagesOut)
async def voice_message(body: VoiceIn, services: CallerDep) -> dict[str, Any]:
    try:
        audio = base64.b64decode(body.audio, validate=True)
    except (binascii.Error, ValueError):
        raise AppError("leadgen.bad_audio", status=422) from None
    messages = await flow.on_voice(services, body.actor.to_dict(), audio, body.mime, body.seconds)
    return {"messages": messages}


@router.post("/history", response_model=MessagesOut)
async def history(body: HistoryIn, services: CallerDep) -> dict[str, Any]:
    return {"messages": await flow.history(services, body.actor.to_dict(), body.limit)}


@router.post("/telegram")
async def telegram_update(request: Request, services: ServicesDep) -> dict[str, bool]:
    """Telegram's update: queued, answered 200 at once (Telegram repeats an unanswered one)."""
    token = telegram.bot_token(services)
    if not token:
        raise AppError("leadgen.telegram_off", status=503)
    secret = request.headers.get(telegram.SECRET_HEADER, "")
    if not hmac.compare_digest(secret.encode(), telegram.webhook_secret(token).encode()):
        raise Forbidden("leadgen.telegram_bad_secret")
    try:
        update = await request.json()
    except ValueError:
        update = None
    if not isinstance(update, dict):
        raise AppError("leadgen.telegram_bad_update", status=400)
    await telegram.queue_update(services, update)
    return {"ok": True}
