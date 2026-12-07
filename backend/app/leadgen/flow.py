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
  last value (`state.pending` kind «after»).
"""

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
from app.leadgen import texts
from app.leadgen.client import LeadgenClient, LeadgenError
from app.leadgen.understand import ALL, Catalog, Plan, plan, understand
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
        "at": m.created_at.isoformat(),
    }


# --- entry points ------------------------------------------------------------------


async def on_message(
    services: "Services", actor: dict[str, Any], text: str
) -> list[dict[str, Any]]:
    text = text.strip()[:MESSAGE_LIMIT]
    return await _turn(services, actor, text, lambda turn: _respond(turn, text))


async def on_button(
    services: "Services", actor: dict[str, Any], message_id: uuid.UUID, action: str
) -> list[dict[str, Any]]:
    async with services.sm() as session:
        dialog = await _find_dialog(session, actor)
        message = await session.get(LeadgenMessage, message_id)
    if dialog is None or message is None or message.dialog_id != dialog.id:
        raise NotFound("leadgen.message_not_found")
    label = {
        "undo": texts.UNDO_BUTTON,
        "yes": texts.YES,
        "no": texts.NO,
        "back": texts.BACK_BUTTON,
        "keep": texts.KEEP_BUTTON,
    }[action]

    async def respond(turn: Turn) -> Reply:
        if action == "undo":
            return await _undo(turn, message)
        pending = turn.pending
        if pending is None or pending.get("message_id") != str(message.id):
            return Reply(texts.NOTHING_TO_CONFIRM)
        if action == "no":
            return Reply(texts.CANCELLED)
        if action in ("back", "keep"):
            return await _after_answer(turn, pending, back=action == "back")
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
) -> list[dict[str, Any]]:
    client = LeadgenClient(services)  # leadgen.off before anything is written
    async with services.sm() as session, session.begin():
        dialog = await _dialog(session, actor)
        recent = await _recent(session, dialog.id, DIALOG_MESSAGES)
        asked = LeadgenMessage(id=new_id(), dialog_id=dialog.id, role=USER, text=text, data={})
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
            await _drop_buttons(session, old["message_id"], {"yes", "no", "back", "keep"})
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
    data["buttons"] = [b for b in data.get("buttons") or [] if b.get("action") not in actions]
    if undone:
        data["undone"] = True
    message.data = data


# --- the reply to a message ----------------------------------------------------------


async def _respond(turn: Turn, text: str) -> Reply:
    word = " ".join(text.casefold().strip(" .!?").split())
    pending = turn.pending
    if pending and pending.get("kind") == "after" and word in BACK_WORDS | KEEP_WORDS:
        return await _after_answer(turn, pending, back=word in BACK_WORDS)
    if pending and word in YES_WORDS:
        return await _confirmed(turn, pending)
    if pending and word in NO_WORDS:
        return Reply(texts.CANCELLED)
    catalog = Catalog(await turn.client.catalog(turn.actor, actor_key(turn.actor)))
    dialog = [{"role": "person" if m.role == USER else "bot", "text": m.text} for m in turn.recent]
    command = await understand(turn.services, catalog, dialog, text)
    if command.kind in ("yes", "no"):
        if pending is None:
            return Reply(texts.NOTHING_TO_CONFIRM)
        if command.kind == "no":
            return Reply(texts.CANCELLED)
        return await _confirmed(turn, pending)
    admin = [{"label": texts.OPEN_ADMIN, "url": catalog.admin_url}] if catalog.admin_url else []
    if command.kind == "where":
        return Reply(command.reply or texts.WHERE_LATER, links=admin)
    if command.kind == "report":
        return Reply(texts.REPORT_LATER, links=admin)
    if command.kind == "undo" and pending and pending.get("kind") == "after":
        return await _after_answer(turn, pending, back=True)  # «верни» to «повернути чи…?»
    if command.kind == "undo":
        return await _undo_last(turn)
    if command.kind == "other" or not command.items:
        return Reply(command.reply or texts.NOT_UNDERSTOOD)
    understood = await plan(turn.services, catalog, command, text)
    if understood.unavailable:
        return Reply(texts.unavailable(understood.unavailable), links=admin)
    if understood.ask:
        return Reply(understood.ask)
    if command.kind == "read":
        return await _read(turn, understood.plans)
    return await _change(turn, catalog, understood.plans)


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
    if p.objects != [ALL] and p.part != ALL:
        obj = p.objects[0] if p.objects else None
        return [{"field": key, "object": obj, "part": p.part, "value": p.value}]
    obj = None if p.objects == [ALL] or not p.objects else p.objects[0]
    part = None if p.part in (None, ALL) else p.part
    data = await turn.client.call(
        "read", {"actor": turn.actor, "field": key, "object": obj, "part": part}
    )
    return [
        {
            "field": key,
            "object": (v.get("object") or {}).get("id"),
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
    turn: Turn, result: dict[str, Any], pending: dict[str, Any], *, undo_of: str | None = None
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
            texts.applied(results, scheduled),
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
    title = "Не скасовано" if undo_of else "Не змінено"
    return Reply(texts.errors(result.get("errors") or [], title))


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
    """«Ліміт на день · Аня · LinkedIn» of a change, by the catalog's names."""
    names = {str(o["id"]): o["name"] for o in catalog.objects(p.field)}
    parts = {str(x["code"]): str(x["label"]) for x in p.field.get("parts") or []}
    where = [p.field["label"]]
    if ch.get("object") is not None:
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
