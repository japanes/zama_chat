"""Process settings from env / project-root .env.

Only single external things live here (which AI provider, its URL and key, the Jev model
name, DB URL).
Everything people choose between and change often (LLM models, prices, which model
serves which role) is data in the DB, edited from the admin.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env",),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["dev", "test", "prod"] = "dev"
    log_json: bool = False
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://zama:zama@localhost:5442/zama"
    test_database_url: str = "postgresql+asyncpg://zama:zama@localhost:5442/zama_test"
    db_pool_size: int = 10

    # Where the LLM calls and the decisions go:
    # gateway — Vercel AI Gateway: LLM and embeddings, decisions by Jev (/v1/evaluate);
    # openai — OpenAI directly: LLM and embeddings, decisions by the OpenAI Decisions API
    # (Jev is only on the Gateway). Model names stay in the Gateway form (openai/gpt-…).
    ai_provider: Literal["gateway", "openai"] = "gateway"

    # Vercel AI Gateway (LLM via OpenAI-compatible API + Jev via /v1/evaluate). The model
    # catalog of the admin is the Gateway's in both modes (a public list, no key needed).
    ai_gateway_api_key: SecretStr = SecretStr("")
    ai_gateway_url: str = "https://ai-gateway.vercel.sh/v1"
    jev_model: str = "typesafe-ai/jev"
    # TODO(review): the Gateway catalog marks Jev as zdr="none"; the probe checks
    # whether requests with zeroDataRetention=true are accepted at all.
    jev_zero_data_retention: bool = True
    jev_timeout_s: float = 20.0

    # OpenAI directly (AI_PROVIDER=openai)
    openai_api_key: SecretStr = SecretStr("")
    openai_base_url: str = "https://api.openai.com/v1"
    openai_decisions_model: str = "gpt-6-luna"
    openai_decisions_timeout_s: float = 20.0

    # Fernet key for tokens / secrets stored in the DB
    secret_key: SecretStr = SecretStr("")

    # ready scenarios the admin offers to start a new one from (scenario files)
    scenario_templates_dir: Path = PROJECT_ROOT / "scenarios"

    public_api_url: str = "http://localhost:8090"
    admin_url: str = "http://localhost:3120"

    # Dialog
    lease_seconds: int = 90
    http_lease_wait_seconds: float = 30.0
    history_messages: int = 30
    turn_restart_limit: int = 2

    # Admin auth (stage 3)
    google_client_id: str = ""
    google_client_secret: SecretStr = SecretStr("")
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""
    smtp_from_name: str = "Zama Chat"
    smtp_use_tls: bool = True
    magic_link_dev_echo: bool = False
    session_days: int = 30
    magic_link_minutes: int = 15
    cookie_secure: bool = False

    # Instagram (stage 4): one Meta app for the whole system. For "Instagram API with
    # Instagram Login" these are the Instagram app id / secret from the app dashboard.
    meta_app_id: str = ""
    meta_app_secret: SecretStr = SecretStr("")
    ig_webhook_verify_token: SecretStr = SecretStr("")
    ig_graph_url: str = "https://graph.instagram.com/v23.0"
    ig_oauth_url: str = "https://www.instagram.com/oauth/authorize"
    ig_token_url: str = "https://api.instagram.com/oauth/access_token"
    # TODO(review): the HUMAN_AGENT tag lets an operator answer up to 7 days after the
    # client's last message; Meta gives it only after a separate permission review
    ig_human_agent_tag: bool = False
    ig_timeout_s: float = 20.0
    # echo of an outgoing message is handled this much later, so the mid of our own
    # reply is saved first (the send job writes it after Graph API answers)
    ig_echo_delay_s: float = 5.0

    # Notifications (stage 4)
    telegram_api_url: str = "https://api.telegram.org"

    # Search (stage 5): Elasticsearch — the catalog by words; Qdrant — the catalog and the
    # knowledge base by meaning. Empty URL → that index is off (the bot searches without it).
    elasticsearch_url: str = "http://localhost:9201"
    elasticsearch_user: str = ""
    elasticsearch_password: SecretStr = SecretStr("")
    qdrant_url: str = "http://localhost:6334"
    qdrant_api_key: SecretStr = SecretStr("")
    # index / collection names start with it (one ES / Qdrant for several installs)
    search_index_prefix: str = "zama_"
    search_timeout_s: float = 10.0

    # Receipts (stage 6): the biggest image the bot downloads; private addresses only in
    # tests / local dev (a client must not make the server fetch internal services)
    receipt_max_mb: float = 10.0
    receipt_fetch_private: bool = False

    # Control of lead_gen from its chat (app/leadgen): empty URL → off. One token both ways:
    # zama → lead_gen (/api/control, its CHAT_CONTROL_TOKEN) and lead_gen → zama (/v1/leadgen)
    leadgen_url: str = ""
    leadgen_control_token: SecretStr = SecretStr("")
    leadgen_timeout_s: float = 20.0
    # Voice in that chat: OpenAI's transcription (Whisper) by its own key — revoked without
    # touching the bot, its costs show apart (OPENAI_BASE_URL is shared). Empty key → no voice.
    leadgen_openai_api_key: SecretStr = SecretStr("")
    leadgen_transcribe_model: str = "whisper-1"
    # Its Telegram bot (from @BotFather): empty → off. Telegram posts to PUBLIC_API_URL
    # /v1/leadgen/telegram (https only); the webhook is set when the API starts.
    leadgen_telegram_bot_token: SecretStr = SecretStr("")

    @property
    def is_dev(self) -> bool:
        return self.env != "prod"


@lru_cache
def get_settings() -> Settings:
    return Settings()
