"""A message → what the person wants from lead_gen's settings.

The LLM (`extract`, prompt `leadgen_command`) reads the message with the dialog and the
catalog: the kind of the command and its items (setting, record, part, value, days). The
decisions (`leadgen:*`) check the setting, the record and the part it named against the
catalog; an unsure answer makes the bot ask. Without a rule of its own a `leadgen:*`
question is asked with the threshold 0.7 and below it the bot asks (ask_client).

What can not be done without the person (no record named for a change, two records fit,
no value) comes back as a question for them (`Understood.ask`), its options as buttons
(`Understood.choices`), with what it is about (`item`, `slot`, `keys`): `answer` puts the
reply into that command, which `plan` takes on from there. A message that is a setting's
name (a letter off is fine) is that setting without a decision.
A «покажи» with an unsure setting shows the likely ones instead of asking.
"""

import difflib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.db.models import BelowAction, DecisionType, LlmRole
from app.decisions.engine import DecideContext, DecisionSet, Question, run_decisions
from app.decisions.limits import MAX_CHOICE_OPTIONS
from app.decisions.policy import DecisionPolicy, Rule, load_policy
from app.leadgen import texts
from app.prompts.builtin import LEADGEN_COMMAND, LEADGEN_COMMAND_KEY
from app.prompts.render import render_json, to_text
from app.prompts.store import PromptText, load_prompts

if TYPE_CHECKING:
    from app.services import Services

KINDS = ("change", "read", "undo", "where", "report", "yes", "no", "other")
# kinds whose items name settings of the catalog
SETTING_KINDS = ("change", "read", "undo")
ITEM_PROPS = ("setting", "who", "part", "value", "from", "until", "after")
REPORT_PROPS = ("from", "until", "who")
AFTER = ("back", "keep")  # after the last day: the value before the command / the last one
ALL = "*"
NONE = "none"
DIALOG_MESSAGES = 8
RECORDS_PER_KIND = 100
OPTIONS_PER_SETTING = 60
THRESHOLD = 0.7
PAGES_SHOWN = 3  # links of a «де подивитись»
LIKELY_SHOWN = 3  # settings named in «Яке саме налаштування», shown for an unsure «покажи»
CHOICES = 12  # options of a question shown as buttons; more — only in the text
WORD_MATCH = 0.75  # a word of a setting's name typed a letter off («акаунт») still counts
# the kinds a value written as a JSON object / array can be for (`parse_value`)
FORMS: dict[type, tuple[str, ...]] = {dict: ("window",), list: ("multi", "lines", "dates")}

DEFAULT_PROMPT = PromptText(LEADGEN_COMMAND_KEY, 0, to_text(LEADGEN_COMMAND))

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(KINDS)},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {p: {"type": "string"} for p in ITEM_PROPS},
                "required": list(ITEM_PROPS),
                "additionalProperties": False,
            },
        },
        "reply": {"type": "string"},
        "pages": {"type": "array", "items": {"type": "integer"}},
        "report": {
            "type": "object",
            "properties": {p: {"type": "string"} for p in REPORT_PROPS},
            "required": list(REPORT_PROPS),
            "additionalProperties": False,
        },
    },
    "required": ["kind", "items", "reply", "pages", "report"],
    "additionalProperties": False,
}


@dataclass
class Item:
    """One item of a command as the LLM read it: the person's words, not ids yet."""

    setting: str = ""
    who: str = ""
    part: str = ""
    value: str = ""
    start: str = ""
    until: str = ""
    after: str = ""  # AFTER or "" (not said)

    @classmethod
    def of(cls, raw: Any) -> "Item":
        raw = raw if isinstance(raw, dict) else {}

        def text(name: str) -> str:
            value = raw.get(name)
            if value is None:
                return ""
            if not isinstance(value, str):  # a model without structured output
                value = json.dumps(value, ensure_ascii=False)
            return value.strip()

        value = text("value")
        return cls(
            text("setting"),
            text("who"),
            text("part"),
            "" if parse_value(value) == {} else value,  # a window with nothing said: no value
            text("from"),
            text("until"),
            text("after") if text("after") in AFTER else "",
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "setting": self.setting,
            "who": self.who,
            "part": self.part,
            "value": self.value,
            "from": self.start,
            "until": self.until,
            "after": self.after,
        }


@dataclass
class Report:
    """The period and the runner of a «скільки відправили…» as the LLM read them; empty
    strings — not said (lead_gen takes today and everyone)."""

    start: str = ""
    until: str = ""
    who: str = ""

    @classmethod
    def of(cls, raw: Any) -> "Report":
        raw = raw if isinstance(raw, dict) else {}
        text = {
            p: (raw.get(p) if isinstance(raw.get(p), str) else "").strip() for p in REPORT_PROPS
        }
        return cls(text["from"], text["until"], text["who"])


@dataclass
class Command:
    kind: str
    items: list[Item] = field(default_factory=list)
    reply: str = ""
    pages: list[int] = field(default_factory=list)  # numbers of the catalog's pages, from 1
    report: Report = field(default_factory=Report)

    @classmethod
    def of(cls, raw: Any) -> "Command":
        raw = raw if isinstance(raw, dict) else {}
        kind = raw.get("kind") if raw.get("kind") in KINDS else "other"
        items = raw.get("items") if isinstance(raw.get("items"), list) else []
        reply = raw.get("reply") if isinstance(raw.get("reply"), str) else ""
        pages = raw.get("pages") if isinstance(raw.get("pages"), list) else []
        numbers = [n for n in pages if isinstance(n, int) and not isinstance(n, bool)]
        return cls(
            kind,
            [Item.of(i) for i in items],
            reply.strip(),
            numbers,
            Report.of(raw.get("report")),
        )

    def to_data(self) -> dict[str, Any]:
        """The kind and the items, as `of` reads them: kept while the bot asks about them."""
        return {"kind": self.kind, "items": [i.to_dict() for i in self.items]}


@dataclass
class Plan:
    """One item of a command in lead_gen's terms. `objects`: ids; [ALL] — every record;
    [] — the setting has no records, or none was named (read: all of them). `part`: a
    code or the person's words (lead_gen matches them); ALL — every part; None — none
    named (read: all of them)."""

    field: dict[str, Any]
    objects: list[Any]
    part: str | None
    value: Any
    start: str = ""
    until: str = ""
    after: str = ""
    note: str = ""  # said before the answer: the account named is on this schedule
    own: str = ""  # a change for the account named: its own record, lead_gen copies a shared one


@dataclass
class Ask:
    """A question for the person; `choices` — its options, each one a button."""

    text: str
    choices: list[str] = field(default_factory=list)
    value_of: "Plan | None" = None  # the question is for this plan's new value


def _ask(text: str, choices: list[str]) -> Ask:
    return Ask(text, choices if len(choices) <= CHOICES else [])


@dataclass
class Understood:
    command: Command
    plans: list[Plan] = field(default_factory=list)
    ask: str = ""  # a question for the person instead of doing anything
    choices: list[str] = field(default_factory=list)  # the question's options, as said
    unavailable: list[str] = field(default_factory=list)  # the person's words for a setting
    value_of: Plan | None = None  # `ask` is for this plan's new value: flow adds the current one
    # what `ask` is about, for `answer`: the item (its index in command.items) and what of
    # it («setting», «who», «part», «value»); the keys of the settings picked per item
    item: int = -1
    slot: str = ""
    keys: list[str] | None = None


class Catalog:
    """lead_gen's catalog (POST /api/control/catalog) with lookups."""

    def __init__(self, data: dict[str, Any]):
        self.data = data
        self.fields: dict[str, dict[str, Any]] = {f["key"]: f for f in data.get("fields") or []}
        self.targets: dict[str, dict[str, Any]] = {t["code"]: t for t in data.get("targets") or []}
        self.today: str = data.get("today") or ""
        self.admin_url: str = data.get("admin_url") or ""
        self.pages: list[dict[str, Any]] = [
            p for p in data.get("pages") or [] if isinstance(p, dict) and p.get("url")
        ]

    def target(self, field: dict[str, Any]) -> dict[str, Any] | None:
        return self.targets.get(field.get("target") or "")

    def objects(self, field: dict[str, Any]) -> list[dict[str, Any]]:
        target = self.target(field)
        return list(target.get("objects") or []) if target else []

    def settings_view(self) -> list[dict[str, Any]]:
        """The settings as the LLM sees them: short, no urls."""
        out = []
        for f in self.fields.values():
            entry: dict[str, Any] = {"key": f["key"], "label": f["label"], "kind": f["kind"]}
            target = self.target(f)
            if target:
                entry["record"] = target["label"]
            if f.get("parts"):
                entry["parts"] = [p["label"] for p in f["parts"]]
            elif f.get("part_label"):
                entry["parts"] = f["part_label"]
            if f.get("options"):
                entry["options"] = [
                    {"value": o["value"], "label": o["label"]}
                    for o in f["options"][:OPTIONS_PER_SETTING]
                ]
            if f.get("nullable") and f.get("null_text"):
                entry["empty"] = f["null_text"]
            if f.get("help"):
                entry["help"] = f["help"]
            out.append(entry)
        return out

    def pages_view(self) -> list[dict[str, Any]]:
        """The admin pages as the LLM sees them: a number to pick, no urls."""
        return [
            {"n": n, "section": p.get("section") or "", "title": p.get("title") or ""}
            for n, p in enumerate(self.pages, 1)
        ]

    def page_links(self, numbers: list[int]) -> list[dict[str, str]]:
        """The pages the LLM picked (numbers of `pages_view`) as links; unknown numbers
        and repeats are skipped."""
        out: list[dict[str, str]] = []
        for n in numbers:
            if not 1 <= n <= len(self.pages):
                continue
            p = self.pages[n - 1]
            if any(link["url"] == p["url"] for link in out):
                continue
            label = " · ".join(x for x in (p.get("section"), p.get("title")) if x)
            out.append({"label": label or p["url"], "url": p["url"]})
            if len(out) == PAGES_SHOWN:
                break
        return out

    def records_view(self) -> dict[str, list[str]]:
        return {
            t["label"]: [o["name"] for o in (t.get("objects") or [])[:RECORDS_PER_KIND]]
            for t in self.targets.values()
        }

    def criterion(self, f: dict[str, Any]) -> str:
        target = self.target(f)
        text = f["label"] + (f" — {target['label']}" if target else "")
        return f"{text}. {f['help']}" if f.get("help") else text


async def understand(
    services: "Services", catalog: Catalog, dialog: list[dict[str, str]], text: str
) -> Command:
    """The message → the command, as the LLM read it."""
    prompts = await load_prompts(services.sm, None, [LEADGEN_COMMAND_KEY])
    prompt = prompts.get(LEADGEN_COMMAND_KEY) or DEFAULT_PROMPT
    config = await services.llm.role_config(LlmRole.EXTRACT, None)
    data = render_json(
        prompt.body,
        {
            "settings": catalog.settings_view(),
            "records": catalog.records_view(),
            "pages": catalog.pages_view(),
            "today": catalog.today,
            "dialog": dialog[-DIALOG_MESSAGES:],
            "message": text,
        },
        key=prompt.key,
    )
    result = await services.llm.complete(
        LlmRole.EXTRACT,
        [{"role": "user", "content": to_text(data)}],
        tenant_id=None,
        schema=SCHEMA if config.model.supports_json_schema else None,
        schema_name="leadgen_command",
        prompt_key=prompt.key,
        prompt_version=prompt.version or None,
    )
    command = Command.of(result.data if result.data is not None else read_json(result.text))
    return _name_is_read(catalog, command, text)


def _name_is_read(catalog: Catalog, command: Command, text: str) -> Command:
    """A message that is only a setting's name, which the LLM did not take as a command
    («Ліміт на день для одного акаунт» after «які ліміти?»), shows that setting: reading
    changes nothing, while «подивитися чи змінити?» only stalls the person."""
    if command.kind != "other" and (command.kind != "read" or command.items):
        return command
    key = named_field(catalog, text)
    if key is None:
        return command
    item = Item(setting=str(catalog.fields[key]["label"]))
    return Command("read", [item], pages=command.pages)


def read_json(text: str) -> dict[str, Any] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def leadgen_policy(services: "Services") -> DecisionPolicy:
    """The shared rules; `leadgen:*` without a rule of its own asks the person below 0.7."""
    async with services.sm() as session:
        policy = await load_policy(session, None)
    if policy.pattern_for("leadgen:field:0") in (None, "*"):
        policy.rules["leadgen:*"] = Rule(
            "leadgen:*", threshold=THRESHOLD, below=BelowAction.ASK_CLIENT
        )
    return policy


SLOTS = ("setting", "who", "part", "value")


def answer(
    catalog: Catalog, command: Command, keys: list[str | None], item: int, slot: str, said: str
) -> tuple[Command, list[str] | None]:
    """The person's answer to the bot's question (a button, or the value typed) put into
    the command the question was about: it goes on from there, not read again from the
    dialog, where an earlier request could mix in. → the command and the settings' keys
    (None: pick them again)."""
    items = [Item.of(i.to_dict()) for i in command.items]
    keys = list(keys)
    one = items[item]
    if slot == "setting":
        key = next((k for k, f in catalog.fields.items() if f["label"] == said), None)
        keys[item], one.setting = key, key or said
    elif slot == "who":
        one.who = ALL if said == texts.TO_ALL else said
    elif slot == "part":
        one.part = ALL if said == texts.EVERY_PART else said
    else:
        one.value = said
    picked = [k for k in keys if k in catalog.fields]
    return Command(command.kind, items), picked if len(picked) == len(keys) else None


async def plan(
    services: "Services",
    catalog: Catalog,
    command: Command,
    text: str,
    keys: list[str] | None = None,
) -> Understood:
    """The command's items → lead_gen's fields, records and parts; the first thing that
    needs the person becomes `ask`. A «покажи» whose setting is unsure shows each likely
    one (`guess`): one whose record or part does not fit is left out, not asked about.
    `keys`: the settings already picked per item (the command goes on after an answer)."""
    out = Understood(command)
    if command.kind not in SETTING_KINDS or not command.items:
        return out
    policy = await leadgen_policy(services)
    ctx = DecideContext(tenant_id=None, policy=policy)
    picked: list[str | list[str] | None]
    if keys is not None:
        picked = list(keys)
    else:
        picked = await _pick_fields(services, catalog, command, text, ctx)
    out.keys = [k if isinstance(k, str) else "" for k in picked]
    found: list[tuple[Item, Plan, bool]] = []  # an item, its plan, whether it is a guess
    for n, (item, key) in enumerate(zip(command.items, picked, strict=True)):
        if isinstance(key, list) and command.kind != "read":  # unsure: ask
            labels = [catalog.fields[k]["label"] for k in key]
            out.ask, out.choices = texts.which_setting(labels), labels
            out.item, out.slot = n, "setting"
            return out
        if key is None:
            out.unavailable.append(item.setting or text)
            continue
        for k in key if isinstance(key, list) else [key]:
            f = catalog.fields[k]
            p = Plan(f, [], None, None, item.start, item.until, item.after)
            found.append((item, p, isinstance(key, list)))
    if out.unavailable:
        return out
    # records and parts: exact matches first, the decisions for the rest. After an answer
    # (`keys`) the message is the answer: what the command has was checked before
    unsaid: set[int] = set()  # items whose part the message does not say: the LLM's guess
    if keys is None:
        for i, (item, p, _) in enumerate(found):
            _account_said(item, p, catalog, text)
            if not _part_said(item, p, text):
                unsaid.add(i)
    questions: list[Question] = []
    for i, (item, p, _) in enumerate(found):
        questions += _record_question(i, item, p, catalog)
        questions += _part_question(i, item, p, said=i not in unsaid)
    items = [
        {**item.to_dict(), "setting": p.field["label"], **({"part": ""} if i in unsaid else {})}
        for i, (item, p, _) in enumerate(found)
    ]
    state = to_text({"message": text, "items": items})
    decided = await run_decisions(services, state, questions, ctx) if questions else DecisionSet()
    for i in unsaid:  # the part the message names in other words, or none: the bot asks
        key = f"leadgen:part:{i}"
        sure = not decided.is_unsure(key) and decided.value(key) not in (None, NONE)
        found[i][0].part = str(decided.value(key)) if sure else ""
    left_out: Ask | None = None  # the question of the first guess left out
    for i, (item, p, guess) in enumerate(found):
        ask, slot = _resolve_record(i, item, p, catalog, command.kind, decided), "who"
        if ask is None:
            ask, slot = _resolve_part(i, item, p, command.kind, decided), "part"
        if ask is None:
            ask, slot = _resolve_value(item, p, command.kind), "value"
        if ask is None:
            out.plans.append(p)
        elif guess:
            left_out = left_out or ask
        else:
            out.ask, out.choices, out.value_of = ask.text, ask.choices, ask.value_of
            out.item = next(n for n, it in enumerate(command.items) if it is item)
            out.slot = slot
            return out
    if not out.plans and left_out:
        out.ask, out.choices = left_out.text, left_out.choices
    return out


# --- the setting -------------------------------------------------------------------


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


# one letter in Ukrainian and Russian spelling of a name: the LLM writes «Стандартный»
# for the schedule «Стандартний», «Михеева» for «Михеєв»
_ONE_LETTER = str.maketrans("ыіїэєёґ", "иииееег")


def _fold(word: str) -> str:
    return word.casefold().translate(_ONE_LETTER)


def _same_words(said: list[str], label: list[str]) -> bool:
    return len(said) == len(label) and all(
        a == b or difflib.SequenceMatcher(None, a, b).ratio() >= WORD_MATCH
        for a, b in zip(said, label, strict=True)
    )


def named_field(catalog: Catalog, text: str) -> str | None:
    """The setting whose name the message is: its words in its order, a letter off in a
    word is fine («Ліміт на день для одного акаунт»); a word missing or another one — not
    («ліміт на для одного акаунта» is a day's or a week's). Two names fit — None."""
    said = _plain(text).split()
    if not said:
        return None
    keys = [k for k, f in catalog.fields.items() if _same_words(said, _plain(f["label"]).split())]
    return keys[0] if len(keys) == 1 else None


async def _pick_fields(
    services: "Services", catalog: Catalog, command: Command, text: str, ctx: DecideContext
) -> list[str | list[str] | None]:
    """A key of the catalog per item; None — none fits; a list — unsure, the likely ones
    (those the model did not rule out). Unsure, but the value's form fits one of the likely
    ones only (a window's days) — that one."""
    named = named_field(catalog, text) if len(command.items) == 1 else None
    if named:
        return [named]
    criteria = {k: catalog.criterion(f) for k, f in catalog.fields.items()}
    if len(criteria) >= MAX_CHOICE_OPTIONS:  # too many to ask: the LLM's key, if any
        return [i.setting if i.setting in catalog.fields else None for i in command.items]
    criteria[NONE] = "None of these settings: something else"
    questions = [
        Question(
            f"leadgen:field:{i}",
            DecisionType.CHOICE,
            f"Which setting of the lead generation system does item {i + 1} of 'items' "
            "mean? The person's words are in 'message'",
            criteria,
            neutral=NONE,
        )
        for i in range(len(command.items))
    ]
    state = to_text({"message": text, "items": [_item_state(it, catalog) for it in command.items]})
    decided = await run_decisions(services, state, questions, ctx)
    out: list[str | list[str] | None] = []
    for i, item in enumerate(command.items):
        key = f"leadgen:field:{i}"
        if decided.is_unsure(key):
            chance = decided.answers[key].probabilities
            likely = [k for k in sorted(chance, key=lambda k: -chance[k]) if k in catalog.fields]
            likely = [k for k in likely if chance[k] > 0] or likely
            fit = _fitting(catalog, likely, item.value)
            if len(fit) == 1:  # the value fits one of them only: that one, not a question
                out.append(fit[0])
                continue
            likely = (fit or likely)[:LIKELY_SHOWN]
            if not likely and item.setting in catalog.fields:
                likely = [item.setting]
            out.append(likely or None)
            continue
        value = decided.value(key)
        out.append(value if value in catalog.fields else None)
    return out


def _fitting(catalog: Catalog, keys: list[str], value: str) -> list[str]:
    """The settings among `keys` the value's form fits: a window is a JSON object, lists
    are JSON arrays («на вихідних теж» is {"days": [...]}: «вікно роботи», not «канал
    увімкнено»). A value of another form or none rules nothing out."""
    said = parse_value(value) if value else None
    kinds = next((k for form, k in FORMS.items() if isinstance(said, form)), None)
    if kinds is None:
        return list(keys)
    return [k for k in keys if catalog.fields[k].get("kind") in kinds]


def _item_state(item: Item, catalog: Catalog) -> dict[str, str]:
    """An item for the decisions: the setting as the LLM understood it, by its label."""
    out = item.to_dict()
    f = catalog.fields.get(item.setting)
    out["setting"] = f["label"] if f else item.setting
    return out


# --- the record --------------------------------------------------------------------


def _record_word(who: str) -> str:
    """«розклад «Стандартний»» (a button names the record with its kind) → «стандартний»."""
    word = " ".join(who.casefold().split())
    quoted = re.fullmatch(r"(?:[^«»]*\s)?«([^«»]+)»", word)
    return quoted.group(1).strip() if quoted else word


def _match_record(objects: list[dict[str, Any]], who: str) -> dict[str, Any] | None:
    word = _fold(_record_word(who))
    for o in objects:
        if str(o["id"]) == who or _fold(o["name"]) == word:
            return o
    return None


def _match_user(objects: list[dict[str, Any]], who: str) -> tuple[dict[str, Any], str] | None:
    """The record a named account works by («вікно роботи для Ані» — Аня's schedule)."""
    word = _fold(_record_word(who))
    for o in objects:
        for name in o.get("used_by") or []:
            if _fold(name) == word:
                return o, name
    return None


def _said(name: str, words: list[str]) -> bool:
    """`name` is among the message's `words` in any grammatical case: each of its words
    begins one of them, its last letter aside («Ані», «Петру» for «Аня», «Петро»; і and о
    are one letter here: «збору» for «Збір»; Russian spelling too: «Михеева» for «Михеєв»)."""
    words = [_fold(w.replace("і", "о")) for w in words]
    return all(
        any(w.startswith(n[:-1] if len(n) > 2 else n) and len(w) <= len(n) + 3 for w in words)
        for n in _fold(_plain(name).replace("і", "о")).split()
    )


def _named(name: str, words: list[str]) -> bool:
    """Looser than `_said`, to keep what the LLM took: a word of the name without its
    ending is among `words` («Нічний» in «нічного», «ночного»)."""
    words = [_fold(w.replace("і", "о")) for w in words]
    stems = [
        n[:-2] if len(n) > 5 else n[:-1] if len(n) > 2 else n
        for n in _fold(_plain(name).replace("і", "о")).split()
    ]
    return any(w.startswith(stem) for stem in stems for w in words)


def _account_said(item: Item, p: Plan, catalog: Catalog, text: str) -> None:
    """The LLM took the record from the dialog (the schedule chosen for the same request
    before) while the message itself names an account working by a record of the setting
    («…збір для Ані»): the message wins, so the bot says whose record it is and with whom
    it is shared instead of changing it for all of them unasked. The message names neither
    a record nor an account and the setting has a record by default (the schedule
    «Стандартний»): the command is about that one, the dialog's is not carried over."""
    if item.who in ("", ALL):
        return
    objects = catalog.objects(p.field)
    found = _match_record(objects, item.who)
    words = _plain(text).split()
    if found is not None and _said(found["name"], words):
        return
    users = [n for o in objects for n in o.get("used_by") or [] if _said(n, words)]
    if found is not None and len(users) == 1:
        item.who = users[0]
        return
    target = catalog.target(p.field) or {}
    if not users and _default(target, objects) and not _named(_record_word(item.who), words):
        item.who = ""


def _default(target: dict[str, Any], objects: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The record a command means when it names none (the schedule «Стандартний»)."""
    ref = target.get("default")
    return next((o for o in objects if ref is not None and o["id"] == ref), None)


def _users(objects: list[dict[str, Any]]) -> dict[str, list[str]]:
    return {o["name"]: list(o.get("used_by") or []) for o in objects}


def _choices(objects: list[dict[str, Any]], user_kind: str) -> dict[str, str]:
    """The options of the record question: each record and, when they fit, the accounts
    working by each (key «id@n»), so an account named gives its own record."""
    criteria = {}
    for o in objects:
        users = list(o.get("used_by") or [])
        criteria[str(o["id"])] = o["name"] + (
            f" ({user_kind}: {', '.join(users)})" if users else ""
        )
    users = [(o, n, name) for o in objects for n, name in enumerate(o.get("used_by") or [])]
    if users and len(objects) + len(users) < MAX_CHOICE_OPTIONS:
        for o, n, name in users:
            criteria[f"{o['id']}@{n}"] = f"{user_kind} {name}".strip()
    return criteria


def _chosen(objects: list[dict[str, Any]], key: str) -> tuple[dict[str, Any] | None, str]:
    """An option of `_choices` → the record and the account named, if one was."""
    ref, _, n = key.partition("@")
    found = next((o for o in objects if str(o["id"]) == ref), None)
    users = list((found or {}).get("used_by") or [])
    user = users[int(n)] if found and n.isdigit() and int(n) < len(users) else ""
    return found, user


def _record_question(i: int, item: Item, p: Plan, catalog: Catalog) -> list[Question]:
    objects = catalog.objects(p.field)
    if not objects or item.who in ("", ALL) or _match_record(objects, item.who):
        return []
    if _match_user(objects, item.who) or len(objects) >= MAX_CHOICE_OPTIONS:
        return []  # an account of the record; or lead_gen looks the words up itself
    target = catalog.target(p.field) or {}
    criteria = _choices(objects, target.get("used_by_label") or "")
    criteria[NONE] = "None of these"
    label = target.get("label") or "record"
    users = (
        f", or a {target['used_by_label']} that works by it" if target.get("used_by_label") else ""
    )
    return [
        Question(
            f"leadgen:object:{i}",
            DecisionType.CHOICE,
            f"Which {label} does the person mean by '{item.who}' in item {i + 1} of 'items'? "
            f"The words may name it in another grammatical case or a short form{users}",
            criteria,
            neutral=NONE,
        )
    ]


def _resolve_record(
    i: int, item: Item, p: Plan, catalog: Catalog, kind: str, decided: DecisionSet
) -> Ask | None:
    target = catalog.target(p.field)
    if target is None:
        return None
    objects = catalog.objects(p.field)
    if item.who == ALL:
        p.objects = [ALL]
        return None
    label, users = p.field["label"], _users(objects)
    if not item.who:
        names = [o["name"] for o in objects]
        default = _default(target, objects) if kind == "change" else None
        if len(objects) == 1 or default is not None:
            p.objects = [(default or objects[0])["id"]]
        elif kind == "change":
            choices = [*names, texts.TO_ALL] if names else []
            return _ask(texts.for_whom(label, target["label"], names, users), choices)
        return None
    found, user = _match_record(objects, item.who), ""
    if found is None and (hit := _match_user(objects, item.who)):
        found, user = hit
    if found is None and len(objects) >= MAX_CHOICE_OPTIONS:
        p.objects = [item.who]
        return None
    if found is None:
        key = f"leadgen:object:{i}"
        if decided.is_unsure(key):
            chance = decided.answers[key].probabilities
            keys = [k for k in sorted(chance, key=lambda k: -chance[k]) if k != NONE]
            fit = [k for k in keys if chance[k] > 0] or keys  # without those the model ruled out
            likely: list[str] = []
            for k in fit:
                o, _ = _chosen(objects, k)
                if o is not None and o["name"] not in likely:
                    likely.append(o["name"])
            likely = likely[:3]
            choices = [texts.record(target["label"], n) for n in likely]
            return _ask(
                texts.which_record(item.who, target["label"], label, likely, users), choices
            )
        found, user = _chosen(objects, decided.value(key) or "")
    if found is None:
        names = [o["name"] for o in objects]
        return _ask(texts.no_record(target["label"], label, item.who, names, users), names)
    p.objects = [found["id"]]
    if user:
        return _by_user(p, target, found, user, kind)
    return None


def _by_user(
    p: Plan, target: dict[str, Any], found: dict[str, Any], user: str, kind: str
) -> Ask | None:
    """An account was named for a setting of its record (its schedule): the change is for that
    account only — lead_gen gives it its own copy of a record other accounts share or of the
    default one; a read says whose record it is; a return of a shared one waits for «so, for
    all of them»."""
    user_kind = target.get("used_by_label") or ""
    others = [n for n in found.get("used_by") or [] if n != user]
    shared = bool(others) or found["id"] == target.get("default")
    if kind == "change":
        p.own = user
        if shared:
            p.note = texts.own_record(user_kind, user, target["label"], found["name"])
            return None
    elif others and kind != "read":
        text = texts.shared_record(
            p.field["label"], target["label"], found["name"], user_kind, user, others
        )
        return _ask(text, [texts.record(target["label"], found["name"])])
    p.note = texts.record_of(user_kind, user, target["label"], found["name"])
    return None


# --- the part ----------------------------------------------------------------------


def _match_part(parts: list[dict[str, Any]], word: str) -> dict[str, Any] | None:
    word = word.casefold()
    for part in parts:
        if str(part["code"]).casefold() == word or str(part["label"]).casefold() == word:
            return part
    return None


def _part_said(item: Item, p: Plan, text: str) -> bool:
    """False: the LLM gave one of the setting's parts the message does not say in any case
    — taken from the dialog, an earlier request's («…збір…» before «постав вікно роботи
    для Ані з 10 до 18»). A part that is not one of them goes to the decision anyway."""
    found = _match_part(p.field.get("parts") or [], item.part) if item.part != ALL else None
    return found is None or _said(str(found["label"]), _plain(text).split())


def names_other(field: dict[str, Any], asked: Item, item: Item, text: str) -> bool:
    """The message itself names a part or a record other than the asked command's («…збір
    для Ані…» typed to «Яке нове значення?» of «Відправка»): a new command, not the value
    asked for."""
    words = _plain(text).split()
    parts = field.get("parts") or []
    part = _match_part(parts, item.part) if item.part not in ("", ALL) else None
    if part is not None and _said(str(part["label"]), words):
        was = _match_part(parts, asked.part) if asked.part not in ("", ALL) else None
        if was is None or was["code"] != part["code"]:
            return True
    who, was = _record_word(item.who), _record_word(asked.who)
    if item.who in ("", ALL) or not _said(who, words):
        return False
    return not (_said(was, who.split()) or _said(who, was.split()))  # «Ані» is «Аня»


def _part_question(i: int, item: Item, p: Plan, said: bool = True) -> list[Question]:
    """`said` False: the part is not in the message — which one the message itself names
    in other words, if any."""
    parts = p.field.get("parts") or []
    if not parts or item.part in ("", ALL) or (said and _match_part(parts, item.part)):
        return []
    criteria = {str(part["code"]): str(part["label"]) for part in parts}
    what = f"{p.field.get('part_label') or 'part'} of «{p.field['label']}»"
    if said:
        criteria[NONE] = "None of these"
        text = f"Which {what} does the person mean by '{item.part}' in item {i + 1} of 'items'?"
    else:
        criteria[NONE] = "The message names none of them"
        text = (
            f"Which {what} does the person's 'message' itself name for item {i + 1} of "
            "'items', in any words? A part only from earlier in the dialog does not count"
        )
    return [Question(f"leadgen:part:{i}", DecisionType.CHOICE, text, criteria, neutral=NONE)]


def _resolve_part(i: int, item: Item, p: Plan, kind: str, decided: DecisionSet) -> Ask | None:
    parts = p.field.get("parts")
    if parts is None and not p.field.get("part_label"):
        return None  # the setting has no parts
    if item.part == ALL:
        p.part = ALL
        return None
    if not parts:  # parts lead_gen reads from the words (a day of the curve)
        if item.part:
            p.part = item.part
        elif kind == "change":
            return _ask(texts.which_part(p.field, []), [])
        return None
    labels = [str(x["label"]) for x in parts]
    if not item.part:
        if len(parts) == 1:
            p.part = str(parts[0]["code"])
        elif kind == "change":
            return _ask(texts.which_part(p.field, labels), [*labels, texts.EVERY_PART])
        return None
    found = _match_part(parts, item.part)
    if found is None:
        key = f"leadgen:part:{i}"
        if decided.is_unsure(key) or decided.value(key) in (None, NONE):
            text = texts.which_part(p.field, labels, item.part)
            return _ask(text, [*labels, texts.EVERY_PART])
        p.part = decided.value(key)
        return None
    p.part = str(found["code"])
    return None


# --- the value ---------------------------------------------------------------------


def _resolve_value(item: Item, p: Plan, kind: str) -> Ask | None:
    if kind != "change":
        return None
    if not item.value:
        options = [str(o["label"]) for o in p.field.get("options") or []]
        ask = _ask(texts.which_value(p.field), options if p.field.get("kind") == "choice" else [])
        ask.value_of = p
        return ask
    p.value = parse_value(item.value)
    return None


def parse_value(text: str) -> Any:
    """The LLM writes lists and windows as JSON; the rest goes as said (lead_gen reads
    numbers, yes / no and option labels itself)."""
    if text[:1] in "[{":
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text
