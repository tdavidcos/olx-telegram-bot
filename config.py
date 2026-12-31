"""Configuration loaded from environment variables (and optional .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_int_set(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part:
            try:
                result.add(int(part))
            except ValueError:
                pass
    return result


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_user_ids: set[int] = field(default_factory=set)
    database_url: str = ""
    sqlite_path: str = "olx_bot.db"
    default_interval_minutes: int = 10
    min_interval_minutes: int = 1
    scheduler_tick_seconds: int = 20
    request_timeout_seconds: int = 25
    port: int | None = None
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise RuntimeError(
                "Lipseste TELEGRAM_BOT_TOKEN! Seteaza-l in fisierul .env sau in variabilele de mediu."
            )

        allowed_raw = os.getenv("ALLOWED_USER_IDS") or os.getenv("ALLOWED_USER_ID") or ""
        port_raw = os.getenv("PORT", "").strip()
        port = int(port_raw) if port_raw.isdigit() else None

        db_url = os.getenv("DATABASE_URL", "").strip()
        sqlite_path = os.getenv("SQLITE_PATH", str(Path(__file__).parent / "olx_bot.db")).strip()

        return cls(
            telegram_bot_token=token,
            allowed_user_ids=_parse_int_set(allowed_raw),
            database_url=db_url,
            sqlite_path=sqlite_path,
            default_interval_minutes=max(1, int(os.getenv("DEFAULT_INTERVAL_MINUTES", "10"))),
            min_interval_minutes=max(1, int(os.getenv("MIN_INTERVAL_MINUTES", "1"))),
            scheduler_tick_seconds=max(5, int(os.getenv("SCHEDULER_TICK_SECONDS", "20"))),
            request_timeout_seconds=max(10, int(os.getenv("REQUEST_TIMEOUT_SECONDS", "25"))),
            port=port,
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
