"""The lead_gen chat in Telegram: its own bot (LEADGEN_TELEGRAM_BOT_TOKEN), the same chat as
in lead_gen's admin (a dialog of its own per Telegram ID), by text, voice and buttons.

- Telegram posts each update to POST /v1/leadgen/telegram (the webhook is set when the API
  starts; the secret header is checked there); the update is queued, Telegram gets 200 at once;
- `leadgen_telegram` runs the update once (a turn must not repeat): a private chat only; the
  person is `{"via": "telegram", "telegram_id": <from.id>}`, lead_gen says whether that ID may
  command it (Telegram profiles in its admin) and refuses a stranger with their ID;
- `leadgen_telegram_send` sends the bot's reply with its buttons, again on a failure. Links go
  as URL buttons; when Telegram refuses them (a local admin address), into the text. Then it
  fixes the buttons of the earlier replies the turn changed (an answered question, an undone
  change): Telegram shows a message's buttons until the bot edits them.
"""

import hashlib
import re
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app.db.models import LeadgenMessage
from app.errors import AppError, NotFound
from app.jobs.queue import enqueue
from app.jobs.worker import Fail, JobContext, Retry
from app.leadgen import flow, texts, voice
from app.leadgen.client import LeadgenClient, LeadgenError
from app.logging import get_logger
from app.notify import telegram as bot_api
from app.notify.telegram import TelegramError

if TYPE_CHECKING:
    from app.services import Services

log = get_logger(__name__)

UPDATE_JOB = "leadgen_telegram"
SEND_JOB = "leadgen_telegram_send"
WEBHOOK_JOB = "leadgen_telegram_webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
UPDATES = ["message", "callback_query"]
# callback_data (Telegram keeps up to 64 bytes): lg:<the bot's message>:<button>
CALLBACK = re.compile(r"^lg:([0-9a-f-]{36}):(undo|yes|no|back|keep|(?:pick|say):[1-9][0-9]?)$")
HELLO = re.compile(r"^/(start|help)(@\w+)?(\s|$)")
SYNC_MESSAGES = 20  # the last bot messages whose buttons are fixed after a turn
NUMBERS_PER_ROW = 5  # «1»…«9» of a list go in rows; any other button takes a row
RETRY_S = 10.0


def bot_token(services: "Services") -> str:
    return services.settings.leadgen_telegram_bot_token.get_secret_value()


def webhook_secret(token: str) -> str:
    """What Telegram sends in SECRET_HEADER: made from the token, so nothing else to set."""
    return hashlib.sha256(f"zama-leadgen-telegram:{token}".encode()).hexdigest()


def webhook_url(services: "Services") -> str:
    return f"{services.settings.public_api_url.rstrip('/')}/v1/leadgen/telegram"


async def _call(services: "Services", method: str, payload: dict[str, Any]) -> Any:
    settings = services.settings
    return await bot_api.call(
        services.http, settings.telegram_api_url, bot_token(services), method, payload
    )


async def _queue(
    services: "Services",
    kind: str,
    payload: dict[str, Any],
    *,
    dedupe_key: str | None = None,
    max_attempts: int = 5,
) -> None:
    async with services.sm() as session, session.begin():
        await enqueue(
            session,
            kind,
            payload,
            run_at=services.clock.now(),
            dedupe_key=dedupe_key,
            on_conflict="keep",
            max_attempts=max_attempts,
        )


# --- the webhook and its setting ------------------------------------------------------------


async def queue_update(services: "Services", update: dict[str, Any]) -> None:
    """The webhook's update → its job. Telegram repeats an update it got no 200 for: the
    same update_id still waiting is not queued twice."""
    update_id = update.get("update_id")
    key = f"lgtg:{update_id}" if isinstance(update_id, int) else None
    await _queue(services, UPDATE_JOB, {"update": update}, dedupe_key=key, max_attempts=1)


async def queue_webhook(services: "Services") -> None:
    """At the API's start: tell Telegram where to post (a job, so a failure is retried)."""
    if bot_token(services):
        await _queue(services, WEBHOOK_JOB, {}, dedupe_key="lgtg:webhook")


async def webhook_job(ctx: JobContext) -> None:
    services: Services = ctx.services
    token = bot_token(services)
    if not token:
        return
    url = webhook_url(services)
    if not url.startswith("https://"):
        log.error("leadgen.telegram_webhook_not_https", url=url)
        raise Fail("Telegram posts only to https: set PUBLIC_API_URL")
    payload = {"url": url, "secret_token": webhook_secret(token), "allowed_updates": UPDATES}
    try:
        await _call(services, "setWebhook", payload)
    except TelegramError as exc:
        if exc.permanent:
            log.error("leadgen.telegram_webhook_refused", status=exc.status, error=exc.description)
            raise Fail(str(exc)) from None
        raise Retry(delay_s=60.0, reason=str(exc)) from None
    log.info("leadgen.telegram_webhook_set", url=url)


# --- an update --------------------------------------------------------------------------------


async def update_job(ctx: JobContext) -> None:
    services: Services = ctx.services
    if not bot_token(services):
        return  # the bot was turned off since
    update = ctx.payload.get("update") or {}
    if "callback_query" in update:
        query = update["callback_query"]
        chat = ((query.get("message") or {}).get("chat")) or {}
        handle = _on_button(services, query, chat)
    elif "message" in update:
        chat = update["message"].get("chat") or {}
        handle = _on_message(services, update["message"], chat)
    else:
        return
    try:
        await handle
    except Exception as exc:  # the person must not wait for nothing
        log.exception("leadgen.telegram_update_failed")
        if chat.get("type") == "private":
            await _queue_text(services, chat["id"], texts.TELEGRAM_FAILED)
        raise Fail(f"{type(exc).__name__}: {exc}") from None


def _actor(person: dict[str, Any]) -> dict[str, Any]:
    return {"via": "telegram", "telegram_id": int(person["id"])}


async def _on_message(services: "Services", m: dict[str, Any], chat: dict[str, Any]) -> None:
    person = m.get("from") or {}
    if chat.get("type") != "private" or person.get("is_bot") or "id" not in person:
        return  # a group, a channel: the chat is one person's
    actor = _actor(person)
    text = (m.get("text") or "").strip()
    sound = m.get("voice") or m.get("audio")
    try:
        if HELLO.match(text):
            await _queue_text(services, chat["id"], await _hello(services, actor))
            return
        if text:
            messages = await flow.on_message(services, actor, text)
        elif sound:
            try:
                audio, seconds = await _fetch(services, sound)
            except TelegramError as exc:
                log.warning("leadgen.telegram_voice_download", status=exc.status)
                await _queue_text(services, chat["id"], texts.VOICE_DOWN)
                return
            mime = sound.get("mime_type") or ("audio/ogg" if "voice" in m else "audio/mpeg")
            messages = await flow.on_voice(services, actor, audio, mime, seconds)
        else:
            await _queue_text(services, chat["id"], texts.TELEGRAM_ONLY)
            return
    except AppError as exc:  # leadgen.off: zama does not know where lead_gen is
        log.error("leadgen.telegram_turn_failed", code=exc.code)
        await _queue_text(services, chat["id"], texts.LEADGEN_DOWN)
        return
    await _queue_reply(services, chat["id"], messages)


async def _on_button(services: "Services", query: dict[str, Any], chat: dict[str, Any]) -> None:
    try:
        await _call(services, "answerCallbackQuery", {"callback_query_id": query["id"]})
    except TelegramError as exc:  # the button's spinner then stops by itself
        log.info("leadgen.telegram_answer_callback", status=exc.status)
    found = CALLBACK.match(query.get("data") or "")
    person = query.get("from") or {}
    if found is None or chat.get("type") != "private" or "id" not in person:
        return
    try:
        messages = await flow.on_button(services, _actor(person), uuid.UUID(found[1]), found[2])
    except NotFound:  # a message of another dialog, or gone
        await _queue_text(services, chat["id"], texts.BUTTON_GONE)
        return
    except AppError as exc:
        log.error("leadgen.telegram_turn_failed", code=exc.code)
        await _queue_text(services, chat["id"], texts.LEADGEN_DOWN)
        return
    await _queue_reply(services, chat["id"], messages)


async def _hello(services: "Services", actor: dict[str, Any]) -> str:
    """/start: how to talk to the bot and the person's ID; a stranger gets lead_gen's
    refusal, which names the ID to add in its admin."""
    try:
        await LeadgenClient(services).catalog(actor, flow.actor_key(actor))
    except LeadgenError as exc:
        return exc.text or texts.LEADGEN_DOWN
    except AppError:
        return texts.LEADGEN_DOWN
    return texts.telegram_hello(actor["telegram_id"])


async def _fetch(services: "Services", sound: dict[str, Any]) -> tuple[bytes, float | None]:
    """The voice's bytes and seconds; a too long one is not downloaded (on_voice says so)."""
    seconds = sound.get("duration")
    seconds = float(seconds) if isinstance(seconds, int | float) else None
    if (sound.get("file_size") or 0) > voice.MAX_BYTES:
        # this big is far longer than the limit: Telegram's voice is ~1 MB a minute
        seconds = max(seconds or 0.0, voice.MAX_SECONDS + 1.0)
    if (seconds or 0) > voice.MAX_SECONDS:
        return b"", seconds
    file = await _call(services, "getFile", {"file_id": sound["file_id"]})
    path = (file or {}).get("file_path")
    if not path:
        raise TelegramError(0, "getFile gave no file_path")
    settings = services.settings
    audio = await bot_api.download(
        services.http, settings.telegram_api_url, bot_token(services), path, timeout=voice.TIMEOUT_S
    )
    return audio, seconds


# --- sending ----------------------------------------------------------------------------------


async def _queue_reply(services: "Services", chat_id: int, messages: list[dict[str, Any]]) -> None:
    said, reply = messages
    heard = said["text"] if said["voice"] and said["text"] != texts.VOICE else ""
    payload = {"chat": chat_id, "message_id": reply["id"], "heard": heard}
    await _queue(services, SEND_JOB, payload, dedupe_key=f"lgtgsend:{reply['id']}")


async def _queue_text(services: "Services", chat_id: int, text: str) -> None:
    await _queue(services, SEND_JOB, {"chat": chat_id, "text": text})


async def send_job(ctx: JobContext) -> None:
    services: Services = ctx.services
    if not bot_token(services):
        raise Fail("the lead_gen Telegram bot is off")
    payload = ctx.payload
    try:
        if "message_id" not in payload:
            await _call(services, "sendMessage", _message(payload["chat"], payload["text"]))
            return
        await _send_reply(services, payload["chat"], uuid.UUID(payload["message_id"]), payload)
    except TelegramError as exc:
        if exc.permanent:  # the person blocked the bot, a chat that is gone
            log.warning("leadgen.telegram_send_refused", status=exc.status, error=exc.description)
            raise Fail(str(exc)) from None
        raise Retry(delay_s=RETRY_S, reason=str(exc)) from None


async def _send_reply(
    services: "Services", chat_id: int, message_id: uuid.UUID, payload: dict[str, Any]
) -> None:
    async with services.sm() as session:
        message = await session.get(LeadgenMessage, message_id)
    if message is None:
        raise Fail(f"lead_gen chat message {message_id} not found")
    data = message.data or {}
    if not data.get("tg"):  # a retry after the message went: only the buttons are left
        text = message.text
        if payload.get("heard"):
            text = f"🎤 «{payload['heard']}»\n\n{text}"
        buttons, links = data.get("buttons") or [], data.get("links") or []
        markup = _markup(message.id, buttons, links)
        try:
            sent = await _call(services, "sendMessage", _message(chat_id, text, markup))
            linked = True
        except TelegramError as exc:
            if exc.status != 400 or not links:
                raise
            # Telegram takes only public addresses as buttons: the links go in the text
            log.info("leadgen.telegram_links_in_text", error=exc.description)
            lines = "\n".join(f"{link['label']}: {link['url']}" for link in links)
            markup = _markup(message.id, buttons, [])
            body = _message(chat_id, f"{text}\n\n{lines}", markup)
            sent = await _call(services, "sendMessage", body)
            linked = False
        shown = {"chat": chat_id, "id": sent["message_id"], "links": linked}
        await _save_shown(services, message.id, {**shown, "shown": _actions(data)})
    await _sync(services, message.dialog_id)


def _message(chat_id: int, text: str, markup: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text[: bot_api.MAX_TEXT],
        "disable_web_page_preview": True,
    }
    if markup and markup["inline_keyboard"]:
        body["reply_markup"] = markup
    return body


def _markup(
    message_id: uuid.UUID, buttons: list[dict[str, str]], links: list[dict[str, str]]
) -> dict[str, Any]:
    rows: list[list[dict[str, str]]] = []
    numbers: list[dict[str, str]] = []
    for b in buttons:
        key = {"text": b["label"], "callback_data": f"lg:{message_id}:{b['action']}"}
        if b["action"].startswith(flow.PICK):
            numbers.append(key)
        else:
            rows.append([key])
    rows[:0] = [numbers[i : i + NUMBERS_PER_ROW] for i in range(0, len(numbers), NUMBERS_PER_ROW)]
    rows += [[{"text": link["label"], "url": link["url"]}] for link in links]
    return {"inline_keyboard": rows}


def _actions(data: dict[str, Any]) -> list[str]:
    return [str(b.get("action")) for b in data.get("buttons") or []]


async def _save_shown(services: "Services", message_id: uuid.UUID, tg: dict[str, Any]) -> None:
    async with services.sm() as session, session.begin():
        message = await session.get(LeadgenMessage, message_id, with_for_update=True)
        if message is not None:
            message.data = {**(message.data or {}), "tg": tg}


async def _sync(services: "Services", dialog_id: uuid.UUID) -> None:
    """The buttons the turn took away from earlier replies go from Telegram too. Best
    effort: a failed edit leaves the old buttons, and pressing one is answered anyway."""
    async with services.sm() as session:
        query = (
            select(LeadgenMessage)
            .where(LeadgenMessage.dialog_id == dialog_id, LeadgenMessage.role == flow.BOT)
            .order_by(LeadgenMessage.id.desc())
            .limit(SYNC_MESSAGES)
        )
        messages = list((await session.execute(query)).scalars())
    for m in messages:
        data = m.data or {}
        tg = data.get("tg")
        if not tg or _actions(data) == tg.get("shown"):
            continue
        links = (data.get("links") or []) if tg.get("links") else []
        markup = _markup(m.id, data.get("buttons") or [], links)
        try:
            await _call(
                services,
                "editMessageReplyMarkup",
                {"chat_id": tg["chat"], "message_id": tg["id"], "reply_markup": markup},
            )
        except TelegramError as exc:
            if not exc.permanent:
                log.info("leadgen.telegram_sync_later", status=exc.status)
                continue
            if "not modified" not in exc.description:  # else Telegram shows them already
                log.info("leadgen.telegram_sync_refused", error=exc.description)
        await _save_shown(services, m.id, {**tg, "shown": _actions(data)})


HANDLERS = {UPDATE_JOB: update_job, SEND_JOB: send_job, WEBHOOK_JOB: webhook_job}
