"""Voice → text for the lead_gen chat: OpenAI's transcription (Whisper). Only that: the text
then goes the way of a typed message (flow.on_voice).

Its own key, LEADGEN_OPENAI_API_KEY: empty → voice is off and the person is asked to type.
"""

from typing import TYPE_CHECKING

import httpx

from app.leadgen import texts
from app.logging import get_logger

if TYPE_CHECKING:
    from app.services import Services

log = get_logger(__name__)

MAX_BYTES = 10 * 1024 * 1024  # OpenAI takes up to 25 MB; a spoken command is far smaller
MAX_SECONDS = 180
TIMEOUT_S = 60.0
# what browsers record and Telegram sends → the file extension OpenAI knows the format by
FORMATS = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "video/mp4": "mp4",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
}


class VoiceError(Exception):
    """The voice gave no text; `text` is the bot's reply."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text


def base_mime(mime: str) -> str:
    return mime.split(";")[0].strip().lower()  # «audio/webm;codecs=opus» → audio/webm


async def transcribe(
    services: "Services", audio: bytes, mime: str, seconds: float | None = None
) -> str:
    """The words of the voice; "" when nothing was said. Raises VoiceError."""
    settings = services.settings
    key = settings.leadgen_openai_api_key.get_secret_value()
    if not key:
        raise VoiceError(texts.VOICE_OFF)
    mime = base_mime(mime)
    ext = FORMATS.get(mime)
    if ext is None:
        raise VoiceError(texts.VOICE_FORMAT)
    if len(audio) > MAX_BYTES or (seconds or 0) > MAX_SECONDS:
        raise VoiceError(texts.voice_too_long(MAX_SECONDS // 60))
    if not audio:
        return ""
    try:
        r = await services.http.post(
            f"{settings.openai_base_url.rstrip('/')}/audio/transcriptions",
            headers={"Authorization": f"Bearer {key}"},
            data={"model": settings.leadgen_transcribe_model, "response_format": "json"},
            files={"file": (f"voice.{ext}", audio, mime)},
            timeout=TIMEOUT_S,
        )
    except httpx.HTTPError as exc:
        log.warning("leadgen.voice_unreachable", error=type(exc).__name__)
        raise VoiceError(texts.VOICE_DOWN) from None
    if r.status_code in (401, 403):
        log.error("leadgen.voice_key_refused", status=r.status_code)
        raise VoiceError(texts.VOICE_KEY)
    if r.status_code != 200:
        log.warning("leadgen.voice_failed", status=r.status_code, body=r.text[:300])
        raise VoiceError(texts.VOICE_DOWN)
    try:
        text = r.json().get("text")
    except (ValueError, AttributeError):
        raise VoiceError(texts.VOICE_DOWN) from None
    return str(text or "").strip()
