"""The lead_gen chat: /v1/leadgen/* against a stub of lead_gen's control API."""

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.db.models import BelowAction, LlmRole
from app.decisions.fake import FakeDecider
from app.llm.openai_client import LLMTransportError
from tests.conftest import chat_reply
from tests.factories import make_model

TOKEN = "lg-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
ANNA = {"via": "admin", "user": "anna"}
NAMES = {1: "Аня", 2: "Боря"}
TODAY = "2026-12-07"
DAYS = {
    TODAY: "сьогодні",
    "2026-12-08": "завтра",
    "2026-12-09": "ср 09.12",
    "2026-12-10": "чт 10.12",
}
PAGES = [
    {
        "section": "Розсилка",
        "title": "Повідомлення",
        "url": "https://lg.test/admin/outreach/message/",
    },
    {
        "section": "Система",
        "title": "Статистика по днях",
        "url": "https://lg.test/admin/core/statdaily/",
    },
    {"section": "Система", "title": "Користувачі", "url": "https://lg.test/admin/auth/user/"},
]
KIND = "виконавець"  # lead_gen's label of the runner records
FIELDS: dict[str, dict[str, Any]] = {
    "runner.day_limit": {"label": "Ліміт на день", "kind": "int", "critical": False},
    "runner.enabled": {"label": "Увімкнено", "kind": "bool", "critical": True},
}


def _describe(key: str) -> dict[str, Any]:
    f = FIELDS[key]
    return {
        "key": key,
        "label": f["label"],
        "kind": f["kind"],
        "service": "core",
        "target": "runner",
        "help": "",
        "parts": None,
        "part_label": "",
        "options": [],
        "nullable": False,
        "null_text": "",
        "critical": f["critical"],
        "url": "https://lg.test/admin/runner/",
    }


def _value(kind: str, raw: Any) -> Any:
    if kind == "int":
        return int(raw)
    if isinstance(raw, bool):
        return raw
    return str(raw).casefold() in ("true", "так", "1")


class Leadgen:
    """lead_gen's /api/control/*: two runners, values kept between calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.values: dict[tuple[str, int], Any] = {
            ("runner.day_limit", 1): 5,
            ("runner.day_limit", 2): 5,
            ("runner.enabled", 1): True,
            ("runner.enabled", 2): True,
        }
        self.fail: httpx.Response | Exception | None = None
        # lead_gen's limits check per (field, record): warnings, blocks, plan_text
        self.checks: dict[tuple[str, int], dict[str, Any]] = {}
        # changes for later days by the command's change_id
        self.scheduled: dict[str, list[dict[str, Any]]] = {}
        # the journal per (field, record): changes newest first, as lead_gen's /history
        self.journal: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.clock = 0  # minutes past noon of the changes made through apply

    def paths(self) -> list[str]:
        return [path for path, _ in self.calls]

    def body(self, path: str) -> dict[str, Any]:
        return [b for p, b in self.calls if p == path][-1]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        path = request.url.path.removeprefix("/api/control/")
        body = json.loads(request.content)
        self.calls.append((path, body))
        if isinstance(self.fail, Exception):
            raise self.fail
        if self.fail is not None:
            return self.fail
        routes = {"scheduled": self.scheduled_list, "scheduled/cancel": self.scheduled_cancel}
        out = (routes.get(path) or getattr(self, path))(body)
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json=out)

    def catalog(self, body: dict[str, Any]) -> dict[str, Any]:
        objects = [{"id": i, "name": n, "kind": KIND} for i, n in NAMES.items()]
        return {
            "today": TODAY,
            "admin_url": "https://lg.test/admin/",
            "fields": [_describe(k) for k in FIELDS],
            "targets": [{"code": "runner", "label": "виконавець", "url": "", "objects": objects}],
            "pages": PAGES,
        }

    def report(self, body: dict[str, Any]) -> dict[str, Any] | httpx.Response:
        """lead_gen's /report: one runner — only sends; an unknown one — 422."""
        runner = body.get("runner")
        if runner and runner not in NAMES.values():
            return httpx.Response(422, json={"error": f"Не знайдено виконавця «{runner}»"})
        lines = [{"label": "Запрошень відправлено", "value": 12 if runner else 70}]
        if not runner:
            lines.append({"label": "Відповіли", "value": 3})
        title = "Робота за 01.12–07.12" + (f" · {runner}" if runner else "")
        stats = "https://lg.test/admin/core/statdaily/?day__gte=2026-12-01"
        return {
            "from": body["start"] or TODAY,
            "until": body["until"] or TODAY,
            "title": title,
            "lines": lines,
            "links": [{"label": "Статистика по днях", "url": stats}],
            "note": "Цифри за сьогодні оновлюються раз на 10 хвилин.",
        }

    @staticmethod
    def _shown(value: Any) -> str:
        return ("так" if value else "ні") if isinstance(value, bool) else str(value)

    def read(self, body: dict[str, Any]) -> dict[str, Any]:
        key = body["field"]
        ids = [int(body["object"])] if body.get("object") else list(NAMES)
        values = [
            {
                "object": {"id": i, "name": NAMES[i], "kind": KIND},
                "part": None,
                "part_label": "",
                "value": self.values[(key, i)],
                "shown": self._shown(self.values[(key, i)]),
                "effective": self._shown(self.values[(key, i)]),
                "url": f"https://lg.test/admin/runner/{i}/",
            }
            for i in ids
        ]
        return {"field": key, "label": FIELDS[key]["label"], "values": values, "url": ""}

    def apply(self, body: dict[str, Any]) -> dict[str, Any]:
        conflicts = [
            {"index": i, "field": c["field"], "text": f"Вже змінено: зараз {self._shown(now)}"}
            for i, c in enumerate(body["changes"])
            if "expect" in c and c["expect"] != (now := self.values[(c["field"], int(c["object"]))])
        ]
        if conflicts:
            return {"status": "conflict", "results": [], "confirm": [], "errors": conflicts}
        results = self._results(body["changes"])
        changed = [r for r in results if r["changed"]]
        if not changed:
            return {"status": "unchanged", "results": results, "confirm": [], "errors": []}
        confirm = self._confirm(changed)
        if confirm and not body.get("confirmed"):
            return {"status": "need_confirm", "results": results, "confirm": confirm, "errors": []}
        for r in changed:
            self.values[(r["field"], r["object"]["id"])] = r["new"]
            self.clock += 1
            ts = f"{TODAY}T12:{self.clock:02d}:00+02:00"
            who = (body.get("actor") or {}).get("user") or ""
            entry = journal(ts, r["old"], r["new"], who, body.get("change_id"))
            self.journal.setdefault((r["field"], r["object"]["id"]), []).insert(0, entry)
        return {"status": "applied", "results": results, "confirm": [], "errors": []}

    def history(self, body: dict[str, Any]) -> dict[str, Any]:
        key, obj = body["field"], int(body["object"])
        current = self.read({"field": key, "object": obj})["values"][0]
        changes = self.journal.get((key, obj), [])[: body["limit"]]
        return {"field": key, "label": FIELDS[key]["label"], "current": current, "changes": changes}

    def _waiting(self, body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        return [
            (change_id, e)
            for change_id, entries in self.scheduled.items()
            for e in entries
            if e["field"] == body["field"] and e["object"]["id"] == int(body["object"])
        ]

    def scheduled_list(self, body: dict[str, Any]) -> dict[str, Any]:
        out = [
            {**{k: v for k, v in e.items() if k != "shown_before"}, "change_id": cid, "who": "anna"}
            for cid, e in self._waiting(body)
        ]
        return {"scheduled": sorted(out, key=lambda e: e["day"])}

    def scheduled_cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        gone = self._waiting(body)
        for cid, e in gone:
            self.scheduled[cid].remove(e)
            if not self.scheduled[cid]:
                del self.scheduled[cid]
        out = [{k: v for k, v in e.items() if k != "shown_before"} for _, e in gone]
        return {"cancelled": sorted(out, key=lambda e: e["day"])}

    def _confirm(self, changed: list[dict[str, Any]]) -> list[str]:
        critical = [r for r in changed if r["critical"]]
        confirm = [f"Точно змінити «{r['label']}» для {r['object']['name']}?" for r in critical]
        blocks = [b for r in changed for b in r["blocks"]]
        if blocks:
            confirm += [*blocks[:-1], f"{blocks[-1]} Все одно змінити?"]
        return confirm

    def plan(self, body: dict[str, Any]) -> dict[str, Any]:
        """Today's changes at once, the later ones kept for their day (like lead_gen)."""
        now: list[dict[str, Any]] = []
        later: list[dict[str, Any]] = []
        confirm: list[str] = []
        first: dict[tuple[str, int], Any] = {}
        last: dict[tuple[str, int], Any] = {}
        for step in sorted(body["steps"], key=lambda s: s["day"] or TODAY):
            day = step["day"] or TODAY
            for c in step["changes"]:
                key, obj = c["field"], int(c["object"])
                k = (key, obj)
                first.setdefault(k, self.values[k])
                last.setdefault(k, self.values[k])
                new = first[k] if c.get("back") else _value(FIELDS[key]["kind"], c["value"])
                if day == TODAY:
                    if not c.get("back"):
                        now.append(c)
                        last[(key, obj)] = new
                    continue
                if new == last[(key, obj)]:
                    continue
                if FIELDS[key]["critical"]:
                    confirm.append(f"{DAYS[day]}: Точно змінити «{FIELDS[key]['label']}»?")
                later.append(
                    {
                        "day": day,
                        "day_label": DAYS[day],
                        "field": key,
                        "label": FIELDS[key]["label"],
                        "object": {"id": obj, "name": NAMES[obj], "kind": KIND},
                        "part": None,
                        "part_label": "",
                        "value": new,
                        "shown": self._shown(new),
                        "back": bool(c.get("back")),
                        "url": f"https://lg.test/admin/runner/{obj}/",
                        "shown_before": self._shown(last[(key, obj)]),
                        "critical": FIELDS[key]["critical"],
                    }
                )
                last[(key, obj)] = new
        results = self._results(now)
        confirm = self._confirm([r for r in results if r["changed"]]) + confirm
        out = {"change_id": body["change_id"], "results": results, "scheduled": later}
        if confirm and not body.get("confirmed"):
            return {**out, "status": "need_confirm", "confirm": confirm}
        for r in results:
            self.values[(r["field"], r["object"]["id"])] = r["new"]
        if later:
            self.scheduled[body["change_id"]] = later
        changed = later or [r for r in results if r["changed"]]
        return {**out, "status": "applied" if changed else "unchanged"}

    def _results(self, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results = []
        for c in changes:
            key, obj = c["field"], int(c["object"])
            old, new = self.values[(key, obj)], _value(FIELDS[key]["kind"], c["value"])
            results.append(
                {
                    "field": key,
                    "label": FIELDS[key]["label"],
                    "object": {"id": obj, "name": NAMES[obj], "kind": KIND},
                    "part": None,
                    "part_label": "",
                    "old": old,
                    "new": new,
                    "shown_old": self._shown(old),
                    "shown_new": self._shown(new),
                    "changed": old != new,
                    "critical": FIELDS[key]["critical"],
                    "url": f"https://lg.test/admin/runner/{obj}/",
                    "warnings": [],
                    "blocks": [],
                    "plan_text": "",
                    **self.checks.get((key, obj), {}),
                }
            )
        return results

    def undo(self, body: dict[str, Any]) -> dict[str, Any]:
        changes = [
            {"field": r["field"], "object": r["object"]["id"], "value": r["old"]}
            for r in body["results"]
        ]
        out = self.apply({"changes": changes, "confirmed": body.get("confirmed")})
        if body.get("cancel") and out["status"] in ("applied", "unchanged"):
            gone = self.scheduled.pop(body["cancel"], [])
            out["cancelled"] = [{k: v for k, v in e.items() if k != "shown_before"} for e in gone]
        return out


def journal(
    ts: str, old: Any, new: Any, who: str = "olena", chat_change: str | None = None
) -> dict[str, Any]:
    """One change of lead_gen's journal, as /history gives it."""
    shown = Leadgen._shown
    return {
        "ts": ts,
        "who": who,
        "via": "chat" if chat_change else "admin",
        "chat_change": chat_change,
        "old": old,
        "new": new,
        "shown_old": shown(old),
        "shown_new": shown(new),
    }


def command(
    kind: str,
    *items: dict[str, str],
    reply: str = "",
    pages: tuple[int, ...] = (),
    report: dict[str, str] | None = None,
) -> dict[str, Any]:
    keys = ("setting", "who", "part", "value", "from", "until", "after")
    return {
        "kind": kind,
        "items": [{k: i.get(k, "") for k in keys} for i in items],
        "reply": reply,
        "pages": list(pages),
        "report": {"from": "", "until": "", "who": "", **(report or {})},
    }


@pytest.fixture
async def leadgen(services) -> Leadgen:
    services.settings = services.settings.model_copy(
        update={"leadgen_url": "https://lg.test", "leadgen_control_token": SecretStr(TOKEN)}
    )
    stub = Leadgen()
    services.http = httpx.AsyncClient(transport=httpx.MockTransport(stub))
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    await make_model(services.sm, "openai/extract", roles=(LlmRole.EXTRACT,))
    return stub


async def say(client, fake_llm, text: str, said: dict[str, Any] | None = None, actor=ANNA):
    if said is not None:
        fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))
    r = await client.post(
        "/v1/leadgen/message", json={"actor": actor, "text": text}, headers=HEADERS
    )
    assert r.status_code == 200, r.text
    user, bot = r.json()["messages"]
    assert user["role"] == "user" and user["text"] == text
    return bot


async def press(client, message: dict[str, Any], action: str, actor=ANNA) -> dict[str, Any]:
    body = {"actor": actor, "message_id": message["id"], "action": action}
    r = await client.post("/v1/leadgen/button", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()["messages"][1]


async def history(client, actor=ANNA) -> list[dict[str, Any]]:
    r = await client.post("/v1/leadgen/history", json={"actor": actor}, headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def actions(message: dict[str, Any]) -> list[str]:
    return [b["action"] for b in message["buttons"]]


# --- change and undo ------------------------------------------------------------------


async def test_change_applies_at_once_and_the_button_undoes_it(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані ліміт 30 на день", said)

    assert "Ліміт на день · виконавець «Аня»: 5 → 30" in bot["text"]
    assert actions(bot) == ["undo"]
    assert bot["links"] == [
        {"label": "Відкрити в адмінці", "url": "https://lg.test/admin/runner/1/"}
    ]
    assert leadgen.values[("runner.day_limit", 1)] == 30
    assert leadgen.values[("runner.day_limit", 2)] == 5
    assert leadgen.body("apply")["change_id"] == bot["id"]
    assert leadgen.body("apply")["actor"] == ANNA

    undone = await press(client, bot, "undo")
    assert "Повернуто як було" in undone["text"] and "30 → 5" in undone["text"]
    assert leadgen.values[("runner.day_limit", 1)] == 5
    assert leadgen.body("undo")["undo_of"] == bot["id"]
    # the change's button is gone: it is undone
    first = next(m for m in await history(client) if m["id"] == bot["id"])
    assert first["buttons"] == []

    again = await press(client, bot, "undo")
    assert again["text"] == "Цю зміну вже скасовано."


async def test_change_for_everyone_takes_the_records_lead_gen_has(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "*", "value": "20"})
    bot = await say(client, fake_llm, "всім ліміт 20", said)

    assert leadgen.values[("runner.day_limit", 1)] == 20
    assert leadgen.values[("runner.day_limit", 2)] == 20
    assert [c["object"] for c in leadgen.body("apply")["changes"]] == [1, 2]
    assert len(bot["links"]) == 2  # one per record, named


async def test_undo_by_words_reverts_the_last_change(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Боря", "value": "7"})
    await say(client, fake_llm, "Борі 7", said)
    bot = await say(client, fake_llm, "верни як було", command("undo"))

    assert "Повернуто як було" in bot["text"]
    assert leadgen.values[("runner.day_limit", 2)] == 5
    nothing = await say(client, fake_llm, "верни як було", command("undo"))
    assert nothing["text"] == "Немає змін, які можна скасувати в цій розмові."


async def test_same_value_changes_nothing(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "5"})
    bot = await say(client, fake_llm, "Ані 5", said)
    assert bot["text"].startswith("Вже так") and "вже 5" in bot["text"]
    assert actions(bot) == []


# --- lead_gen's limits check -----------------------------------------------------------------


async def test_change_shows_warnings_and_the_days_ahead(client, fake_llm, leadgen):
    leadgen.checks[("runner.day_limit", 1)] = {
        "warnings": ["ліміту на тиждень не вистачить — у чт 10.12 вийде 10"],
        "plan_text": "сьогодні: 30; вт 08.12–ср 09.12: 30; чт 10.12: 10",
    }
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30 на день", said)

    assert bot["text"] == (
        "Змінено:\n"
        "• Ліміт на день · виконавець «Аня»: 5 → 30\n"
        "Зверніть увагу:\n"
        "• ліміту на тиждень не вистачить — у чт 10.12 вийде 10\n"
        "По днях: сьогодні: 30; вт 08.12–ср 09.12: 30; чт 10.12: 10"
    )
    assert actions(bot) == ["undo"]


async def test_days_ahead_are_named_per_record_when_there_are_several(client, fake_llm, leadgen):
    leadgen.checks[("runner.day_limit", 1)] = {"plan_text": "сьогодні: 20"}
    leadgen.checks[("runner.day_limit", 2)] = {"plan_text": "сьогодні: 15"}
    said = command("change", {"setting": "runner.day_limit", "who": "*", "value": "20"})
    bot = await say(client, fake_llm, "всім 20", said)

    assert "По днях · Ліміт на день · виконавець «Аня»: сьогодні: 20" in bot["text"]
    assert "По днях · Ліміт на день · виконавець «Боря»: сьогодні: 15" in bot["text"]


async def test_change_that_wont_happen_today_is_asked_with_the_days(client, fake_llm, leadgen):
    block = "Аня · LinkedIn: запрошення: сьогодні вийде 10, а не 30 — на тиждень лишається 10."
    leadgen.checks[("runner.day_limit", 1)] = {
        "blocks": [block],
        "plan_text": "сьогодні: 10; вт 08.12–пт 11.12: 0",
    }
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    ask = await say(client, fake_llm, "Ані 30", said)

    assert ask["text"] == (
        f"{block} Все одно змінити?\nПо днях: сьогодні: 10; вт 08.12–пт 11.12: 0\nТак чи ні?"
    )
    assert actions(ask) == ["yes", "no"]
    assert leadgen.values[("runner.day_limit", 1)] == 5

    done = await press(client, ask, "yes")
    assert done["text"].startswith(
        "Змінено:\n• Ліміт на день · виконавець «Аня»: 5 → 30\nЗверніть увагу:\n"
    )
    assert block in done["text"]
    assert leadgen.values[("runner.day_limit", 1)] == 30


async def test_undo_shows_what_the_limits_will_be(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    leadgen.checks[("runner.day_limit", 1)] = {"plan_text": "сьогодні: 5 (видано 12)"}

    undone = await press(client, bot, "undo")
    assert undone["text"].endswith("\nПо днях: сьогодні: 5 (видано 12)")


# --- a critical setting ---------------------------------------------------------------------


async def test_critical_change_waits_for_yes(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.enabled"})
    said = command("change", {"setting": "runner.enabled", "who": "Аня", "value": "false"})
    ask = await say(client, fake_llm, "вимкни Аню", said)

    assert "Точно змінити «Увімкнено» для Аня?" in ask["text"]
    assert actions(ask) == ["yes", "no"]
    assert leadgen.values[("runner.enabled", 1)] is True

    done = await say(client, fake_llm, "так")  # no model call for a plain «так»
    assert "Увімкнено · виконавець «Аня»: так → ні" in done["text"]
    assert leadgen.values[("runner.enabled", 1)] is False
    assert leadgen.body("apply")["confirmed"] is True
    asked = next(m for m in await history(client) if m["id"] == ask["id"])
    assert asked["buttons"] == []

    nothing = await press(client, ask, "yes")
    assert nothing["text"].startswith("Немає питання")


async def test_critical_change_no_button_cancels(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.enabled"})
    said = command("change", {"setting": "runner.enabled", "who": "Боря", "value": "false"})
    ask = await say(client, fake_llm, "вимкни Борю", said)

    bot = await press(client, ask, "no")
    assert bot["text"] == "Скасовано, нічого не змінено."
    assert leadgen.paths().count("apply") == 1
    assert leadgen.values[("runner.enabled", 2)] is True


async def test_another_message_drops_the_question(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:0": lambda q, s: "runner.enabled" if "вимкни" in s else "runner.day_limit"}
    )
    said = command("change", {"setting": "runner.enabled", "who": "Аня", "value": "false"})
    ask = await say(client, fake_llm, "вимкни Аню", said)
    read = command("read", {"setting": "runner.day_limit", "who": "Аня"})
    await say(client, fake_llm, "а який ліміт в Ані?", read)

    bot = await press(client, ask, "yes")
    assert bot["text"].startswith("Немає питання")
    assert leadgen.values[("runner.enabled", 1)] is True


# --- questions back -------------------------------------------------------------------------


async def test_change_without_a_record_asks_for_whom(client, fake_llm, leadgen):
    bot = await say(
        client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"})
    )
    assert bot["text"].startswith("Для кого змінити «Ліміт на день»?")
    assert "«Аня», «Боря»" in bot["text"]
    assert "apply" not in leadgen.paths()


async def test_change_without_a_value_asks_for_it(client, fake_llm, leadgen):
    bot = await say(client, fake_llm, "зміни ліміт Ані", command("change", {"who": "Аня"}))
    assert bot["text"] == "Зараз «Ліміт на день» · виконавець «Аня»: 5\n\nЯке нове значення?"


async def test_value_question_names_the_record_and_part_it_reads(
    client, fake_llm, leadgen, monkeypatch
):
    sessions = {
        **_describe("runner.day_limit"),
        "label": "вікно роботи",
        "parts": [{"code": "send", "label": "Відправка"}, {"code": "collect", "label": "Збір"}],
        "part_label": "сесія",
    }
    catalog = leadgen.catalog
    monkeypatch.setattr(leadgen, "catalog", lambda body: {**catalog(body), "fields": [sessions]})
    value = {"object": {"id": 1, "name": "Аня", "kind": KIND}, "part": "collect"}
    value |= {"part_label": "Збір", "value": None, "shown": "Пн–Пт 09:00–18:00", "url": ""}
    monkeypatch.setattr(
        leadgen, "read", lambda body: {"label": "вікно роботи", "values": [value], "url": ""}
    )
    item = {"setting": "runner.day_limit", "who": "Аня", "part": "collect"}
    bot = await say(client, fake_llm, "зміни збір Ані", command("change", item))
    assert bot["text"] == (
        "Зараз «вікно роботи» · виконавець «Аня» · Збір: Пн–Пт 09:00–18:00\n\nЯке нове значення?"
    )
    assert leadgen.body("read")["part"] == "collect"


def _sessions(leadgen: Leadgen, monkeypatch) -> None:
    """The setting has parts: «вікно роботи» by session."""
    sessions = {
        **_describe("runner.day_limit"),
        "label": "вікно роботи",
        "parts": [{"code": "send", "label": "Відправка"}, {"code": "collect", "label": "Збір"}],
        "part_label": "сесія",
    }
    catalog = leadgen.catalog
    monkeypatch.setattr(leadgen, "catalog", lambda body: {**catalog(body), "fields": [sessions]})


async def test_a_part_the_message_does_not_say_is_asked(
    client, fake_llm, leadgen, services, monkeypatch
):
    _sessions(leadgen, monkeypatch)
    decider = FakeDecider({"leadgen:field:*": "runner.day_limit", "leadgen:part:*": "none"})
    services.extra["decider"] = decider
    item = {"setting": "вікно роботи", "who": "Аня", "part": "Збір", "value": "40"}  # dialog's
    asked = await say(client, fake_llm, "постав вікно роботи Ані 40", command("change", item))
    assert asked["text"] == "Сесія для «вікно роботи»: «Відправка», «Збір»? Або «усі»."
    assert "leadgen:part:0" in decider.asked()
    assert "apply" not in leadgen.paths()
    await press(client, asked, "say:1")
    assert leadgen.body("apply")["changes"][0]["part"] == "send"


async def test_a_part_said_in_other_words_comes_from_the_decision(
    client, fake_llm, leadgen, services, monkeypatch
):
    _sessions(leadgen, monkeypatch)
    decider = FakeDecider({"leadgen:field:*": "runner.day_limit", "leadgen:part:*": "send"})
    services.extra["decider"] = decider
    item = {"setting": "вікно роботи", "who": "Аня", "part": "Збір", "value": "40"}
    await say(client, fake_llm, "розсилку Ані постав 40", command("change", item))
    assert leadgen.body("apply")["changes"][0]["part"] == "send"


async def test_a_part_said_in_another_case_needs_no_decision(
    client, fake_llm, leadgen, services, monkeypatch
):
    _sessions(leadgen, monkeypatch)
    decider = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    services.extra["decider"] = decider
    item = {"setting": "вікно роботи", "who": "Аня", "part": "Збір", "value": "40"}
    await say(client, fake_llm, "для збору Ані постав 40", command("change", item))
    assert leadgen.body("apply")["changes"][0]["part"] == "collect"
    assert "leadgen:part:0" not in decider.asked()


async def test_value_question_without_a_read_names_the_record(
    client, fake_llm, leadgen, monkeypatch
):
    refused = httpx.Response(422, json={"error": "Не прочитати"})
    monkeypatch.setattr(leadgen, "read", lambda body: refused)
    bot = await say(client, fake_llm, "зміни ліміт Ані", command("change", {"who": "Аня"}))
    assert bot["text"] == "Яке нове значення для «Ліміт на день» (виконавець «Аня»)?"


async def test_unknown_record_is_named_back(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:object:*": "none"}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Віра", "value": "3"})
    bot = await say(client, fake_llm, "Вірі 3", said)
    assert bot["text"] == "Не знайшов «Віра». Виконавець для «Ліміт на день»: «Аня», «Боря»."


async def test_record_by_other_words_goes_through_the_decision(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:object:*": "2"}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Борис", "value": "9"})
    await say(client, fake_llm, "Борису 9", said)
    assert leadgen.values[("runner.day_limit", 2)] == 9


class TornDecider(FakeDecider):
    """Unsure about the record, the way the model was about «Ані»: Аня or nobody."""

    async def decide(self, state, questions, ctx):
        result = await super().decide(state, questions, ctx)
        for answer in result.answers.values():
            if answer.key.startswith("leadgen:object"):
                answer.probabilities = {"1": 0.67, "2": 0.0, "none": 0.33}
        return result


async def test_unsure_record_names_only_those_the_model_kept(client, fake_llm, leadgen, services):
    services.extra["decider"] = TornDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:object:*": "1"},
        unsure={"leadgen:object:*": BelowAction.ASK_CLIENT},
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Ані", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    assert bot["text"] == "Не знайшов «Ані». Виконавець для «Ліміт на день»: «Аня»?"
    assert [b["label"] for b in bot["buttons"]] == ["виконавець «Аня»"]
    assert "apply" not in leadgen.paths()


async def test_unknown_part_is_named_back(client, fake_llm, leadgen, services, monkeypatch):
    sessions = {
        **_describe("runner.day_limit"),
        "label": "Обсяг дня за сесіями",
        "parts": [{"code": "send", "label": "Відправка"}, {"code": "collect", "label": "Збір"}],
        "part_label": "сесія",
    }
    catalog = leadgen.catalog
    monkeypatch.setattr(leadgen, "catalog", lambda body: {**catalog(body), "fields": [sessions]})
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:part:*": "none"}
    )
    item = {"setting": "runner.day_limit", "who": "Аня", "part": "запрошення", "value": "30"}
    bot = await say(client, fake_llm, "запрошення", command("change", item))
    assert bot["text"] == (
        "Не знайшов «запрошення». Сесія для «Обсяг дня за сесіями»: «Відправка», «Збір»? Або «усі»."
    )
    assert "apply" not in leadgen.paths()


async def test_unsure_setting_is_asked_about(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit"}, unsure={"leadgen:*": BelowAction.ASK_CLIENT}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    assert bot["text"].startswith("Ви про «Ліміт на день»?")
    assert bot["buttons"] == [{"action": "say:1", "label": "Ліміт на день"}]
    assert "apply" not in leadgen.paths()


class TornFieldDecider(FakeDecider):
    """Unsure which setting: the day limit or «Увімкнено», not «none»."""

    async def decide(self, state, questions, ctx):
        result = await super().decide(state, questions, ctx)
        for answer in result.answers.values():
            if answer.key.startswith("leadgen:field"):
                answer.probabilities = {"runner.day_limit": 0.5, "runner.enabled": 0.4, "none": 0.1}
        return result


async def test_read_of_an_unsure_setting_shows_the_likely_ones(client, fake_llm, leadgen, services):
    services.extra["decider"] = TornFieldDecider(
        {"leadgen:field:*": "runner.day_limit"}, unsure={"leadgen:field:*": BelowAction.ASK_CLIENT}
    )
    said = command("read", {"setting": "runner.day_limit"})
    bot = await say(client, fake_llm, "що там з лімітами?", said)
    assert bot["text"].startswith("«Ліміт на день» у всіх: 5\n\n«Увімкнено»")
    read = [b["field"] for path, b in leadgen.calls if path == "read"]
    assert read == ["runner.day_limit", "runner.enabled"]
    assert bot["buttons"] == []


async def test_change_of_an_unsure_setting_offers_the_likely_ones(
    client, fake_llm, leadgen, services
):
    services.extra["decider"] = TornFieldDecider(
        {"leadgen:field:*": "runner.day_limit"}, unsure={"leadgen:field:*": BelowAction.ASK_CLIENT}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    assert bot["text"] == "Яке саме налаштування: «Ліміт на день», «Увімкнено»?"
    assert bot["buttons"] == [
        {"action": "say:1", "label": "Ліміт на день"},
        {"action": "say:2", "label": "Увімкнено"},
    ]


class TornWindowDecider(FakeDecider):
    """Unsure which setting: the work window or «Увімкнено» (gpt-6-luna on «на вихідних теж»)."""

    async def decide(self, state, questions, ctx):
        result = await super().decide(state, questions, ctx)
        for answer in result.answers.values():
            if answer.key.startswith("leadgen:field"):
                answer.probabilities = {"runner.window": 0.5, "runner.enabled": 0.4, "none": 0.1}
        return result


async def test_unsure_setting_the_value_fits_one_of_is_not_asked_about(
    client, fake_llm, leadgen, services, monkeypatch
):
    window = {**_describe("runner.day_limit"), "key": "runner.window", "label": "Вікно роботи"}
    window["kind"] = "window"
    catalog = leadgen.catalog
    monkeypatch.setattr(
        leadgen,
        "catalog",
        lambda body: {**catalog(body), "fields": [*catalog(body)["fields"], window]},
    )
    services.extra["decider"] = TornWindowDecider(
        {"leadgen:field:*": "runner.window"}, unsure={"leadgen:field:*": BelowAction.ASK_CLIENT}
    )
    said = command(
        "change", {"setting": "runner.window", "value": '{"days": [0, 1, 2, 3, 4, 5, 6]}'}
    )
    bot = await say(client, fake_llm, "на вихідних теж як у будні", said)
    assert bot["text"] == "Для кого змінити «Вікно роботи»? Виконавець: «Аня», «Боря». Або «всім»."


async def test_a_settings_name_with_a_slip_is_that_setting(client, fake_llm, leadgen, services):
    decider = FakeDecider(
        {"leadgen:field:*": "runner.enabled"}, unsure={"leadgen:*": BelowAction.ASK_CLIENT}
    )
    services.extra["decider"] = decider
    bot = await say(client, fake_llm, "Ліміт на ден", command("read", {"setting": "ліміт"}))
    assert bot["text"] == "«Ліміт на день» у всіх: 5"
    assert decider.asked() == []


async def test_a_settings_name_the_model_did_not_take_is_shown(client, fake_llm, leadgen):
    unsure = command("other", reply="Що саме хочете — подивитися чи змінити?")
    bot = await say(client, fake_llm, "Ліміт на ден", unsure)
    assert bot["text"] == "«Ліміт на день» у всіх: 5"
    assert "apply" not in leadgen.paths()


async def test_a_question_that_is_not_a_name_stays_the_models(client, fake_llm, leadgen):
    unsure = command("other", reply="Що саме хочете — подивитися чи змінити?")
    bot = await say(client, fake_llm, "ліміт", unsure)
    assert bot["text"] == "Що саме хочете — подивитися чи змінити?"
    assert "read" not in leadgen.paths()


@pytest.mark.parametrize("text", ["Ліміт на день", "Ліміт день", "Ліміт на день Ані"])
async def test_a_name_of_two_settings_or_not_a_name_goes_through_the_decision(
    client, fake_llm, leadgen, services, monkeypatch, text
):
    twin = {**_describe("runner.day_limit"), "key": "runner.day_cap", "label": "Ліміт на день"}
    catalog = leadgen.catalog
    fields = lambda body: [*catalog(body)["fields"], twin]  # noqa: E731
    monkeypatch.setattr(leadgen, "catalog", lambda body: {**catalog(body), "fields": fields(body)})
    decider = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    services.extra["decider"] = decider
    await say(client, fake_llm, text, command("read", {"setting": "ліміт"}))
    assert decider.asked()[:1] == ["leadgen:field:0"]


async def test_options_of_a_question_are_buttons_that_say_them(client, fake_llm, leadgen):
    asked = await say(
        client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"})
    )
    assert asked["buttons"] == [
        {"action": "say:1", "label": "Аня"},
        {"action": "say:2", "label": "Боря"},
        {"action": "say:3", "label": "всім"},
    ]
    done = await press(client, asked, "say:1")  # into the command asked about: no LLM call
    assert leadgen.values[("runner.day_limit", 1)] == 30
    assert "Аня" in done["text"]
    said = [m for m in await history(client) if m["role"] == "user"][-1]
    assert said["text"] == "Аня"
    question = next(m for m in await history(client) if m["id"] == asked["id"])
    assert question["buttons"] == []  # answered: the options go


async def test_a_typed_answer_drops_the_options(client, fake_llm, leadgen):
    asked = await say(
        client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"})
    )
    item = {"setting": "runner.day_limit", "who": "Боря", "value": "30"}
    await say(client, fake_llm, "Борі", command("change", item))
    question = next(m for m in await history(client) if m["id"] == asked["id"])
    assert question["buttons"] == []
    r = await client.post(
        "/v1/leadgen/button",
        json={"actor": ANNA, "message_id": asked["id"], "action": "say:1"},
        headers=HEADERS,
    )
    assert r.status_code == 404


async def test_the_answer_goes_into_the_command_not_an_earlier_request(client, fake_llm, leadgen):
    earlier = command("change", {"who": "Боря", "value": "50"})
    await say(client, fake_llm, "ліміт Борі 50", earlier)
    asked = await say(
        client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"})
    )
    await press(client, asked, "say:1")  # the dialog has «Боря» and «50»: not read again
    assert leadgen.values[("runner.day_limit", 1)] == 30
    assert leadgen.values[("runner.day_limit", 2)] == 50


async def test_yes_to_a_question_with_options_asks_it_again(client, fake_llm, leadgen):
    asked = await say(
        client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"})
    )
    again = await say(client, fake_llm, "так")  # no LLM call
    assert again["text"] == asked["text"] and again["buttons"] == asked["buttons"]
    assert "apply" not in leadgen.paths()
    await press(client, again, "say:2")
    assert leadgen.values[("runner.day_limit", 2)] == 30


async def test_no_to_a_question_cancels(client, fake_llm, leadgen):
    await say(client, fake_llm, "ліміт 30", command("change", {"setting": "x", "value": "30"}))
    bot = await say(client, fake_llm, "ні")
    assert bot["text"] == "Скасовано, нічого не змінено."
    assert "apply" not in leadgen.paths()


async def test_a_typed_value_goes_into_the_command_asked_about(client, fake_llm, leadgen):
    await say(client, fake_llm, "зміни ліміт Ані", command("change", {"who": "Аня"}))
    other = {"setting": "ліміт", "who": "Боря", "value": "30"}  # the LLM mixed in the dialog
    done = await say(client, fake_llm, "30", command("change", other))
    assert leadgen.values[("runner.day_limit", 1)] == 30
    assert leadgen.values[("runner.day_limit", 2)] == 5
    assert "Аня" in done["text"]


async def test_another_setting_typed_to_the_value_question_is_a_new_command(
    client, fake_llm, leadgen, services
):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:0": lambda q, s: "runner.enabled" if "вимкни" in s else "runner.day_limit"}
    )
    await say(client, fake_llm, "зміни ліміт Ані", command("change", {"who": "Аня"}))
    said = command("change", {"setting": "Увімкнено", "who": "Боря", "value": "false"})
    bot = await say(client, fake_llm, "вимкни Борю", said)
    assert "Точно змінити «Увімкнено» для Боря?" in bot["text"]
    assert leadgen.values[("runner.day_limit", 1)] == 5


async def test_another_part_typed_to_the_value_question_is_a_new_command(
    client, fake_llm, leadgen, services, monkeypatch
):
    _sessions(leadgen, monkeypatch)
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    item = {"setting": "вікно роботи", "who": "Аня", "part": "Відправка"}
    await say(client, fake_llm, "зміни відправку Ані", command("change", item))
    assert "apply" not in leadgen.paths()
    said = command("change", {**item, "part": "Збір", "value": "40"})
    await say(client, fake_llm, "для збору Ані постав 40", said)
    assert leadgen.body("apply")["changes"] == [
        {"field": "runner.day_limit", "object": 1, "part": "collect", "value": "40"}
    ]


async def test_another_record_typed_to_the_value_question_is_a_new_command(
    client, fake_llm, leadgen
):
    await say(client, fake_llm, "зміни ліміт Ані", command("change", {"who": "Аня"}))
    said = command("change", {"setting": "ліміт", "who": "Боря", "value": "30"})
    await say(client, fake_llm, "Борі 30", said)
    assert leadgen.values[("runner.day_limit", 2)] == 30
    assert leadgen.values[("runner.day_limit", 1)] == 5


async def test_a_long_list_of_options_is_still_buttons(
    client, fake_llm, leadgen, services, monkeypatch
):
    channels = {
        **_describe("runner.day_limit"),
        "parts": [{"code": f"c{n}", "label": f"Канал {n}"} for n in range(1, 11)],
        "part_label": "канал",
    }
    catalog = leadgen.catalog
    monkeypatch.setattr(leadgen, "catalog", lambda body: {**catalog(body), "fields": [channels]})
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    item = {"setting": "runner.day_limit", "who": "Аня", "value": "30"}
    asked = await say(client, fake_llm, "Ані 30", command("change", item))
    labels = [f"Канал {n}" for n in range(1, 11)]
    assert [b["label"] for b in asked["buttons"]] == [*labels, "усі"]
    said = command("change", {**item, "part": "Канал 10"})
    fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))
    await press(client, asked, "say:10")
    assert [m for m in await history(client) if m["role"] == "user"][-1]["text"] == "Канал 10"


async def test_setting_outside_the_list_is_unavailable(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "none"})
    bot = await say(client, fake_llm, "зміни пароль", command("change", {"setting": "пароль"}))
    assert "через чат змінити чи показати не можна" in bot["text"]
    assert bot["links"] == [{"label": "Відкрити в адмінці", "url": "https://lg.test/admin/"}]


async def test_setting_outside_the_list_links_its_page(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "none"})
    said = command("change", {"setting": "пароль"}, pages=(3,))
    bot = await say(client, fake_llm, "зміни пароль Ані", said)
    assert "через чат змінити чи показати не можна" in bot["text"]
    assert bot["links"] == [{"label": "Система · Користувачі", "url": PAGES[2]["url"]}]


# --- where to look and the numbers of the work -------------------------------------------------


async def test_where_links_the_pages_picked(client, fake_llm, leadgen):
    said = command("where", reply="Відправлене — тут:", pages=(1, 2, 1, 9, 0))
    bot = await say(client, fake_llm, "де подивитись відправлене?", said)
    assert bot["text"] == "Відправлене — тут:"
    # unknown numbers and repeats are skipped
    assert bot["links"] == [
        {"label": "Розсилка · Повідомлення", "url": PAGES[0]["url"]},
        {"label": "Система · Статистика по днях", "url": PAGES[1]["url"]},
    ]
    assert "report" not in leadgen.paths()


async def test_where_without_a_page_gives_the_admin(client, fake_llm, leadgen):
    bot = await say(client, fake_llm, "де подивитись погоду?", command("where", pages=(7,)))
    assert bot["text"] == "Окремої сторінки для цього не знайшов — подивіться в меню адмінки."
    assert bot["links"] == [{"label": "Відкрити в адмінці", "url": "https://lg.test/admin/"}]


async def test_report_shows_the_numbers_of_the_period(client, fake_llm, leadgen):
    said = command("report", report={"from": "2026-12-01", "until": TODAY})
    bot = await say(client, fake_llm, "скільки відправили за тиждень?", said)
    assert leadgen.body("report") == {
        "actor": ANNA,
        "start": "2026-12-01",
        "until": TODAY,
        "runner": None,
    }
    assert bot["text"] == (
        "Робота за 01.12–07.12\n• Запрошень відправлено: 70\n• Відповіли: 3\n\n"
        "Цифри за сьогодні оновлюються раз на 10 хвилин."
    )
    assert bot["links"] == [
        {
            "label": "Статистика по днях",
            "url": "https://lg.test/admin/core/statdaily/?day__gte=2026-12-01",
        }
    ]
    assert bot["buttons"] == []


async def test_report_of_one_runner(client, fake_llm, leadgen):
    said = command("report", report={"who": "Аня"})
    bot = await say(client, fake_llm, "скільки відправила Аня?", said)
    assert leadgen.body("report")["runner"] == "Аня"
    assert leadgen.body("report")["start"] == ""
    assert bot["text"].startswith("Робота за 01.12–07.12 · Аня\n• Запрошень відправлено: 12")


async def test_report_refusal_is_said(client, fake_llm, leadgen):
    said = command("report", report={"who": "Нема"})
    bot = await say(client, fake_llm, "скільки відправив Нема?", said)
    assert bot["text"] == "Не знайдено виконавця «Нема»"


async def test_change_shows_no_report(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    await say(client, fake_llm, "Ані 30", said)
    assert "report" not in leadgen.paths()


# --- read --------------------------------------------------------------------------------------


async def test_read_shows_one_value_when_everyone_has_it(client, fake_llm, leadgen):
    bot = await say(
        client, fake_llm, "який ліміт?", command("read", {"setting": "runner.day_limit"})
    )
    assert bot["text"] == "«Ліміт на день» у всіх: 5"
    assert leadgen.body("read")["object"] is None


async def test_read_of_one_record_with_equal_parts_names_the_record(
    client, fake_llm, leadgen, monkeypatch
):
    values = [
        {"object": {"id": 1, "name": "Аня", "kind": KIND}, "part": code, "part_label": label}
        | {"value": None, "shown": "без обмеження", "effective": "без обмеження", "url": ""}
        for code, label in (("send", "Відправка"), ("collect", "Збір"))
    ]
    monkeypatch.setattr(
        leadgen, "read", lambda body: {"label": "Обсяг дня", "values": values, "url": ""}
    )
    said = command("read", {"setting": "runner.day_limit", "who": "Аня"})
    bot = await say(client, fake_llm, "Який ліміт у Ані?", said)
    assert bot["text"] == "«Обсяг дня» · виконавець «Аня»: без обмеження"


async def test_read_of_one_record_names_it_once_and_lists_its_parts(
    client, fake_llm, leadgen, monkeypatch
):
    values = [
        {"object": {"id": 1, "name": "Стандартний", "kind": "розклад"}, "part": code}
        | {"part_label": label, "value": None, "shown": shown, "effective": shown, "url": ""}
        for code, label, shown in (
            ("send", "Відправка", "Пн–Пт 10:00–16:30"),
            ("collect", "Збір", "Пн–Пт 09:00–18:00"),
        )
    ]
    monkeypatch.setattr(
        leadgen, "read", lambda body: {"label": "вікно роботи", "values": values, "url": ""}
    )
    said = command("read", {"setting": "runner.day_limit", "who": "Аня"})
    bot = await say(client, fake_llm, "покажи вікно роботи", said)
    assert bot["text"] == (
        "«вікно роботи» · розклад «Стандартний»:\n"
        "• Відправка: Пн–Пт 10:00–16:30\n"
        "• Збір: Пн–Пт 09:00–18:00"
    )


async def test_read_adds_what_acts_in_lead_gens_words(client, fake_llm, leadgen, monkeypatch):
    value = {"object": None, "part": None, "part_label": "", "value": None, "url": ""}
    value |= {"shown": "без ліміту", "effective": "інакше: Аня — 5, прогрів"}
    monkeypatch.setattr(
        leadgen, "read", lambda body: {"label": "Ліміт на день", "values": [value], "url": ""}
    )
    said = command("read", {"setting": "runner.day_limit"})
    bot = await say(client, fake_llm, "який ліміт?", said)
    assert bot["text"] == "«Ліміт на день»: без ліміту (інакше: Аня — 5, прогрів)"


async def test_read_lists_records_when_they_differ(client, fake_llm, leadgen):
    leadgen.values[("runner.day_limit", 2)] = 12
    bot = await say(client, fake_llm, "ліміти?", command("read", {"setting": "runner.day_limit"}))
    assert bot["text"] == "«Ліміт на день» (виконавець):\n• Аня: 5\n• Боря: 12"


async def test_read_of_one_record_links_to_it(client, fake_llm, leadgen):
    said = command("read", {"setting": "runner.day_limit", "who": "Боря"})
    bot = await say(client, fake_llm, "ліміт Борі?", said)
    assert bot["links"] == [
        {"label": "Відкрити в адмінці", "url": "https://lg.test/admin/runner/2/"}
    ]
    assert leadgen.body("read")["object"] == 2


# --- lead_gen or the model down, access ---------------------------------------------------------


async def test_lead_gen_refusal_is_said_to_the_person(client, fake_llm, leadgen):
    leadgen.fail = httpx.Response(403, json={"error": "Немає доступу до керування з чату"})
    bot = await say(client, fake_llm, "ліміт 30")
    assert bot["text"] == "Немає доступу до керування з чату"


async def test_lead_gen_down_is_said(client, fake_llm, leadgen):
    leadgen.fail = httpx.ConnectError("refused")
    bot = await say(client, fake_llm, "ліміт 30")
    assert bot["text"] == "Лідген зараз недоступний, спробуйте за хвилину."


async def test_model_down_is_said(client, fake_llm, leadgen):
    fake_llm.default = LLMTransportError("timeout")
    bot = await say(client, fake_llm, "ліміт 30")
    assert bot["text"] == "Модель зараз недоступна, спробуйте за хвилину."


async def test_wrong_token_is_refused(client, leadgen):
    body = {"actor": ANNA, "text": "привіт"}
    r = await client.post("/v1/leadgen/message", json=body, headers={"Authorization": "Bearer x"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "leadgen.bad_token"
    r = await client.post("/v1/leadgen/message", json=body)
    assert r.status_code == 401


async def test_without_lead_gen_url_the_chat_is_off(client, services):
    services.settings = services.settings.model_copy(
        update={"leadgen_url": "", "leadgen_control_token": SecretStr(TOKEN)}
    )
    r = await client.post(
        "/v1/leadgen/message", json={"actor": ANNA, "text": "привіт"}, headers=HEADERS
    )
    assert r.status_code == 503 and r.json()["error"]["code"] == "leadgen.off"


async def test_a_button_of_another_person_is_not_found(client, fake_llm, leadgen):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    other = {"via": "telegram", "telegram_id": 42}
    body = {"actor": other, "message_id": bot["id"], "action": "undo"}
    r = await client.post("/v1/leadgen/button", json=body, headers=HEADERS)
    assert r.status_code == 404 and r.json()["error"]["code"] == "leadgen.message_not_found"
    assert leadgen.values[("runner.day_limit", 1)] == 30


async def test_dialogs_are_per_person(client, fake_llm, leadgen):
    said = command("read", {"setting": "runner.day_limit"})
    await say(client, fake_llm, "ліміт?", said)
    tg = {"via": "telegram", "telegram_id": 42}
    await say(client, fake_llm, "ліміт?", said, actor=tg)
    assert len(await history(client)) == 2
    assert len(await history(client, tg)) == 2
    assert leadgen.paths().count("catalog") == 2  # cached per person


# --- changes by day ----------------------------------------------------------------------

TOMORROW = "2026-12-08"


def day_limit(who: str, value: str, **days: str) -> dict[str, str]:
    item = {"setting": "runner.day_limit", "who": who, "value": value}
    return {**item, **{k.removesuffix("_"): v for k, v in days.items()}}


async def test_today_and_tomorrow_asks_what_after_the_last_day(client, fake_llm, leadgen):
    said = command(
        "change",
        day_limit("Аня", "30", until=TODAY),
        day_limit("Аня", "20", from_=TOMORROW, until=TOMORROW),
    )
    bot = await say(client, fake_llm, "Ані сьогодні 30, завтра 20", said)

    assert bot["text"] == (
        "А з ср 09.12 «Ліміт на день · виконавець «Аня»»: "
        "повернути як було до команди чи залишити 20?"
    )
    assert actions(bot) == ["back", "keep"]
    assert "plan" not in leadgen.paths()  # nothing changed before the answer

    done = await press(client, bot, "back")
    steps = leadgen.body("plan")["steps"]
    assert [s["day"] for s in steps] == [TODAY, TOMORROW, "2026-12-09"]
    assert steps[2]["changes"] == [
        {"field": "runner.day_limit", "object": 1, "part": None, "back": True}
    ]
    assert leadgen.body("plan")["change_id"] == done["id"]
    assert leadgen.values[("runner.day_limit", 1)] == 30
    assert "Ліміт на день · виконавець «Аня»: 5 → 30" in done["text"]
    assert "• завтра: Ліміт на день · виконавець «Аня»: 30 → 20" in done["text"]
    assert (
        "• ср 09.12: Ліміт на день · виконавець «Аня»: 20 → 5 (як було до команди)" in done["text"]
    )
    assert actions(done) == ["undo"]
    # the question's buttons are gone once it is answered
    asked = next(m for m in await history(client) if m["id"] == bot["id"])
    assert asked["buttons"] == []


async def test_keep_leaves_the_last_value(client, fake_llm, leadgen):
    said = command(
        "change",
        day_limit("Аня", "30", until=TODAY),
        day_limit("Аня", "20", from_=TOMORROW, until=TOMORROW),
    )
    bot = await say(client, fake_llm, "Ані сьогодні 30, завтра 20", said)
    done = await press(client, bot, "keep")

    assert [s["day"] for s in leadgen.body("plan")["steps"]] == [TODAY, TOMORROW]
    assert "як було до команди" not in done["text"]
    assert "• завтра: Ліміт на день · виконавець «Аня»: 30 → 20" in done["text"]


async def test_typed_answer_to_the_after_question(client, fake_llm, leadgen):
    said = command("change", day_limit("Боря", "9", from_=TOMORROW, until=TOMORROW))
    await say(client, fake_llm, "Борі завтра 9", said)
    done = await say(client, fake_llm, "верни как было")  # no model call: a known answer

    steps = leadgen.body("plan")["steps"]
    assert [s["day"] for s in steps] == [TOMORROW, "2026-12-09"]
    assert (
        "• ср 09.12: Ліміт на день · виконавець «Боря»: 9 → 5 (як було до команди)" in done["text"]
    )
    assert leadgen.values[("runner.day_limit", 2)] == 5  # nothing for today


async def test_yes_is_no_answer_to_the_after_question(client, fake_llm, leadgen):
    said = command("change", day_limit("Боря", "9", from_=TOMORROW, until=TOMORROW))
    await say(client, fake_llm, "Борі завтра 9", said)
    bot = await say(client, fake_llm, "так")

    assert bot["text"] == "Оберіть: повернути як було до команди чи залишити останнє значення."
    assert actions(bot) == ["back", "keep"]
    await press(client, bot, "keep")
    assert [s["day"] for s in leadgen.body("plan")["steps"]] == [TOMORROW]


async def test_said_after_is_not_asked(client, fake_llm, leadgen):
    said = command("change", day_limit("Аня", "40", from_=TOMORROW, until=TOMORROW, after="back"))
    bot = await say(client, fake_llm, "Ані тільки на завтра 40", said)

    assert [s["day"] for s in leadgen.body("plan")["steps"]] == [TOMORROW, "2026-12-09"]
    assert "• завтра: Ліміт на день · виконавець «Аня»: 5 → 40" in bot["text"]
    assert "Змінено" not in bot["text"]  # nothing for today


async def test_from_a_day_on_is_not_asked(client, fake_llm, leadgen):
    said = command("change", day_limit("Аня", "40", from_="2026-12-10"))
    bot = await say(client, fake_llm, "Ані з четверга 40", said)

    assert leadgen.body("plan")["steps"] == [
        {
            "day": "2026-12-10",
            "changes": [{"field": "runner.day_limit", "object": 1, "part": None, "value": "40"}],
        }
    ]
    assert bot["text"] == "Заплановано:\n• чт 10.12: Ліміт на день · виконавець «Аня»: 5 → 40"


async def test_undo_drops_the_later_days(client, fake_llm, leadgen):
    said = command(
        "change",
        day_limit("Аня", "30", until=TODAY, after="keep"),
        day_limit("Аня", "20", from_=TOMORROW, until=TOMORROW, after="keep"),
    )
    bot = await say(client, fake_llm, "Ані сьогодні 30, завтра 20, і далі так", said)
    undone = await press(client, bot, "undo")

    assert leadgen.body("undo")["cancel"] == bot["id"]
    assert leadgen.values[("runner.day_limit", 1)] == 5
    assert leadgen.scheduled == {}
    assert "Повернуто як було" in undone["text"]
    assert (
        "Скасовано заплановане:\n• завтра: Ліміт на день · виконавець «Аня»: 20" in undone["text"]
    )
    assert undone["buttons"] == []  # the later days can't come back by a button


async def test_undo_of_later_days_only(client, fake_llm, leadgen):
    said = command("change", day_limit("Аня", "40", from_="2026-12-10"))
    await say(client, fake_llm, "Ані з четверга 40", said)
    undone = await say(client, fake_llm, "верни як було", command("undo"))

    assert leadgen.scheduled == {}
    assert undone["text"] == (
        "Скасовано заплановане:\n• чт 10.12: Ліміт на день · виконавець «Аня»: 40"
    )


async def test_critical_change_for_a_later_day_waits_for_yes(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.enabled"})
    said = command(
        "change",
        {"setting": "runner.enabled", "who": "Боря", "value": "ні", "from": TOMORROW},
    )
    bot = await say(client, fake_llm, "Борю з завтра вимкнути", said)

    assert "завтра: Точно змінити «Увімкнено»?" in bot["text"]
    assert "• завтра: Увімкнено · виконавець «Боря»: так → ні" in bot["text"]
    assert actions(bot) == ["yes", "no"]
    assert leadgen.scheduled == {}

    done = await press(client, bot, "yes")
    assert leadgen.body("plan")["confirmed"] is True
    assert leadgen.scheduled[done["id"]][0]["value"] is False


async def test_bad_days_are_asked_again(client, fake_llm, leadgen):
    said = command("change", day_limit("Аня", "40", from_=TOMORROW, until=TODAY))
    bot = await say(client, fake_llm, "Ані 40 з завтра до сьогодні", said)

    assert bot["text"].startswith("Не зрозумів дні")
    assert "plan" not in leadgen.paths()


# --- «верни як було» over lead_gen's journal -----------------------------------------------

YESTERDAY = "2026-12-06"
LIMIT_1 = ("runner.day_limit", 1)
LIMIT_2 = ("runner.day_limit", 2)


def back_item(who: str = "Аня", **days: str) -> dict[str, str]:
    item = {"setting": "runner.day_limit", "who": who}
    return {**item, **{k.removesuffix("_"): v for k, v in days.items()}}


def waiting(day: str, obj: int, value: int, before: int) -> dict[str, Any]:
    """A change lead_gen keeps for a later day, as plan leaves it in the stub."""
    return {
        "day": day,
        "day_label": DAYS[day],
        "field": "runner.day_limit",
        "label": "Ліміт на день",
        "object": {"id": obj, "name": NAMES[obj], "kind": KIND},
        "part": None,
        "part_label": "",
        "value": value,
        "shown": str(value),
        "back": False,
        "url": f"https://lg.test/admin/runner/{obj}/",
        "shown_before": str(before),
        "critical": False,
    }


def three_changes(leadgen: Leadgen) -> None:
    leadgen.values[LIMIT_1] = 30
    leadgen.journal[LIMIT_1] = [
        journal(f"{TODAY}T10:00:00+02:00", 20, 30, "boris"),
        journal(f"{YESTERDAY}T15:30:00+02:00", 10, 20),
        journal("2026-11-20T08:00:00+02:00", 5, 10),
    ]


async def test_the_one_change_of_the_journal_comes_back_at_once(client, fake_llm, leadgen):
    leadgen.values[LIMIT_1] = 30
    leadgen.journal[LIMIT_1] = [journal(f"{YESTERDAY}T09:00:00+02:00", 5, 30)]
    bot = await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))

    assert bot["text"] == "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 5"
    assert actions(bot) == ["undo"]
    assert leadgen.values[LIMIT_1] == 5
    assert leadgen.body("history")["limit"] == 50
    apply = leadgen.body("apply")
    assert apply["changes"] == [
        {"field": "runner.day_limit", "object": 1, "part": None, "value": 5, "expect": 30}
    ]
    assert apply["change_id"] == bot["id"]

    undone = await press(client, bot, "undo")  # the return is undone like any change
    assert "Повернуто як було" in undone["text"]
    assert leadgen.values[LIMIT_1] == 30


async def test_many_changes_are_listed_to_pick(client, fake_llm, leadgen):
    three_changes(leadgen)
    bot = await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))

    assert bot["text"] == (
        "Яку зміну скасувати? Повернеться значення, що було до неї.\n"
        "1. сьогодні 10:00 · boris: Ліміт на день · виконавець «Аня»: 20 → 30\n"
        "2. вчора 15:30 · olena: Ліміт на день · виконавець «Аня»: 10 → 20\n"
        "3. 20.11 08:00 · olena: Ліміт на день · виконавець «Аня»: 5 → 10\n"
        "Натисніть номер або напишіть його."
    )
    assert actions(bot) == ["pick:1", "pick:2", "pick:3"]
    assert "apply" not in leadgen.paths()

    done = await press(client, bot, "pick:2")
    assert done["text"] == "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 10"
    assert leadgen.values[LIMIT_1] == 10
    listed = next(m for m in await history(client) if m["id"] == bot["id"])
    assert listed["buttons"] == []  # answered: the numbers are gone
    again = await press(client, bot, "pick:1")
    assert again["text"].startswith("Немає питання")


async def test_typed_number_picks_without_the_model(client, fake_llm, leadgen):
    three_changes(leadgen)
    await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))

    wrong = await say(client, fake_llm, "7")  # no model call for a number
    assert wrong["text"] == "Напишіть номер зміни зі списку або натисніть його."
    assert actions(wrong) == ["pick:1", "pick:2", "pick:3"]
    done = await say(client, fake_llm, "3")
    assert done["text"] == "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 5"
    assert leadgen.values[LIMIT_1] == 5


async def test_a_complaint_over_many_records_lists_their_changes(client, fake_llm, leadgen):
    leadgen.values[LIMIT_1], leadgen.values[LIMIT_2] = 30, 40
    leadgen.journal[LIMIT_1] = [journal(f"{TODAY}T09:00:00+02:00", 5, 30)]
    leadgen.journal[LIMIT_2] = [journal(f"{TODAY}T09:05:00+02:00", 5, 40)]
    said = command("undo", back_item("*"))
    bot = await say(client, fake_llm, "розсилка стала гірше, верни як було", said)

    assert "1. сьогодні 09:05 · olena: Ліміт на день · виконавець «Боря»: 5 → 40" in bot["text"]
    assert "2. сьогодні 09:00 · olena: Ліміт на день · виконавець «Аня»: 5 → 30" in bot["text"]
    done = await say(client, fake_llm, "1 і 2")
    assert "Ліміт на день · виконавець «Аня»: 30 → 5" in done["text"]
    assert "Ліміт на день · виконавець «Боря»: 40 → 5" in done["text"]
    assert leadgen.values[LIMIT_1] == leadgen.values[LIMIT_2] == 5


async def test_the_dialogs_own_last_change_comes_back(client, fake_llm, leadgen):
    leadgen.values[LIMIT_1] = 10
    leadgen.journal[LIMIT_1] = [journal(f"{YESTERDAY}T09:00:00+02:00", 5, 10)]
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    await say(client, fake_llm, "Ані 30", said)

    bot = await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))
    assert bot["text"] == "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 10"
    assert leadgen.values[LIMIT_1] == 10

    # once more: a return is no change to take back by itself, so the bot asks which
    again = await say(client, fake_llm, "поверни Ані як було", command("undo", back_item()))
    assert actions(again) == ["pick:1", "pick:2"]
    assert "1. сьогодні 12:02 · anna: Ліміт на день · виконавець «Аня»: 30 → 10" in again["text"]
    assert "2. вчора 09:00 · olena: Ліміт на день · виконавець «Аня»: 5 → 10" in again["text"]
    assert leadgen.values[LIMIT_1] == 10


async def test_as_it_was_on_a_day(client, fake_llm, leadgen):
    three_changes(leadgen)
    leadgen.journal[LIMIT_1][1]["ts"] = "2026-12-05T15:30:00+02:00"
    said = command("undo", back_item(from_=YESTERDAY))
    bot = await say(client, fake_llm, "верни Ані ліміт як був у неділю", said)

    assert bot["text"] == "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 20"
    assert leadgen.values[LIMIT_1] == 20


async def test_a_day_with_changes_lists_them(client, fake_llm, leadgen):
    three_changes(leadgen)
    said = command("undo", back_item(from_=YESTERDAY))
    bot = await say(client, fake_llm, "верни Ані ліміт як був учора", said)

    assert actions(bot) == ["pick:1", "pick:2"]  # which value of that day: the person says
    assert "2. вчора 15:30 · olena: Ліміт на день · виконавець «Аня»: 10 → 20" in bot["text"]
    assert "apply" not in leadgen.paths()


async def test_nothing_to_return(client, fake_llm, leadgen):
    bot = await say(client, fake_llm, "поверни Борі ліміт", command("undo", back_item("Боря")))
    assert bot["text"] == (
        "Нема що повертати:\n• Ліміт на день · виконавець «Боря»: не змінювалось, зараз 5"
    )

    leadgen.values[LIMIT_1] = 10
    leadgen.journal[LIMIT_1] = [journal("2026-12-01T12:00:00+02:00", 5, 10)]
    said = command("undo", back_item(from_="2026-12-03"))
    bot = await say(client, fake_llm, "верни Ані як було в четвер", said)
    assert bot["text"] == (
        "Нема що повертати:\n"
        "• Ліміт на день · виконавець «Аня»: з чт 03.12 не змінювалось, зараз 10"
    )
    assert "apply" not in leadgen.paths()


async def test_critical_return_waits_for_yes(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.enabled"})
    leadgen.values[("runner.enabled", 1)] = False
    leadgen.journal[("runner.enabled", 1)] = [journal(f"{TODAY}T09:00:00+02:00", True, False)]
    said = command("undo", {"setting": "runner.enabled", "who": "Аня"})
    ask = await say(client, fake_llm, "увімкни Аню як було", said)

    assert "Точно змінити «Увімкнено» для Аня?" in ask["text"]
    assert actions(ask) == ["yes", "no"]
    assert leadgen.values[("runner.enabled", 1)] is False

    done = await press(client, ask, "yes")
    assert done["text"] == "Повернуто:\n• Увімкнено · виконавець «Аня»: ні → так"
    assert leadgen.body("apply")["confirmed"] is True
    assert leadgen.values[("runner.enabled", 1)] is True


async def test_return_asks_to_drop_the_later_days_too(client, fake_llm, leadgen):
    leadgen.values[LIMIT_1] = 30
    leadgen.journal[LIMIT_1] = [journal(f"{TODAY}T09:00:00+02:00", 5, 30, "anna", "c1")]
    leadgen.scheduled["c1"] = [waiting(TOMORROW, 1, 40, 30)]
    bot = await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))

    assert bot["text"] == (
        "Повернуто:\n• Ліміт на день · виконавець «Аня»: 30 → 5\n\n"
        "На це ще заплановано:\n• завтра: Ліміт на день · виконавець «Аня»: 40\n"
        "Заплановане теж зняти?"
    )
    assert [b["label"] for b in bot["buttons"]] == [
        "Скасувати",
        "Зняти заплановане",
        "Залишити заплановане",
    ]
    assert leadgen.body("scheduled") == {
        "actor": ANNA,
        "field": "runner.day_limit",
        "object": 1,
        "part": None,
    }

    done = await press(client, bot, "yes")
    assert done["text"] == "Знято заплановане:\n• завтра: Ліміт на день · виконавець «Аня»: 40"
    assert leadgen.scheduled == {}
    returned = next(m for m in await history(client) if m["id"] == bot["id"])
    assert actions(returned) == ["undo"]  # the return itself can still be undone


async def test_no_keeps_the_later_days(client, fake_llm, leadgen):
    leadgen.values[LIMIT_1] = 30
    leadgen.journal[LIMIT_1] = [journal(f"{TODAY}T09:00:00+02:00", 5, 30)]
    leadgen.scheduled["c1"] = [waiting(TOMORROW, 1, 40, 30)]
    await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))

    done = await say(client, fake_llm, "ні")
    assert done["text"] == "Добре, заплановане залишається."
    assert len(leadgen.scheduled["c1"]) == 1
    assert leadgen.values[LIMIT_1] == 5  # the return stays


async def test_a_value_changed_meanwhile_is_not_overwritten(client, fake_llm, leadgen):
    three_changes(leadgen)
    bot = await say(client, fake_llm, "поверни Ані ліміт як було", command("undo", back_item()))
    leadgen.values[LIMIT_1] = 99  # someone changed it in the admin after the list

    done = await press(client, bot, "pick:1")
    assert done["text"] == "Не повернуто:\n• Вже змінено: зараз 99"
    assert leadgen.values[LIMIT_1] == 99


async def test_pick_of_no_number_is_refused(client, leadgen):
    body = {"actor": ANNA, "message_id": "00000000-0000-0000-0000-000000000001", "action": "pick:0"}
    r = await client.post("/v1/leadgen/button", json=body, headers=HEADERS)
    assert r.status_code == 422
