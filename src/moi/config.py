"""Layered configuration.

Precedence (lowest → highest):
    1. ``config/settings.yaml``        committed defaults
    2. ``config/settings.local.yaml``  gitignored local overrides
    3. ``.env`` / environment          secrets (prefixed ``MOI_``)

Access the singleton via :func:`get_settings`.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# Repository root = two levels up from this file (src/moi/config.py).
ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"


class IBKRSettings(BaseSettings):
    """Interactive Brokers gateway/TWS connection settings."""

    host: str = "127.0.0.1"
    port: int = 7497  # 7497 = TWS paper, 4002 = IB Gateway paper, 7496/4001 = live
    client_id: int = 17
    account: str | None = None  # optional explicit account id (e.g. "DU1234567")
    readonly: bool = True  # Phase 0: never place orders
    # Seconds a blocking request (account summary, positions, bars) may take. ib_async
    # defaults to waiting forever, and a stalled TWS then holds the database forever.
    request_timeout: float = 60.0


class SocialSettings(BaseSettings):
    """Community-sentiment collector (pinned last30days engine) settings."""

    enabled: bool = True
    # Pinned checkout of mvanhorn/last30days-skill (external tool, minutes per ticker).
    engine_dir: Path = Path.home() / ".moi" / "last30days-skill"
    top_n: int = 12  # matches the portfolio top_n so every target name has coverage
    max_tickers: int = 18  # hard cap per collect run
    cadence_days: int = 6  # skip tickers refreshed within this window (nightly stays cheap)
    per_ticker_timeout: int = 420  # seconds before a hung engine run is killed
    # Optional comma-separated source restriction (engine --search), e.g.
    # "reddit,hackernews,stocktwits". Empty = engine default (all available sources).
    sources: str = ""


class DeskSettings(BaseSettings):
    """The weekly desk: an agent that analyses the week and writes the trade plan.

    It runs on the owner's Claude login (no API key). Its plan becomes the approval
    queue after the risk rules and White Swan have cut it; it has no order tools.
    """

    enabled: bool = True
    model: str = "claude-fable-5-2"
    fallback_model: str = "claude-opus-5-5"  # used when the main model is unavailable
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    # Notional spend cap per run (the SDK's estimate); the run stops when it is reached.
    max_budget_usd: float = 25.0
    max_turns: int = 250
    timeout_minutes: int = 120  # the scheduled sitting falls back to the rules after this


class _YamlSource(PydanticBaseSettingsSource):
    """Settings source for the layered YAML files (committed defaults + local overrides)."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._data = _deep_merge(
            _load_yaml(CONFIG_DIR / "settings.yaml"),
            _load_yaml(CONFIG_DIR / "settings.local.yaml"),
        )

    def get_field_value(self, field: Any, field_name: str) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return self._data


class Settings(BaseSettings):
    """Top-level application settings."""

    model_config = SettingsConfigDict(
        env_prefix="MOI_",
        env_nested_delimiter="__",
        # Absolute path: `moi` must find its .env regardless of the caller's cwd
        # (launchd/cron jobs run from $HOME).
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Precedence, highest first: real env vars > .env file > YAML files > defaults.
        return (init_settings, env_settings, dotenv_settings, _YamlSource(settings_cls))

    log_level: str = "INFO"
    log_json: bool = False

    db_path: Path = DATA_DIR / "moi.duckdb"

    ibkr: IBKRSettings = Field(default_factory=IBKRSettings)

    social: SocialSettings = Field(default_factory=SocialSettings)

    desk: DeskSettings = Field(default_factory=DeskSettings)

    # SEC EDGAR requires a contact identity ("Name email") on every request.
    # Set MOI_EDGAR_IDENTITY in .env — collectors refuse to run without it.
    edgar_identity: str | None = None

    # Data-source API keys (secrets — set in .env, never committed).
    quiver_api_key: str | None = None
    unusualwhales_api_key: str | None = None
    fred_api_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    # What goes to Telegram (report/notify.py, report/digest.py).
    daily_digest: bool = True  # one message each morning after the collection
    notify_amounts: bool = False  # include dollar amounts; percentages only when false
    notify_attach_report: bool = False  # also upload the weekly HTML report

    # Price backfill window in years.
    price_history_years: int = 3

    # Execution limits (Phase 4). The executor refuses anything beyond these.
    max_order_usd: float = 8_000.0
    max_daily_usd: float = 30_000.0
    # The executor only trades paper accounts (DU...) unless this is explicitly true.
    allow_live: bool = False
    # Arming rail: when set, live execution additionally requires `moi unlock` (or the
    # dashboard unlock) with this key, opening a timed window. Secret — .env only.
    trading_unlock_key: str | None = None
    trading_unlock_minutes: int = 60
    # Arming (`moi arm`, or the approval page): how long an armed batch of approved
    # orders may be sent unattended before it lapses.
    arm_days: int = 5

    # The weekly sitting: the day the report is built and reviewed (it waits for the
    # broker login), and where the always-on dashboard listens.
    weekly_day: str = "sunday"
    dashboard_port: int = 8501


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a mapping at the top level.")
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Build and cache the settings singleton (YAML files + .env + environment)."""
    return Settings()
