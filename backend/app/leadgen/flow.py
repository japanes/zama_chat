"""The dialog of the lead_gen chat: one turn = the person's message (or a button) → the
bot's reply, both kept in the dialog.

- a change goes to lead_gen at once; the reply shows old → new, «Скасувати» and the admin
  link. A critical one comes back from lead_gen as need_confirm: the bot asks «Точно…?»
  and waits (`state.pending`); «так» applies it, «ні» or any other message drops it;
- a question gets the value that works now, per record when they differ;
- «Скасувати» (or «верни як було» right after a change) gives back what the change
  replaced, if nobody changed it since, and drops its changes for later days;
- a change for some days («сьогодні 30, завтра 20») goes to lead_gen as steps by day
  (`plan`): today's at once, the later ones on their day. When the person did not say what
  after the last day, the bot asks first: back to what was before the command or keep the
  last value (`state.pending` kind «after»);
- «поверни ліміт Ані як було» / «розсилка стала гірше, верни» goes over lead_gen's journal
  of those settings: what is clear (the bot's own last change in this dialog, the value of
  a day said, the only change there was) goes back at once; otherwise the bot lists the
  changes and asks which to undo (kind «pick»). When later days still have changes for a
  returned setting, it asks whether to drop them too (kind «drop»).
- a question back («Для кого…?», «Яка сесія…?», «Яке нове значення?») keeps the command it
  is about (kind «ask»): the answer — its button, «так» to the only option, a typed
  value — goes into that command, not read again from the dialog, where an earlier
  request could mix in;
- «де подивитись…» gets links to the admin pages that show it (lead_gen's catalog lists
  them); a setting the chat can not change gets the link to its page too;
- the numbers of the work («скільки відправили за тиждень?») come from lead_gen's
  /report only when asked; a change or a return shows no numbers;
- a voice message becomes text (voice.py) and goes the way of a typed one; the person's
  message keeps the words with the «voice» mark.
"""

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import new_id
from app.db.models import LeadgenDialog, LeadgenMessage
from app.decisions.engine import DecisionsUnavailable
from app.errors import AppError, NotFound
from app.leadgen import texts, voice
from app.leadgen.client import LeadgenClient, LeadgenError
from app.leadgen.understand import (
    ALL,
    SLOTS,
    Catalog,
    Command,
    Plan,
    Understood,
    answer,
    named_field,
    names_other,
    plan,
    understand,
)
from app.logging import get_logger

if TYPE_CHECKING:
    from app.services import Services

log = get_logger(__name__)

USER, BOT = "user", "bot"
MESSAGE_LIMIT = 2000
DIALOG_MESSAGES = 8
YES_WORDS = {"так", "да", "yes", "ок", "ok", "+", "згоден", "підтверджую", "давай", "точно"}
NO_WORDS = {"ні", "нет", "no", "не треба", "не надо", "не потрібно", "-"}
# answers to «повернути як було чи залишити?»
BACK_WORDS = {"поверни", "повернути", "верни", "вернуть", "поверни як було", "верни как было"}
BACK_WORDS |= {"як було", "как было", "повернути як було", "назад"}
KEEP_WORDS = {"залиш", "залишити", "оставь", "оставить", "залиш так", "оставь так", "так і є"}
KEEP_WORDS |= {"залишити останнє", "останнє", "последнее", "хай буде", "пусть будет"}
KEEP_WORDS |= {"залиш останнє", "оставь последнее", "оставить последнее"}
AFTER_BUTTONS = [
    {"action": "back", "label": texts.BACK_BUTTON},
    {"action": "keep", "label": texts.KEEP_BUTTON},
]
DROP_BUTTONS = [
    {"action": "yes", "label": texts.DROP_BUTTON},
    {"action": "no", "label": texts.KEEP_SCHEDULED_BUTTON},
]
LABELS = {
    "undo": texts.UNDO_BUTTON,
    "yes": texts.YES,
    "no": texts.NO,
    "back": texts.BACK_BUTTON,
    "keep": texts.KEEP_BUTTON,
}
ANSWER_ACTIONS = {"yes", "no", "back", "keep", "pick"}  # buttons that answer `pending`
PICK = "pick:"
SAY = "say:"  # an option of the bot's question: pressing it says its words for the person
PICK_OPTIONS = 9  # the changes listed to choose from: buttons 1…9
HISTORY_LIMIT = 50  # changes of one setting read from lead_gen's journal
ROLLBACK_KEYS = 30  # settings (records, parts) looked up for one «верни як було»
NUMBERS = re.compile(r"^\d{1,2}(?:\s*(?:,|;|і|и|та|and|\s)\s*\d{1,2})*$")


def actor_key(actor: dict[str, Any]) -> str:
    if actor["via"] == "admin":
        return f"admin:{actor['user']}"
    return f"tg:{actor['telegram_id']}"


@dataclass
class Reply:
    text: str
    buttons: list[dict[str, str]] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)  # kind, results
    pending: dict[str, Any] | None = None  # what the bot waits for after this reply
    undone: list[str] = field(default_factory=list)  # messages whose change is undone now

    def to_data(self) -> dict[str, Any]:
        return {**self.data, "buttons": self.buttons, "links": self.links}


@dataclass
class Turn:
    services: "Services"
    client: LeadgenClient
    actor: dict[str, Any]
    dialog_id: uuid.UUID
    state: dict[str, Any]
    recent: list[LeadgenMessage]
    bot_id: uuid.UUID

    @property
    def pending(self) -> dict[str, Any] | None:
        return self.state.get("pending")


def message_out(m: LeadgenMessage) -> dict[str, Any]:
    data = m.data or {}
    return {
        "id": str(m.id),
        "role": m.role,
        "text": m.text,
        "buttons": data.get("buttons") or [],
        "links": data.get("links") or [],
        "voice": bool(data.get("voice")),
        "at": m.created_at.isoformat(),
    }


# --- entry points ------------------------------------------------------------------


async def on_message(
    services: "Services", actor: dict[str, Any], text: str
) -> list[dict[str, Any]]:
    text = text.strip()[:MESSAGE_LIMIT]
    return await _turn(services, actor, text, lambda turn: _respond(turn, text))


async def on_voice(
    services: "Services", actor: dict[str, Any], audio: bytes, mime: str, seconds: float | None
) -> list[dict[str, Any]]:
    """Who may is asked before the words are got: the transcription is not paid for a
    stranger (lead_gen's catalog answers 403 to one, and the reply says so)."""
    client = LeadgenClient(services)  # leadgen.off before anything is written
    failure: Reply | Exception | None = None
    text = ""
    try:
        await client.catalog(actor, actor_key(actor))
        text = (await voice.transcribe(services, audio, mime, seconds))[:MESSAGE_LIMIT]
    except voice.VoiceError as exc:
        failure = Reply(exc.text)
    except (LeadgenError, AppError) as exc:
        failure = exc  # the turn answers it as it does for a typed message
    if failure is None and not text:
        failure = Reply(texts.VOICE_EMPTY)
    if failure is None:
        return await _turn(services, actor, text, lambda turn: _respond(turn, text), voice=True)

    async def failed(_: Turn) -> Reply:
        if isinstance(failure, Reply):
            return failure
        raise failure

    return await _turn(services, actor, texts.VOICE, failed, voice=True)


async def on_button(
    services: "Services", actor: dict[str, Any], message_id: uuid.UUID, action: str
) -> list[dict[str, Any]]:
    async with services.sm() as session:
        dialog = await _find_dialog(session, actor)
        message = await session.get(LeadgenMessage, message_id)
    if dialog is None or message is None or message.dialog_id != dialog.id:
        raise NotFound("leadgen.message_not_found")
    buttons = (message.data or {}).get("buttons") or []
    label = next((b["label"] for b in buttons if b.get("action") == action), None)
    if action.startswith(SAY):  # the words as if typed: understood with the dialog
        if label is None:  # the question is answered already
            raise NotFound("leadgen.message_not_found")
        said = label
        return await _turn(services, actor, said, lambda turn: _respond(turn, said))
    label = label or LABELS.get(action) or action.removeprefix(PICK)

    async def respond(turn: Turn) -> Reply:
        if action == "undo":
            return await _undo(turn, message)
        pending = turn.pending
        if pending is None or pending.get("message_id") != str(message.id):
            return Reply(texts.NOTHING_TO_CONFIRM)
        if action == "no":
            return _declined(pending)
        if action in ("back", "keep"):
            return await _after_answer(turn, pending, back=action == "back")
        if action.startswith(PICK):
            return await _pick(turn, pending, [int(action.removeprefix(PICK))])
        return await _confirmed(turn, pending)

    return await _turn(services, actor, label, respond)


async def history(services: "Services", actor: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    async with services.sm() as session:
        dialog = await _find_dialog(session, actor)
        if dialog is None:
            return []
        messages = await _recent(session, dialog.id, limit)
    return [message_out(m) for m in messages]


# --- a turn ------------------------------------------------------------------------


async def _turn(
    services: "Services",
    actor: dict[str, Any],
    text: str,
    respond: Callable[[Turn], Awaitable[Reply]],
    *,
    voice: bool = False,
) -> list[dict[str, Any]]:
    client = LeadgenClient(services)  # leadgen.off before anything is written
    async with services.sm() as session, session.begin():
        dialog = await _dialog(session, actor)
        recent = await _recent(session, dialog.id, DIALOG_MESSAGES)
        said = {"voice": True} if voice else {}
        asked = LeadgenMessage(id=new_id(), dialog_id=dialog.id, role=USER, text=text, data=said)
        session.add(asked)
        dialog_id, state = dialog.id, dict(dialog.state or {})
    turn = Turn(services, client, actor, dialog_id, state, recent, new_id())
    try:
        reply = await respond(turn)
    except LeadgenError as exc:
        reply = Reply(exc.text or texts.LEADGEN_DOWN)
    except DecisionsUnavailable:
        reply = Reply(texts.MODEL_DOWN)
    except AppError as exc:
        if exc.code.startswith("llm."):
            log.warning("leadgen.llm_failed", code=exc.code)
            reply = Reply(texts.MODEL_DOWN)
        elif exc.code == "leadgen.unavailable":
            reply = Reply(texts.LEADGEN_DOWN)
        else:
            raise
    async with services.sm() as session, session.begin():
        bot = LeadgenMessage(
            id=turn.bot_id, dialog_id=dialog_id, role=BOT, text=reply.text, data=reply.to_data()
        )
        session.add(bot)
        dialog = await session.get(LeadgenDialog, dialog_id, with_for_update=True)
        assert dialog is not None
        old = (dialog.state or {}).get("pending")
        if old and old.get("message_id"):
            await _drop_buttons(session, old["message_id"], ANSWER_ACTIONS)
        for m in recent:  # the options of a question asked before: answered or passed by
            shown = [str(b.get("action")) for b in (m.data or {}).get("buttons") or []]
            if any(a.startswith(SAY) for a in shown):
                await _drop_buttons(session, str(m.id), {SAY.rstrip(":")})
        for message_id in reply.undone:
            await _drop_buttons(session, message_id, {"undo"}, undone=True)
        state = {k: v for k, v in (dialog.state or {}).items() if k != "pending"}
        if reply.pending:
            state["pending"] = reply.pending
        dialog.state = state
    return [message_out(asked), message_out(bot)]


async def _find_dialog(session: AsyncSession, actor: dict[str, Any]) -> LeadgenDialog | None:
    query = select(LeadgenDialog).where(LeadgenDialog.actor_key == actor_key(actor))
    return (await session.execute(query)).scalar_one_or_none()


async def _dialog(session: AsyncSession, actor: dict[str, Any]) -> LeadgenDialog:
    key = actor_key(actor)
    await session.execute(
        insert(LeadgenDialog)
        .values(id=new_id(), actor_key=key, via=actor["via"], actor=actor, state={})
        .on_conflict_do_nothing(index_elements=["actor_key"])
    )
    dialog = await _find_dialog(session, actor)
    assert dialog is not None
    return dialog


async def _recent(session: AsyncSession, dialog_id: uuid.UUID, limit: int) -> list[LeadgenMessage]:
    query = (
        select(LeadgenMessage)
        .where(LeadgenMessage.dialog_id == dialog_id)
        .order_by(LeadgenMessage.id.desc())
        .limit(limit)
    )
    return list(reversed((await session.execute(query)).scalars().all()))


async def _drop_buttons(
    session: AsyncSession, message_id: str, actions: set[str], *, undone: bool = False
) -> None:
    message = await session.get(LeadgenMessage, uuid.UUID(message_id))
    if message is None:
        return
    data = dict(message.data or {})
    data["buttons"] = [
        b
        for b in data.get("buttons") or []
        if str(b.get("action")).split(":")[0] not in actions  # pick:N — of «pick»
    ]
    if undone:
        data["undone"] = True
    message.data = data


# --- the reply to a message ----------------------------------------------------------


async def _respond(turn: Turn, text: str) -> Reply:
    word = " ".join(text.casefold().strip(" .!?").split())
    pending = turn.pending
    if pending and pending.get("kind") == "after" and word in BACK_WORDS | KEEP_WORDS:
        return await _after_answer(turn, pending, back=word in BACK_WORDS)
    if pending and pending.get("kind") == "pick" and NUMBERS.match(word):
        return await _pick(turn, pending, [int(n) for n in re.findall(r"\d+", word)])
    asked = pending if pending and pending.get("kind") == "ask" else None
    if asked and (said := _chosen_answer(asked, word)) is not None:
        return await _answered(turn, asked, said)
    if asked and word in YES_WORDS:  # «так» to a question with options: the question again
        return _ask_again(turn, asked)
    if pending and word in YES_WORDS:
        return await _confirmed(turn, pending)
    if pending and word in NO_WORDS:
        return _declined(pending)
    catalog = Catalog(await turn.client.catalog(turn.actor, actor_key(turn.actor)))
    dialog = [{"role": "person" if m.role == USER else "bot", "text": m.text} for m in turn.recent]
    command = await understand(turn.services, catalog, dialog, text)
    if asked and (value := _typed_value(asked, command, catalog, text)):
        return await _answered(turn, asked, value, catalog)
    if command.kind in ("yes", "no"):
        if pending is None:
            return Reply(texts.NOTHING_TO_CONFIRM)
        if command.kind == "no":
            return _declined(pending)
        if asked:
            return _ask_again(turn, asked)
        return await _confirmed(turn, pending)
    admin = [{"label": texts.OPEN_ADMIN, "url": catalog.admin_url}] if catalog.admin_url else []
    pages = catalog.page_links(command.pages)
    if command.kind == "where":
        if pages:
            return Reply(command.reply or texts.WHERE, links=pages)
        return Reply(command.reply or texts.WHERE_NONE, links=admin)
    if command.kind == "report":
        return await _report(turn, command)
    if command.kind == "undo" and pending and pending.get("kind") == "after":
        return await _after_answer(turn, pending, back=True)  # «верни» to «повернути чи…?»
    if command.kind == "undo" and not command.items:
        return await _undo_last(turn)
    if command.kind == "other" or not command.items:
        return Reply(command.reply or texts.NOT_UNDERSTOOD)
    understood = await plan(turn.services, catalog, command, text)
    return await _act(turn, catalog, understood, pages or admin)


async def _act(
    turn: Turn, catalog: Catalog, understood: Understood, links: list[dict[str, str]]
) -> Reply:
    """What `plan` made of the command: a question for the person (kept with the command
    as `pending` kind «ask», so the answer goes on with it), or the read / the change."""
    command = understood.command
    if understood.unavailable:
        return Reply(texts.unavailable(understood.unavailable), links=links)
    if understood.ask:
        text = understood.ask
        if understood.value_of is not None:
            text = await _which_value(turn, catalog, understood.value_of)
        pending = None
        if understood.slot in SLOTS and understood.keys is not None:
            pending = {
                "kind": "ask",
                "message_id": str(turn.bot_id),
                "text": text,
                "choices": understood.choices,
                "command": command.to_data(),
                "keys": understood.keys,
                "item": understood.item,
                "slot": understood.slot,
            }
        return Reply(text, buttons=_say_buttons(understood.choices), pending=pending)
    if command.kind == "read":
        reply = await _read(turn, understood.plans)
    elif command.kind == "undo":
        reply = await _rollback(turn, catalog, understood.plans)
    else:
        reply = await _change(turn, catalog, understood.plans)
    return _with_notes(reply, understood.plans)


def _ask_again(turn: Turn, asked: dict[str, Any]) -> Reply:
    return Reply(
        asked["text"],
        buttons=_say_buttons(asked["choices"]),
        pending={**asked, "message_id": str(turn.bot_id)},
    )


def _chosen_answer(asked: dict[str, Any], word: str) -> str | None:
    """The option of the bot's question the person gave (its button or its words), or the
    only option for «так» («Змінити розклад «Стандартний» для всіх?» — «так»)."""
    choices = [str(c) for c in asked.get("choices") or []]
    said = next((c for c in choices if " ".join(c.casefold().split()) == word), None)
    if said is None and word in YES_WORDS and len(choices) == 1:
        said = choices[0]
    return said


def _typed_value(asked: dict[str, Any], command: Command, catalog: Catalog, text: str) -> str:
    """The new value typed to «Яке нове значення?», as the LLM wrote it: the one item of a
    change with a value, its setting not another one by key or by name (the LLM writes it
    in words), the message naming no other part or record. Another command is not an
    answer: ""."""
    if asked.get("slot") != "value" or command.kind != "change" or len(command.items) != 1:
        return ""
    item = command.items[0]
    keys, n = asked.get("keys") or [], asked.get("item", -1)
    key = keys[n] if 0 <= n < len(keys) else ""
    other = item.setting if item.setting in catalog.fields else named_field(catalog, item.setting)
    if (other and other != key) or not item.value or key not in catalog.fields:
        return ""
    was = Command.of(asked.get("command")).items
    if n >= len(was) or names_other(catalog.fields[key], was[n], item, text):
        return ""
    return item.value


async def _answered(
    turn: Turn, asked: dict[str, Any], said: str, catalog: Catalog | None = None
) -> Reply:
    """The answer put into the command the bot asked about; it goes on from there."""
    catalog = catalog or Catalog(await turn.client.catalog(turn.actor, actor_key(turn.actor)))
    command, keys = answer(
        catalog,
        Command.of(asked.get("command")),
        list(asked.get("keys") or []),
        int(asked.get("item", 0)),
        str(asked.get("slot")),
        said,
    )
    understood = await plan(turn.services, catalog, command, said, keys)
    admin = [{"label": texts.OPEN_ADMIN, "url": catalog.admin_url}] if catalog.admin_url else []
    return await _act(turn, catalog, understood, admin)


async def _which_value(turn: Turn, catalog: Catalog, p: Plan) -> str:
    """«Зараз «вікно роботи» · розклад «Стандартний» · Збір: …» and the question: the person
    sees which record and part they change and what is there now."""
    target = catalog.target(p.field)
    obj = p.objects[0] if len(p.objects) == 1 and p.objects[0] != ALL else None
    part = p.part if p.part not in (None, ALL) else None
    where = []
    if target and obj is not None:
        found = next((o for o in catalog.objects(p.field) if str(o["id"]) == str(obj)), None)
        where.append(texts.record(target["label"], found["name"] if found else str(obj)))
    if part:
        labels = {str(x["code"]): str(x["label"]) for x in p.field.get("parts") or []}
        where.append(labels.get(part, part))
    if (target and obj is None) or p.part == ALL:
        return texts.which_value(p.field, where)  # several values: no one «зараз»
    body = {"actor": turn.actor, "field": p.field["key"], "object": obj, "part": part}
    try:
        data = await turn.client.call("read", body)
    except LeadgenError:
        return texts.which_value(p.field, where)
    return texts.which_value(p.field, where, texts.read(data))


def _with_notes(reply: Reply, plans: list[Plan]) -> Reply:
    """«Акаунт «Аня» — розклад «Стандартний».» first: the person named the account."""
    notes = list(dict.fromkeys(p.note for p in plans if p.note))
    if notes:
        reply.text = "\n".join(notes) + "\n\n" + reply.text
    return reply


def _say_buttons(choices: list[str]) -> list[dict[str, str]]:
    return [{"action": f"{SAY}{n}", "label": c} for n, c in enumerate(choices, 1)]


# --- report ----------------------------------------------------------------------------


async def _report(turn: Turn, command: Command) -> Reply:
    """The numbers of the work for a period, only when asked for them (lead_gen's /report;
    a wrong period or an unknown runner comes back as its text)."""
    r = command.report
    body = {"actor": turn.actor, "start": r.start, "until": r.until, "runner": r.who or None}
    data = await turn.client.call("report", body)
    links = [
        {"label": str(x["label"]), "url": str(x["url"])}
        for x in data.get("links") or []
        if isinstance(x, dict) and x.get("url")
    ]
    return Reply(texts.report(data), links=links)


# --- read ----------------------------------------------------------------------------


async def _read(turn: Turn, plans: list[Plan]) -> Reply:
    parts, links = [], []
    for p in plans:
        obj = p.objects[0] if len(p.objects) == 1 and p.objects[0] != ALL else None
        body = {"actor": turn.actor, "field": p.field["key"], "object": obj}
        body["part"] = p.part if p.part not in (None, ALL) else None
        data = await turn.client.call("read", body)
        parts.append(texts.read(data))
        url = (data["values"][0]["url"] if len(data.get("values") or []) == 1 else "") or data.get(
            "url"
        )
        if url and url not in {link["url"] for link in links}:
            links.append({"label": texts.OPEN_ADMIN, "url": url})
    return Reply("\n\n".join(parts), links=_named(links, plans))


def _named(links: list[dict[str, str]], plans: list[Plan]) -> list[dict[str, str]]:
    """Several links: each with its setting's name instead of the same «Відкрити…»."""
    if len(links) < 2 or len(links) != len(plans):
        return links
    return [{**link, "label": p.field["label"]} for link, p in zip(links, plans, strict=True)]


# --- change ----------------------------------------------------------------------------


async def _change(turn: Turn, catalog: Catalog, plans: list[Plan]) -> Reply:
    today = catalog.today
    if any((p.start and p.start != today) or p.until for p in plans):
        return await _by_days(turn, catalog, plans)
    changes: list[dict[str, Any]] = []
    for p in plans:
        changes += await _changes_of(turn, p)
    body = {"actor": turn.actor, "changes": changes, "change_id": str(turn.bot_id)}
    result = await turn.client.call("apply", body)
    return _applied(turn, result, {"kind": "apply", "changes": changes})


async def _changes_of(turn: Turn, p: Plan) -> list[dict[str, Any]]:
    """One change per record and part; «всім» / «усі» are the ones lead_gen has now."""
    key = p.field["key"]
    own = {"own": p.own} if p.own else None  # the account's own record: lead_gen finds or makes it
    if p.objects != [ALL] and p.part != ALL:
        obj = own or (p.objects[0] if p.objects else None)
        return [{"field": key, "object": obj, "part": p.part, "value": p.value}]
    obj = None if p.objects == [ALL] or not p.objects else p.objects[0]
    part = None if p.part in (None, ALL) else p.part
    data = await turn.client.call(
        "read", {"actor": turn.actor, "field": key, "object": obj, "part": part}
    )
    return [
        {
            "field": key,
            "object": own or (v.get("object") or {}).get("id"),
            "part": v.get("part"),
            "value": p.value,
        }
        for v in data.get("values") or []
    ]


def _links(results: list[dict[str, Any]]) -> list[dict[str, str]]:
    seen: dict[str, dict[str, Any]] = {}
    for r in results:
        if r.get("url") and r["url"] not in seen:
            seen[r["url"]] = r
    if len(seen) == 1:
        return [{"label": texts.OPEN_ADMIN, "url": url} for url in seen]
    return [
        {
            "label": " · ".join(x for x in (r["label"], (r.get("object") or {}).get("name")) if x),
            "url": url,
        }
        for url, r in seen.items()
    ]


def _applied(
    turn: Turn,
    result: dict[str, Any],
    pending: dict[str, Any],
    *,
    undo_of: str | None = None,
    title: str = "Змінено",
) -> Reply:
    """lead_gen's answer to apply / plan / undo → the reply."""
    status = result.get("status")
    results = result.get("results") or []
    scheduled = result.get("scheduled") or []  # plan: the steps of later days
    cancelled = result.get("cancelled") or []  # undo: the later steps it dropped
    undone = [undo_of] if undo_of and status in ("applied", "unchanged") else []
    changed = [r for r in results if r.get("changed")]
    if undo_of and status in ("applied", "unchanged") and (changed or cancelled):
        # the steps of later days are gone: «Скасувати» here would bring back today's only
        again = [] if cancelled else [{"action": "undo", "label": texts.UNDO_BUTTON}]
        return Reply(
            texts.undone(changed, cancelled),
            buttons=again,
            links=_links(results),
            data={"kind": "applied", "results": changed, "undo_of": undo_of},
            undone=undone,
        )
    if status == "applied":
        data: dict[str, Any] = {"kind": "applied", "results": changed, "undo_of": undo_of}
        if scheduled:
            data["cancel"] = result.get("change_id") or str(turn.bot_id)
        return Reply(
            texts.applied(results, scheduled, title),
            buttons=[{"action": "undo", "label": texts.UNDO_BUTTON}],
            links=_links([*results, *scheduled]),
            data=data,
            undone=undone,
        )
    if status == "unchanged":
        return Reply(texts.unchanged(results), links=_links(results), undone=undone)
    if status == "need_confirm":
        return Reply(
            texts.confirm(result.get("confirm") or [], results, scheduled),
            buttons=[{"action": "yes", "label": texts.YES}, {"action": "no", "label": texts.NO}],
            links=_links([*results, *scheduled]),
            pending={**pending, "message_id": str(turn.bot_id)},
        )
    failed = "Не змінено"
    if undo_of:
        failed = "Не скасовано"
    elif pending.get("kind") == "revert":
        failed = "Не повернуто"
    return Reply(texts.errors(result.get("errors") or [], failed))


def _declined(pending: dict[str, Any]) -> Reply:
    if pending.get("kind") == "drop":  # the return is done; only the later days stay
        return Reply(texts.SCHEDULED_KEPT)
    return Reply(texts.CANCELLED)


async def _confirmed(turn: Turn, pending: dict[str, Any]) -> Reply:
    kind = pending.get("kind")
    if kind == "after":  # «так» is no answer to «повернути чи залишити?»
        return Reply(
            texts.AFTER_CHOOSE,
            buttons=AFTER_BUTTONS,
            pending={**pending, "message_id": str(turn.bot_id)},
        )
    if kind == "undo":
        body = {
            "actor": turn.actor,
            "results": pending["results"],
            "confirmed": True,
            "undo_of": pending["undo_of"],
        }
        if pending.get("cancel"):
            body["cancel"] = pending["cancel"]
        result = await turn.client.call("undo", body)
        return _applied(turn, result, pending, undo_of=pending["undo_of"])
    if kind == "plan":
        return await _plan(turn, pending["steps"], confirmed=True)
    if kind == "revert":
        return await _revert(turn, pending["changes"], confirmed=True)
    if kind == "drop":
        return await _drop_scheduled(turn, pending["keys"])
    if kind == "pick":  # «так» is no answer to «яку зміну скасувати?»
        return Reply(
            texts.PICK_NUMBER,
            buttons=_pick_buttons(len(pending["options"])),
            pending={**pending, "message_id": str(turn.bot_id)},
        )
    body = {
        "actor": turn.actor,
        "changes": pending["changes"],
        "confirmed": True,
        "change_id": str(turn.bot_id),
    }
    return _applied(turn, await turn.client.call("apply", body), pending)


# --- changes by day ----------------------------------------------------------------------


async def _by_days(turn: Turn, catalog: Catalog, plans: list[Plan]) -> Reply:
    """«сьогодні 30, завтра 20»: steps by day for lead_gen's plan. A setting (of a record, a
    part) whose last item ends on a day ('until') goes back to what was before the command
    the day after, or keeps the last value: as the person said, or the bot asks."""
    today = catalog.today or date.today().isoformat()  # lead_gen's day, in its time zone
    steps: dict[str, list[dict[str, Any]]] = {}
    last: dict[tuple[str, str, str], tuple[Plan, dict[str, Any]]] = {}
    for p in sorted(plans, key=lambda p: p.start or today):
        start = p.start or today
        if not _is_day(start) or (p.until and (not _is_day(p.until) or p.until < start)):
            return Reply(texts.bad_days(p.start, p.until))
        changes = await _changes_of(turn, p)
        steps.setdefault(start, []).extend(changes)
        for ch in changes:
            last[(ch["field"], str(ch["object"]), str(ch["part"]))] = (p, ch)
    unclear: list[tuple[str, dict[str, Any], Plan, dict[str, Any]]] = []
    for p, ch in last.values():
        if not p.until or p.after == "keep":
            continue
        day = (date.fromisoformat(p.until) + timedelta(days=1)).isoformat()
        back = {"field": ch["field"], "object": ch["object"], "part": ch["part"], "back": True}
        if p.after == "back":
            steps.setdefault(day, []).append(back)
        else:
            unclear.append((day, back, p, ch))
    planned = [{"day": d, "changes": steps[d]} for d in sorted(steps)]
    now = date.fromisoformat(today)
    if not unclear:
        return await _plan(turn, planned)
    later: dict[str, list[dict[str, Any]]] = {}
    for day, back, _p, _ch in unclear:
        later.setdefault(day, []).append(back)
    asked = [
        (_head(catalog, p, ch), texts.date_label(date.fromisoformat(day), now), _said(p.value))
        for day, _back, p, ch in unclear
    ]
    return Reply(
        texts.after_last(asked),
        buttons=AFTER_BUTTONS,
        pending={
            "kind": "after",
            "steps": planned,
            "back": [{"day": d, "changes": later[d]} for d in sorted(later)],
            "message_id": str(turn.bot_id),
        },
    )


async def _after_answer(turn: Turn, pending: dict[str, Any], *, back: bool) -> Reply:
    if pending.get("kind") != "after":
        return Reply(texts.NOTHING_TO_CONFIRM)
    steps: dict[str, list[dict[str, Any]]] = {}
    for step in [*pending["steps"], *(pending["back"] if back else [])]:
        steps.setdefault(step["day"], []).extend(step["changes"])
    return await _plan(turn, [{"day": d, "changes": steps[d]} for d in sorted(steps)])


async def _plan(turn: Turn, steps: list[dict[str, Any]], *, confirmed: bool = False) -> Reply:
    body = {
        "actor": turn.actor,
        "steps": steps,
        "confirmed": confirmed,
        "change_id": str(turn.bot_id),
    }
    result = await turn.client.call("plan", body)
    return _applied(turn, result, {"kind": "plan", "steps": steps})


def _is_day(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _head(catalog: Catalog, p: Plan, ch: dict[str, Any]) -> str:
    """«Ліміт на день · акаунт «Аня» · LinkedIn» of a change, by the catalog's names."""
    target = catalog.target(p.field) or {}
    kind = target.get("label") or ""
    names = {str(o["id"]): texts.record(kind, o["name"]) for o in catalog.objects(p.field)}
    parts = {str(x["code"]): str(x["label"]) for x in p.field.get("parts") or []}
    where = [p.field["label"]]
    if isinstance(ch.get("object"), dict):  # the account's own record
        where.append(texts.record(target.get("used_by_label") or "", str(ch["object"]["own"])))
    elif ch.get("object") is not None:
        where.append(names.get(str(ch["object"]), str(ch["object"])))
    if ch.get("part"):
        where.append(parts.get(str(ch["part"]), str(ch["part"])))
    return " · ".join(where)


def _said(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, dict):
        return "останнє значення"
    return str(value)


# --- «верни як було» over lead_gen's journal ---------------------------------------------


@dataclass
class _Key:
    """One setting of a record and a part, its journal and what to do with it."""

    plan: Plan
    key: str
    object: Any
    part: Any
    where: dict[str, Any]  # label, object {id, name}, part_label: for texts.head
    current: Any = None
    shown: str = ""
    changes: list[dict[str, Any]] = field(default_factory=list)
    target: dict[str, Any] | None = None  # the change whose «before» comes back
    options: list[dict[str, Any]] = field(default_factory=list)  # to choose from
    why: str = ""  # nothing to return: none / same / the day said

    def ref(self) -> dict[str, Any]:
        return {"field": self.key, "object": self.object, "part": self.part}


async def _rollback(turn: Turn, catalog: Catalog, plans: list[Plan]) -> Reply:
    """«Поверни ліміт Ані як було», «розсилка стала гірше, верни»: what is clear comes back at
    once; else the person picks the change to undo from the list."""
    today = date.fromisoformat(catalog.today or date.today().isoformat())
    keys = await _rollback_keys(turn, plans)
    for k in keys:
        body = {**k.ref(), "actor": turn.actor, "limit": HISTORY_LIMIT}
        data = await turn.client.call("history", body)
        current = data.get("current") or {}
        k.current, k.shown = current.get("value"), current.get("shown") or ""
        k.changes = data.get("changes") or []
    mine = await _mine(turn, [ch.get("chat_change") for k in keys for ch in k.changes])
    for k in keys:
        _aim(k, today, mine)
    unclear = [k for k in keys if k.options]
    targets = [k for k in keys if k.target]
    if unclear and not targets and sum(len(k.options) for k in unclear) == 1:
        unclear[0].target, unclear = unclear[0].options[0], []
        targets = [k for k in keys if k.target]
    if unclear:
        options = sorted(
            (_option(k, o) for k in keys for o in k.options or ([k.target] if k.target else [])),
            key=lambda o: o["ts"],
            reverse=True,
        )
        shown = options[:PICK_OPTIONS]
        return Reply(
            texts.which_change(shown, today, len(options) - len(shown)),
            buttons=_pick_buttons(len(shown)),
            pending={"kind": "pick", "options": shown, "message_id": str(turn.bot_id)},
        )
    if targets:
        changes = [
            {**k.ref(), "value": k.target["old"], "expect": k.current}
            for k in targets
            if k.target is not None
        ]
        return await _revert(turn, changes)
    quiet = [(texts.head(k.where), k.why or "none", k.shown) for k in keys]
    return Reply(texts.nothing_back(quiet, today))


async def _rollback_keys(turn: Turn, plans: list[Plan]) -> list[_Key]:
    """Each setting × record × part the command is about, as lead_gen has them now."""
    keys: list[_Key] = []
    for p in plans:
        obj = p.objects[0] if len(p.objects) == 1 and p.objects[0] != ALL else None
        part = p.part if p.part not in (None, ALL) else None
        body = {"actor": turn.actor, "field": p.field["key"], "object": obj, "part": part}
        data = await turn.client.call("read", body)
        for v in data.get("values") or []:
            o = v.get("object")
            where = {"label": p.field["label"], "object": o, "part_label": v.get("part_label")}
            keys.append(_Key(p, p.field["key"], (o or {}).get("id"), v.get("part"), where))
    return keys[:ROLLBACK_KEYS]


def _aim(k: _Key, today: date, mine: set[str]) -> None:
    """What of the journal comes back: `target`, or `options` to choose from, or `why` not."""
    nullable = bool(k.plan.field.get("nullable"))
    candidates = [
        ch for ch in k.changes if ch["old"] != k.current and (ch["old"] is not None or nullable)
    ]
    day = k.plan.start
    if day and _is_day(day) and day < today.isoformat():
        on_day = [ch for ch in k.changes if ch["ts"][:10] == day]
        later = [ch for ch in k.changes if ch["ts"][:10] > day]
        if on_day:  # which value of that day: the person says
            k.options = [ch for ch in candidates if ch["ts"][:10] >= day]
        elif later and len(later) == len(k.changes) == HISTORY_LIMIT:
            k.options = candidates  # the journal read does not reach that day
        elif later:
            first = later[-1]  # changes go newest first
            if first["old"] == k.current:
                k.why = "same"
            elif first in candidates:
                k.target = first
            else:
                k.options = candidates
        else:
            k.why = day
        if not k.options and not k.target and not k.why:
            k.why = "same"
        return
    if not k.changes:
        k.why = "none"
        return
    newest = k.changes[0]
    if str(newest.get("chat_change")) in mine and newest in candidates:
        k.target = newest  # the bot's own last change in this dialog
        return
    k.options = candidates
    if not candidates:
        k.why = "same"


async def _mine(turn: Turn, change_ids: list[Any]) -> set[str]:
    """Which of the journal's chat changes this dialog made (and are not returns already)."""
    ids = set()
    for raw in change_ids:
        try:
            ids.add(uuid.UUID(str(raw)))
        except ValueError:
            continue
    if not ids:
        return set()
    async with turn.services.sm() as session:
        query = select(LeadgenMessage).where(
            LeadgenMessage.dialog_id == turn.dialog_id, LeadgenMessage.id.in_(ids)
        )
        messages = (await session.execute(query)).scalars().all()
    return {str(m.id) for m in messages if not (m.data or {}).get("revert")}


def _option(k: _Key, ch: dict[str, Any]) -> dict[str, Any]:
    return {
        "ref": k.ref(),
        **k.where,
        "ts": ch["ts"],
        "who": ch.get("who") or "",
        "old": ch["old"],
        "new": ch["new"],
        "shown_old": ch.get("shown_old") or "",
        "shown_new": ch.get("shown_new") or "",
        "current": k.current,
    }


def _pick_buttons(n: int) -> list[dict[str, str]]:
    return [{"action": f"{PICK}{i}", "label": str(i)} for i in range(1, n + 1)]


async def _pick(turn: Turn, pending: dict[str, Any], numbers: list[int]) -> Reply:
    """The numbers of the list → the values before those changes come back."""
    if pending.get("kind") != "pick":
        return Reply(texts.NOTHING_TO_CONFIRM)
    options = pending["options"]
    if not numbers or any(not 1 <= n <= len(options) for n in numbers):
        return Reply(
            texts.PICK_NUMBER,
            buttons=_pick_buttons(len(options)),
            pending={**pending, "message_id": str(turn.bot_id)},
        )
    chosen: dict[tuple[str, str, str], dict[str, Any]] = {}
    for n in numbers:
        o = options[n - 1]
        key = (o["ref"]["field"], str(o["ref"]["object"]), str(o["ref"]["part"]))
        if key not in chosen or o["ts"] < chosen[key]["ts"]:  # the earliest of a setting
            chosen[key] = o
    changes = [{**o["ref"], "value": o["old"], "expect": o["current"]} for o in chosen.values()]
    return await _revert(turn, changes)


async def _revert(turn: Turn, changes: list[dict[str, Any]], *, confirmed: bool = False) -> Reply:
    body = {
        "actor": turn.actor,
        "changes": changes,
        "confirmed": confirmed,
        "change_id": str(turn.bot_id),
    }
    result = await turn.client.call("apply", body)
    reply = _applied(turn, result, {"kind": "revert", "changes": changes}, title=texts.REVERTED)
    if result.get("status") == "applied":
        reply.data["revert"] = True
    if result.get("status") not in ("applied", "unchanged"):
        return reply
    return await _with_scheduled(turn, result.get("results") or [], reply)


async def _with_scheduled(turn: Turn, results: list[dict[str, Any]], reply: Reply) -> Reply:
    """A returned setting with changes still waiting for later days: drop them too?"""
    entries: list[dict[str, Any]] = []
    keys: list[dict[str, Any]] = []
    for r in results:
        ref = {"field": r["field"], "object": (r.get("object") or {}).get("id"), "part": r["part"]}
        found = (await turn.client.call("scheduled", {"actor": turn.actor, **ref})).get(
            "scheduled"
        ) or []
        if found:
            entries += found
            keys.append(ref)
    if not entries:
        return reply
    reply.text += "\n\n" + texts.still_scheduled(entries)
    reply.buttons = [*reply.buttons, *DROP_BUTTONS]
    reply.pending = {"kind": "drop", "keys": keys, "message_id": str(turn.bot_id)}
    return reply


async def _drop_scheduled(turn: Turn, keys: list[dict[str, Any]]) -> Reply:
    cancelled: list[dict[str, Any]] = []
    for ref in keys:
        found = await turn.client.call("scheduled/cancel", {"actor": turn.actor, **ref})
        cancelled += found.get("cancelled") or []
    return Reply(texts.dropped(cancelled))


# --- undo --------------------------------------------------------------------------------


async def _undo(turn: Turn, message: LeadgenMessage) -> Reply:
    data = message.data or {}
    if data.get("kind") != "applied" or data.get("undone"):
        return Reply(texts.UNDO_DONE_ALREADY)
    results = data.get("results") or []
    body = {"actor": turn.actor, "results": results, "undo_of": str(message.id)}
    if data.get("cancel"):  # a change by day: its later steps go too
        body["cancel"] = data["cancel"]
    result = await turn.client.call("undo", body)
    pending = {"kind": "undo", "results": results, "undo_of": str(message.id)}
    if data.get("cancel"):
        pending["cancel"] = data["cancel"]
    return _applied(turn, result, pending, undo_of=str(message.id))


async def _undo_last(turn: Turn) -> Reply:
    """«Верни як було» in the dialog: the last change of the bot that is not undone yet."""
    async with turn.services.sm() as session:
        query = (
            select(LeadgenMessage)
            .where(
                LeadgenMessage.dialog_id == turn.dialog_id,
                LeadgenMessage.role == BOT,
                LeadgenMessage.data["kind"].astext == "applied",
            )
            .order_by(LeadgenMessage.id.desc())
            .limit(20)
        )
        messages = (await session.execute(query)).scalars().all()
    # a change of the person's, not one that gave back an earlier one
    last = next(
        (m for m in messages if not (m.data or {}).get("undone") and not m.data.get("undo_of")),
        None,
    )
    if last is None:
        return Reply(texts.NOTHING_TO_UNDO)
    return await _undo(turn, last)
