"""lead_gen's control API: POST {LEADGEN_URL}/api/control/<path> with the shared token.

Every request names the person (actor); lead_gen checks they may control it. 403 — no
access (text for the person), 422 — a wrong request (text; `unavailable` — the setting is
not on the list the chat may change).
"""

import time
from typing import TYPE_CHECKING, Any

import httpx

from app.errors import AppError
from app.logging import get_logger

if TYPE_CHECKING:
    from app.services import Services

log = get_logger(__name__)

CATALOG_TTL_S = 60.0


class LeadgenError(Exception):
    """lead_gen said no: 403 / 422 with a text for the person."""

    def __init__(self, status: int, text: str, data: dict[str, Any]):
        super().__init__(text)
        self.status, self.text, self.data = status, text, data

    @property
    def unavailable(self) -> bool:
        return bool(self.data.get("unavailable"))


class LeadgenClient:
    def __init__(self, services: "Services"):
        settings = services.settings
        if not settings.leadgen_url or not settings.leadgen_control_token.get_secret_value():
            raise AppError("leadgen.off", status=503)
        self.services = services
        self.base = settings.leadgen_url.rstrip("/")
        self.token = settings.leadgen_control_token.get_secret_value()
        self.timeout = settings.leadgen_timeout_s

    async def call(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self.services.http.post(
                f"{self.base}/api/control/{path}",
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            log.warning("leadgen.http_error", path=path, error=type(exc).__name__)
            raise AppError(
                "leadgen.unavailable", {"error": type(exc).__name__}, status=503
            ) from exc
        if response.status_code in (403, 422):
            try:
                data = response.json()
            except ValueError:
                data = {}
            raise LeadgenError(response.status_code, str(data.get("error") or ""), data)
        if response.status_code >= 400:
            log.warning("leadgen.bad_status", path=path, status=response.status_code)
            raise AppError(
                "leadgen.unavailable", {"error": f"HTTP {response.status_code}"}, status=503
            )
        return response.json()

    async def catalog(self, actor: dict[str, Any], actor_key: str) -> dict[str, Any]:
        """The catalog, kept a minute per person (lead_gen checks their access with it)."""
        cache: dict[str, tuple[float, dict[str, Any]]] = self.services.extra.setdefault(
            "leadgen_catalog", {}
        )
        found = cache.get(actor_key)
        if found is not None and time.monotonic() - found[0] < CATALOG_TTL_S:
            return found[1]
        data = await self.call("catalog", {"actor": actor})
        cache[actor_key] = (time.monotonic(), data)
        return data
