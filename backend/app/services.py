"""Process-wide services: one engine, one httpx client, one LLM client.

AI_PROVIDER (settings) picks the LLM backend and the main decider: the Vercel AI Gateway
with Jev, or OpenAI directly with the OpenAI Decisions API.

Created once in the API lifespan, the worker and the CLI. Tests build it with a
ManualClock and fake backends.
"""

from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.admin.mailer import make_mailer
from app.channels.base import ChannelAdapter
from app.channels.http import HttpChannel
from app.channels.instagram.channel import InstagramChannel
from app.channels.instagram.client import InstagramClient
from app.core.clock import Clock, SystemClock
from app.crypto import Crypto
from app.db.models import ChannelKind
from app.db.session import make_engine, make_sessionmaker
from app.decisions.jev_decider import JevDecider
from app.decisions.llm_decider import LLMDecider
from app.decisions.openai_decider import OpenAIDecisionsDecider
from app.decisions.policy import DecisionPolicy
from app.llm.gateway_catalog import GatewayCatalog
from app.llm.openai_client import GATEWAY_OPENAI_PREFIX, ChatBackend, make_backend
from app.llm.service import LLMService
from app.search.base import make_search_clients
from app.settings import Settings, get_settings


@dataclass
class Services:
    settings: Settings
    clock: Clock
    engine: AsyncEngine
    sm: async_sessionmaker[AsyncSession]
    http: httpx.AsyncClient
    backend: ChatBackend
    llm: LLMService
    catalog: GatewayCatalog
    crypto: Crypto
    channels: dict[str, ChannelAdapter] = field(default_factory=dict)
    # decider (Jev), pipeline override in tests, later search…; loose to avoid cycles
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        settings: Settings | None = None,
        *,
        clock: Clock | None = None,
        backend: ChatBackend | None = None,
        http: httpx.AsyncClient | None = None,
        database_url: str | None = None,
        llm_retry_delay_s: float = 1.0,
    ) -> "Services":
        settings = settings or get_settings()
        clock = clock or SystemClock()
        engine = make_engine(settings, database_url)
        sm = make_sessionmaker(engine)
        http = http or httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
        backend = backend or make_backend(settings)
        llm = LLMService(sm, backend, clock, retry_delay_s=llm_retry_delay_s)
        crypto = Crypto(settings.secret_key.get_secret_value())
        instagram = InstagramClient(http, settings)
        services = cls(
            settings=settings,
            clock=clock,
            engine=engine,
            sm=sm,
            http=http,
            backend=backend,
            llm=llm,
            catalog=GatewayCatalog(
                http,
                settings.ai_gateway_url,
                settings.ai_gateway_api_key.get_secret_value(),
                prefix=GATEWAY_OPENAI_PREFIX if settings.ai_provider == "openai" else "",
            ),
            crypto=crypto,
            channels={
                ChannelKind.HTTP: HttpChannel(),
                ChannelKind.INSTAGRAM: InstagramChannel(instagram, crypto, clock, settings),
            },
        )
        # Graph API client: account connection, token refresh (channels/instagram)
        services.extra["instagram"] = instagram
        # Jev (AI_PROVIDER=openai: the OpenAI Decisions API in its place) answers route /
        # filter questions; unsure answers and failures go to the LLM role `decide`
        # (docs/04 §5 «Jev»)
        decider = OpenAIDecisionsDecider if settings.ai_provider == "openai" else JevDecider
        services.extra["decider"] = decider(
            http, settings, fallback=LLMDecider(llm), policy=DecisionPolicy()
        )
        # admin sign-in emails; None without SMTP_HOST (dev: MAGIC_LINK_DEV_ECHO)
        services.extra["mailer"] = make_mailer(settings)
        # catalog / knowledge search (stage 5): ES by words, Qdrant by meaning
        services.extra["search"] = make_search_clients(http, settings)
        return services

    def channel_adapter(self, kind: str) -> ChannelAdapter | None:
        return self.channels.get(kind)

    async def close(self) -> None:
        close = getattr(self.backend, "close", None)
        if close is not None:
            await close()
        await self.http.aclose()
        await self.engine.dispose()
