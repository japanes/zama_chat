"""Voice in the lead_gen chat: /v1/leadgen/voice → OpenAI's transcription → the usual turn."""

import base64
import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.db.models import LlmRole
from app.decisions.fake import FakeDecider
from app.leadgen import texts, voice
from tests.conftest import chat_reply
from tests.factories import make_model
from tests.integration.test_leadgen import ANNA, HEADERS, TOKEN, Leadgen, command

VOICE_KEY = "voice-key"
AUDIO = b"\x1aE\xdf\xa3 fake webm"


class Whisper:
    """OpenAI's /audio/transcriptions: answers `text`, or `fail`."""

    def __init__(self) -> None:
        self.text = ""
        self.fail: httpx.Response | Exception | None = None
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/transcriptions"
        self.requests.append(request)
        if isinstance(self.fail, Exception):
            raise self.fail
        return self.fail or httpx.Response(200, json={"text": self.text})


class Stubs:
    def __init__(self) -> None:
        self.leadgen = Leadgen()
        self.whisper = Whisper()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "lg.test":
            return self.leadgen(request)
        assert request.url.host == "openai.test", request.url
        return self.whisper(request)


@pytest.fixture
async def stubs(services) -> Stubs:
    services.settings = services.settings.model_copy(
        update={
            "leadgen_url": "https://lg.test",
            "leadgen_control_token": SecretStr(TOKEN),
            "openai_base_url": "https://openai.test/v1",
            "leadgen_openai_api_key": SecretStr(VOICE_KEY),
        }
    )
    stubs = Stubs()
    services.http = httpx.AsyncClient(transport=httpx.MockTransport(stubs))
    services.extra["decider"] = FakeDecider({"leadgen:field:*": "runner.day_limit"})
    await make_model(services.sm, "openai/extract", roles=(LlmRole.EXTRACT,))
    return stubs


async def speak(
    client, audio: bytes = AUDIO, mime: str = "audio/webm;codecs=opus", **extra: Any
) -> list[dict[str, Any]]:
    body = {"actor": ANNA, "audio": base64.b64encode(audio).decode(), "mime": mime, **extra}
    r = await client.post("/v1/leadgen/voice", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()["messages"]


async def test_voice_goes_the_way_of_a_typed_message(client, fake_llm, stubs):
    stubs.whisper.text = " Поставь Ане лимит 30. "
    said = command("change", {"setting": "runner.day_limit", "who": "Аня", "value": "30"})
    fake_llm.push(chat_reply(json.dumps(said, ensure_ascii=False)))

    user, bot = await speak(client, seconds=4.2)

    assert user["text"] == "Поставь Ане лимит 30." and user["voice"] is True
    assert bot["voice"] is False and "30" in bot["text"]
    assert stubs.leadgen.values[("runner.day_limit", 1)] == 30
    (request,) = stubs.whisper.requests
    assert request.headers["authorization"] == f"Bearer {VOICE_KEY}"
    sent = request.content
    assert b'filename="voice.webm"' in sent and b"Content-Type: audio/webm" in sent
    assert b'name="model"\r\n\r\nwhisper-1' in sent and AUDIO in sent


async def test_a_stranger_gets_the_refusal_and_no_transcription(client, stubs):
    stubs.leadgen.fail = httpx.Response(403, json={"error": "Ваш Telegram ID: 42. Попросіть…"})

    user, bot = await speak(client)

    assert user["text"] == texts.VOICE and user["voice"] is True
    assert bot["text"] == "Ваш Telegram ID: 42. Попросіть…"
    assert stubs.whisper.requests == []


async def test_lead_gen_down_is_said_before_transcribing(client, stubs):
    stubs.leadgen.fail = httpx.ConnectError("refused")
    _, bot = await speak(client)
    assert bot["text"] == texts.LEADGEN_DOWN and stubs.whisper.requests == []


async def test_without_the_key_voice_is_off(client, services, stubs):
    services.settings = services.settings.model_copy(
        update={"leadgen_openai_api_key": SecretStr("")}
    )
    _, bot = await speak(client)
    assert bot["text"] == texts.VOICE_OFF and stubs.whisper.requests == []


@pytest.mark.parametrize(
    ("fail", "said"),
    [
        (httpx.Response(500, json={"error": {"message": "boom"}}), texts.VOICE_DOWN),
        (httpx.Response(401, json={"error": {"message": "bad key"}}), texts.VOICE_KEY),
        (httpx.ReadTimeout("slow"), texts.VOICE_DOWN),
        (httpx.Response(200, text="not json"), texts.VOICE_DOWN),
    ],
)
async def test_transcription_failure_is_said(client, stubs, fail, said):
    stubs.whisper.fail = fail
    user, bot = await speak(client)
    assert user["text"] == texts.VOICE and bot["text"] == said


async def test_silence_is_said(client, stubs):
    stubs.whisper.text = "  "
    _, bot = await speak(client)
    assert bot["text"] == texts.VOICE_EMPTY


async def test_too_long_or_unknown_format_is_not_sent(client, stubs):
    _, bot = await speak(client, seconds=voice.MAX_SECONDS + 1)
    assert bot["text"] == texts.voice_too_long(voice.MAX_SECONDS // 60)
    _, bot = await speak(client, mime="audio/x-unknown")
    assert bot["text"] == texts.VOICE_FORMAT
    assert stubs.whisper.requests == []


async def test_telegram_ogg_and_safari_mp4_get_their_extensions(client, fake_llm, stubs):
    stubs.whisper.text = "так"
    fake_llm.default = chat_reply(json.dumps(command("yes")))
    await speak(client, mime="audio/ogg")
    await speak(client, mime="audio/mp4")
    names = [r.content.split(b'filename="')[1].split(b'"')[0] for r in stubs.whisper.requests]
    assert names == [b"voice.ogg", b"voice.m4a"]


async def test_broken_audio_is_refused(client, stubs):
    body = {"actor": ANNA, "audio": "not base64!", "mime": "audio/webm"}
    r = await client.post("/v1/leadgen/voice", json=body, headers=HEADERS)
    assert r.status_code == 422 and r.json()["error"]["code"] == "leadgen.bad_audio"


async def test_history_keeps_the_voice_mark(client, fake_llm, stubs):
    stubs.whisper.text = "так"
    fake_llm.push(chat_reply(json.dumps(command("yes"))))
    await speak(client)
    r = await client.post("/v1/leadgen/history", json={"actor": ANNA}, headers=HEADERS)
    assert [(m["role"], m["voice"]) for m in r.json()["messages"]] == [
        ("user", True),
        ("bot", False),
    ]
