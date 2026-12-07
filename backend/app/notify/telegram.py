"""Telegram Bot API: its methods and file downloads. The token is in the URL, so errors carry
only the Telegram description, never the URL."""

from typing import Any

import httpx

MAX_TEXT = 4000  # Telegram's limit is 4096


class TelegramError(Exception):
    def __init__(self, status: int, description: str) -> None:
        super().__init__(f"telegram {status}: {description}")
        self.status = status
        self.description = description

    @property
    def permanent(self) -> bool:
        # a wrong token, a chat the bot is not in, a blocked bot: retrying will not help
        return 400 <= self.status < 500 and self.status != 429


async def call(
    http: httpx.AsyncClient,
    api_url: str,
    token: str,
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> Any:
    """One Bot API method; its `result`."""
    try:
        resp = await http.post(
            f"{api_url.rstrip('/')}/bot{token}/{method}", json=payload, timeout=timeout
        )
    except httpx.HTTPError as exc:
        raise TelegramError(0, type(exc).__name__) from None
    if resp.status_code >= 400:
        raise TelegramError(resp.status_code, _description(resp))
    try:
        return resp.json().get("result")
    except (ValueError, AttributeError):
        return None


async def download(
    http: httpx.AsyncClient, api_url: str, token: str, file_path: str, *, timeout: float = 60.0
) -> bytes:
    """A file by getFile's `file_path` (Telegram gives bots files up to 20 MB)."""
    try:
        resp = await http.get(f"{api_url.rstrip('/')}/file/bot{token}/{file_path}", timeout=timeout)
    except httpx.HTTPError as exc:
        raise TelegramError(0, type(exc).__name__) from None
    if resp.status_code >= 400:
        raise TelegramError(resp.status_code, _description(resp))
    return resp.content


async def send_message(
    http: httpx.AsyncClient, api_url: str, token: str, chat_id: str | int, text: str
) -> None:
    await call(
        http,
        api_url,
        token,
        "sendMessage",
        {"chat_id": chat_id, "text": text[:MAX_TEXT], "disable_web_page_preview": True},
    )


def _description(resp: httpx.Response) -> str:
    try:
        description = str(resp.json().get("description") or "")
    except (ValueError, AttributeError):
        description = ""
    return description[:300] or "error"
