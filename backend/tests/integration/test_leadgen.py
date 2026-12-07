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
        return httpx.Response(200, json=getattr(self, path)(body))

    def catalog(self, body: dict[str, Any]) -> dict[str, Any]:
        objects = [{"id": i, "name": n} for i, n in NAMES.items()]
        return {
            "today": "2026-12-07",
            "admin_url": "https://lg.test/admin/",
            "fields": [_describe(k) for k in FIELDS],
            "targets": [{"code": "runner", "label": "виконавець", "url": "", "objects": objects}],
            "pages": [],
        }

    def _shown(self, value: Any) -> str:
        return ("так" if value else "ні") if isinstance(value, bool) else str(value)

    def read(self, body: dict[str, Any]) -> dict[str, Any]:
        key = body["field"]
        ids = [int(body["object"])] if body.get("object") else list(NAMES)
        values = [
            {
                "object": {"id": i, "name": NAMES[i]},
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
        results = []
        for c in body["changes"]:
            key, obj = c["field"], int(c["object"])
            old, new = self.values[(key, obj)], _value(FIELDS[key]["kind"], c["value"])
            results.append(
                {
                    "field": key,
                    "label": FIELDS[key]["label"],
                    "object": {"id": obj, "name": NAMES[obj]},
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
        changed = [r for r in results if r["changed"]]
        if not changed:
            return {"status": "unchanged", "results": results, "confirm": [], "errors": []}
        critical = [r for r in changed if r["critical"]]
        confirm = [f"Точно змінити «{r['label']}» для {r['object']['name']}?" for r in critical]
        blocks = [b for r in changed for b in r["blocks"]]
        if blocks:
            confirm += [*blocks[:-1], f"{blocks[-1]} Все одно змінити?"]
        if confirm and not body.get("confirmed"):
            return {"status": "need_confirm", "results": results, "confirm": confirm, "errors": []}
        for r in changed:
            self.values[(r["field"], r["object"]["id"])] = r["new"]
        return {"status": "applied", "results": results, "confirm": [], "errors": []}

    def undo(self, body: dict[str, Any]) -> dict[str, Any]:
        changes = [
            {"field": r["field"], "object": r["object"]["id"], "value": r["old"]}
            for r in body["results"]
        ]
        return self.apply({"changes": changes, "confirmed": body.get("confirmed")})


def command(kind: str, *items: dict[str, str], reply: str = "") -> dict[str, Any]:
    keys = ("setting", "who", "part", "value", "from", "until")
    return {"kind": kind, "items": [{k: i.get(k, "") for k in keys} for i in items], "reply": reply}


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

    assert "Ліміт на день · Аня: 5 → 30" in bot["text"]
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
        "• Ліміт на день · Аня: 5 → 30\n"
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

    assert "По днях · Ліміт на день · Аня: сьогодні: 20" in bot["text"]
    assert "По днях · Ліміт на день · Боря: сьогодні: 15" in bot["text"]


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
    assert done["text"].startswith("Змінено:\n• Ліміт на день · Аня: 5 → 30\nЗверніть увагу:\n")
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
    assert "Увімкнено · Аня: так → ні" in done["text"]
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
    assert bot["text"] == "Яке нове значення для «Ліміт на день»?"


async def test_unknown_record_is_named_back(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:object:*": "none"}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Віра", "value": "3"})
    bot = await say(client, fake_llm, "Вірі 3", said)
    assert bot["text"] == "Не знайшов виконавець «Віра». Є: «Аня», «Боря»."


async def test_record_by_other_words_goes_through_the_decision(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit", "leadgen:object:*": "2"}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Борис", "value": "9"})
    await say(client, fake_llm, "Борису 9", said)
    assert leadgen.values[("runner.day_limit", 2)] == 9


async def test_unsure_setting_is_asked_about(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider(
        {"leadgen:field:*": "runner.day_limit"}, unsure={"leadgen:*": BelowAction.ASK_CLIENT}
    )
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    bot = await say(client, fake_llm, "Ані 30", said)
    assert bot["text"].startswith("Ви про «Ліміт на день»?")
    assert "apply" not in leadgen.paths()


async def test_setting_outside_the_list_is_unavailable(client, fake_llm, leadgen, services):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "none"})
    bot = await say(client, fake_llm, "зміни пароль", command("change", {"setting": "пароль"}))
    assert "через чат змінити чи показати не можна" in bot["text"]
    assert bot["links"] == [{"label": "Відкрити в адмінці", "url": "https://lg.test/admin/"}]


# --- read --------------------------------------------------------------------------------------


async def test_read_shows_one_value_when_everyone_has_it(client, fake_llm, leadgen):
    bot = await say(
        client, fake_llm, "який ліміт?", command("read", {"setting": "runner.day_limit"})
    )
    assert bot["text"] == "«Ліміт на день» у всіх: 5"
    assert leadgen.body("read")["object"] is None


async def test_read_lists_records_when_they_differ(client, fake_llm, leadgen):
    leadgen.values[("runner.day_limit", 2)] = 12
    bot = await say(client, fake_llm, "ліміти?", command("read", {"setting": "runner.day_limit"}))
    assert bot["text"] == "«Ліміт на день»:\n• Аня: 5\n• Боря: 12"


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
