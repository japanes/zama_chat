"""The lead_gen chat in Telegram: the webhook, its jobs and the Bot API (a fake of it)."""

import json
import uuid
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.db.models import Job, JobStatus, LeadgenMessage, LlmRole
from app.decisions.fake import FakeDecider
from app.jobs.tasks import HANDLERS
from app.jobs.worker import Worker
from app.leadgen import flow, telegram, texts, voice
from tests.conftest import chat_reply
from tests.factories import make_model
from tests.integration.test_leadgen import PAGES, TOKEN, Leadgen, command
from tests.integration.test_leadgen_voice import AUDIO, VOICE_KEY, Whisper

BOT = "123:bot-token"
SECRET = {telegram.SECRET_HEADER: telegram.webhook_secret(BOT)}
ANNA_ID = 42


def ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


class Telegram:
    """The Bot API: records the methods called; `refuse` answers a method once with an error;
    `no_url_buttons` refuses URL buttons, as Telegram does for a local address."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.downloads: list[str] = []
        self.refuse: dict[str, httpx.Response] = {}
        self.no_url_buttons = False
        self.sent_id = 100

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def bodies(self, method: str) -> list[dict[str, Any]]:
        return [b for m, b in self.calls if m == method]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(f"/file/bot{BOT}/"):
            self.downloads.append(path.removeprefix(f"/file/bot{BOT}/"))
            return httpx.Response(200, content=AUDIO)
        assert path.startswith(f"/bot{BOT}/"), path
        method = path.removeprefix(f"/bot{BOT}/")
        body = json.loads(request.content)
        self.calls.append((method, body))
        if method in self.refuse:
            return self.refuse.pop(method)
        if method == "sendMessage":
            rows = (body.get("reply_markup") or {}).get("inline_keyboard") or []
            if self.no_url_buttons and any("url" in key for row in rows for key in row):
                err = "Bad Request: inline keyboard button URL is invalid"
                return httpx.Response(400, json={"ok": False, "description": err})
            self.sent_id += 1
            return ok({"message_id": self.sent_id, "chat": {"id": body["chat_id"]}})
        if method == "getFile":
            return ok({"file_id": body["file_id"], "file_path": "voice/file_7.oga"})
        return ok(True)


class Stubs:
    def __init__(self) -> None:
        self.leadgen = Leadgen()
        self.whisper = Whisper()
        self.telegram = Telegram()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "lg.test":
            return self.leadgen(request)
        if host == "openai.test":
            return self.whisper(request)
        assert host == "tg.test", request.url
        return self.telegram(request)


@pytest.fixture
async def stubs(services) -> Stubs:
    services.settings = services.settings.model_copy(
        update={
            "leadgen_url": "https://lg.test",
            "leadgen_control_token": SecretStr(TOKEN),
            "openai_base_url": "https://openai.test/v1",
            "leadgen_openai_api_key": SecretStr(VOICE_KEY),
            "leadgen_telegram_bot_token": SecretStr(BOT),
            "telegram_api_url": "https://tg.test",
            "public_api_url": "https://zama.test",
        }
    )
    stubs = Stubs()
    services.http = httpx.AsyncClient(transport=httpx.MockTransport(stubs))
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    await make_model(services.sm, "openai/extract", roles=(LlmRole.EXTRACT,))
    return stubs


_update_ids = iter(range(1, 10_000))


def message(text: str = "", *, chat_type: str = "private", **extra: Any) -> dict[str, Any]:
    person = {"id": ANNA_ID, "is_bot": False, "first_name": "Аня"}
    chat = {"id": ANNA_ID if chat_type == "private" else -100, "type": chat_type}
    m: dict[str, Any] = {"message_id": 1, "from": person, "chat": chat, "date": 0, **extra}
    if text:
        m["text"] = text
    return {"update_id": next(_update_ids), "message": m}


def pressed(bot_message: str, action: str) -> dict[str, Any]:
    person = {"id": ANNA_ID, "is_bot": False, "first_name": "Аня"}
    return {
        "update_id": next(_update_ids),
        "callback_query": {
            "id": "cb-1",
            "from": person,
            "message": {"message_id": 1, "chat": {"id": ANNA_ID, "type": "private"}},
            "data": f"lg:{bot_message}:{action}",
        },
    }


async def post(client, update: dict[str, Any], headers: dict[str, str] = SECRET) -> int:
    r = await client.post("/v1/leadgen/telegram", json=update, headers=headers)
    return r.status_code


async def run(services) -> None:
    await Worker(services.sm, services.clock, HANDLERS, services=services).run_due()


async def send(client, services, update: dict[str, Any]) -> None:
    assert await post(client, update) == 200
    await run(services)


def keyboard(body: dict[str, Any]) -> list[list[dict[str, str]]]:
    return (body.get("reply_markup") or {}).get("inline_keyboard") or []


def bot_message_of(body: dict[str, Any]) -> str:
    """The zama message id in the reply's first callback button."""
    data = next(k["callback_data"] for row in keyboard(body) for k in row if "callback_data" in k)
    return data.split(":")[1]


async def jobs(services, kind: str) -> list[Job]:
    async with services.sm() as session:
        rows = await session.execute(select(Job).where(Job.kind == kind).order_by(Job.created_at))
        return list(rows.scalars())


# --- the webhook ----------------------------------------------------------------------------


async def test_the_webhook_takes_only_telegrams_updates(client, services, stubs):
    update = message("привіт")
    assert await post(client, update, headers={}) == 403
    assert await post(client, update, headers={telegram.SECRET_HEADER: "wrong"}) == 403
    r = await client.post(
        "/v1/leadgen/telegram", content=b"not json", headers={**SECRET, "content-type": "text"}
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "leadgen.telegram_bad_update"
    assert await jobs(services, telegram.UPDATE_JOB) == []

    assert await post(client, update) == 200
    assert await post(client, update) == 200  # Telegram's repeat of the same update
    (job,) = await jobs(services, telegram.UPDATE_JOB)
    assert job.max_attempts == 1  # a turn is never run twice


async def test_without_the_bot_token_the_webhook_is_off(client, services, stubs):
    services.settings = services.settings.model_copy(
        update={"leadgen_telegram_bot_token": SecretStr("")}
    )
    r = await client.post("/v1/leadgen/telegram", json=message("привіт"), headers=SECRET)
    assert r.status_code == 503 and r.json()["error"]["code"] == "leadgen.telegram_off"


async def test_the_webhook_is_set_on_https_only(services, stubs):
    await telegram.queue_webhook(services)
    await telegram.queue_webhook(services)  # a second start before the job ran: one job
    await run(services)
    (body,) = stubs.telegram.bodies("setWebhook")
    assert body == {
        "url": "https://zama.test/v1/leadgen/telegram",
        "secret_token": telegram.webhook_secret(BOT),
        "allowed_updates": ["message", "callback_query"],
    }

    services.settings = services.settings.model_copy(
        update={"public_api_url": "http://localhost:8090"}
    )
    await telegram.queue_webhook(services)
    await run(services)
    assert len(stubs.telegram.bodies("setWebhook")) == 1
    last = (await jobs(services, telegram.WEBHOOK_JOB))[-1]
    assert last.status == JobStatus.FAILED and "https" in (last.last_error or "")


# --- messages ---------------------------------------------------------------------------------


async def test_start_greets_with_the_persons_id(client, services, stubs):
    await send(client, services, message("/start"))
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["chat_id"] == ANNA_ID
    assert body["text"] == texts.telegram_hello(ANNA_ID)
    assert stubs.leadgen.body("catalog")["actor"] == {"via": "telegram", "telegram_id": ANNA_ID}


async def test_a_stranger_gets_lead_gens_refusal(client, services, stubs):
    refusal = f"Ваш Telegram ID: {ANNA_ID}. Попросіть адміністратора додати його."
    stubs.leadgen.fail = httpx.Response(403, json={"error": refusal})
    await send(client, services, message("/start"))
    await send(client, services, message("постав Ані 30"))
    assert [b["text"] for b in stubs.telegram.bodies("sendMessage")] == [refusal, refusal]


async def test_a_text_turn_answers_with_the_undo_button(client, services, fake_llm, stubs):
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))

    await send(client, services, message("Ані ліміт 30 на день"))

    assert stubs.leadgen.values[("runner.day_limit", 1)] == 30
    (body,) = stubs.telegram.bodies("sendMessage")
    assert "Ліміт на день · виконавець «Аня»: 5 → 30" in body["text"]
    reply_id = bot_message_of(body)
    assert keyboard(body) == [
        [{"text": flow.LABELS["undo"], "callback_data": f"lg:{reply_id}:undo"}],
        [{"text": "Відкрити в адмінці", "url": "https://lg.test/admin/runner/1/"}],
    ]
    async with services.sm() as session:
        reply = await session.get(LeadgenMessage, uuid.UUID(reply_id))
    assert reply is not None
    assert reply.data["tg"] == {"chat": ANNA_ID, "id": 101, "links": True, "shown": ["undo"]}


async def test_a_voice_is_downloaded_heard_and_shown(client, services, fake_llm, stubs):
    stubs.whisper.text = "Ані ліміт 30"
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))
    sound = {"file_id": "v-1", "duration": 3, "mime_type": "audio/ogg", "file_size": 9000}

    await send(client, services, message(voice=sound))

    assert stubs.telegram.bodies("getFile") == [{"file_id": "v-1"}]
    assert stubs.telegram.downloads == ["voice/file_7.oga"]
    (request,) = stubs.whisper.requests
    assert AUDIO in request.content and b'filename="voice.ogg"' in request.content
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["text"].startswith("🎤 «Ані ліміт 30»\n\n")
    assert stubs.leadgen.values[("runner.day_limit", 1)] == 30


async def test_a_too_long_voice_is_not_downloaded(client, services, stubs):
    sound = {"file_id": "v-2", "duration": voice.MAX_SECONDS + 60, "mime_type": "audio/ogg"}
    await send(client, services, message(voice=sound))
    assert "getFile" not in stubs.telegram.methods() and stubs.whisper.requests == []
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["text"] == texts.voice_too_long(voice.MAX_SECONDS // 60)


async def test_a_sticker_or_a_group_is_not_a_command(client, services, stubs):
    await send(client, services, message(sticker={"file_id": "s"}))
    await send(client, services, message("постав Ані 30", chat_type="group"))
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["text"] == texts.TELEGRAM_ONLY
    assert stubs.leadgen.calls == []


async def test_an_unexpected_failure_is_told(client, services, stubs, monkeypatch):
    async def boom(*_: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(flow, "on_message", boom)
    await send(client, services, message("постав Ані 30"))
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["text"] == texts.TELEGRAM_FAILED
    (job,) = await jobs(services, telegram.UPDATE_JOB)
    assert job.status == JobStatus.FAILED


# --- buttons --------------------------------------------------------------------------------


async def test_yes_confirms_and_the_question_loses_its_buttons(client, services, fake_llm, stubs):
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.enabled"})
    said = command("change", {"setting": "runner.enabled", "who": "Аня", "value": "false"})
    fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))
    await send(client, services, message("вимкни Аню"))
    (ask,) = stubs.telegram.bodies("sendMessage")
    question = bot_message_of(ask)
    link = [{"text": "Відкрити в адмінці", "url": "https://lg.test/admin/runner/1/"}]
    assert keyboard(ask) == [
        [{"text": texts.YES, "callback_data": f"lg:{question}:yes"}],
        [{"text": texts.NO, "callback_data": f"lg:{question}:no"}],
        link,
    ]

    await send(client, services, pressed(question, "yes"))

    assert stubs.telegram.bodies("answerCallbackQuery") == [{"callback_query_id": "cb-1"}]
    assert stubs.leadgen.values[("runner.enabled", 1)] is False
    done = stubs.telegram.bodies("sendMessage")[-1]
    assert "Увімкнено · виконавець «Аня»: так → ні" in done["text"]
    (edit,) = stubs.telegram.bodies("editMessageReplyMarkup")
    # the yes / no go, the link stays
    assert edit == {
        "chat_id": ANNA_ID,
        "message_id": 101,
        "reply_markup": {"inline_keyboard": [link]},
    }

    await send(client, services, pressed(question, "yes"))  # an old copy of the button
    assert stubs.telegram.bodies("sendMessage")[-1]["text"].startswith("Немає питання")
    assert len(stubs.telegram.bodies("editMessageReplyMarkup")) == 1  # nothing new to fix


async def test_a_button_of_another_dialog_is_gone(client, services, stubs):
    await send(client, services, pressed(str(uuid.uuid4()), "undo"))
    (body,) = stubs.telegram.bodies("sendMessage")
    assert body["text"] == texts.BUTTON_GONE


async def test_a_forged_button_is_only_answered(client, services, stubs):
    update = pressed("x", "undo")
    update["callback_query"]["data"] = "lg:../admin:drop"
    await send(client, services, update)
    assert stubs.telegram.methods() == ["answerCallbackQuery"]


# --- links and sending ------------------------------------------------------------------------


async def test_links_go_as_buttons_or_into_the_text(client, services, fake_llm, stubs):
    fake_llm.default = chat_reply(json.dumps(command("where", reply="Тут:", pages=(1,))))
    await send(client, services, message("де відправлене?"))
    (body,) = stubs.telegram.bodies("sendMessage")
    label = "Розсилка · Повідомлення"
    assert keyboard(body) == [[{"text": label, "url": PAGES[0]["url"]}]]

    stubs.telegram.no_url_buttons = True
    await send(client, services, message("де відправлене?"))
    refused, sent = stubs.telegram.bodies("sendMessage")[1:]
    assert keyboard(refused) and "reply_markup" not in sent
    assert sent["text"] == f"Тут:\n\n{label}: {PAGES[0]['url']}"


async def test_sending_is_retried_and_not_repeated(client, services, fake_llm, stubs):
    fake_llm.push(chat_reply(json.dumps(command("where", reply="Тут:", pages=(1,)))))
    stubs.telegram.refuse["sendMessage"] = httpx.Response(502, json={"ok": False})
    await send(client, services, message("де відправлене?"))
    (job,) = await jobs(services, telegram.SEND_JOB)
    assert job.status == JobStatus.QUEUED and job.attempts == 1

    services.clock.advance(seconds=telegram.RETRY_S + 1)
    await run(services)
    assert len(stubs.telegram.bodies("sendMessage")) == 2  # the failed one and the retry
    (job,) = await jobs(services, telegram.SEND_JOB)
    assert job.status == JobStatus.DONE
