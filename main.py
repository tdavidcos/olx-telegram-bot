"""Main entrypoint: Telegram polling bot + async OLX scheduler + HTTP healthcheck server."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time

from telegram import BotCommand
from telegram.ext import Application

from config import Config
from db import Database
from handlers import register_handlers
from monitor import check_filter_once
from proxy_manager import ProxyManager

logger = logging.getLogger("olx_bot")


async def _start_health_server(port: int, db: Database, started_at: float) -> asyncio.AbstractServer:
    """Minimal HTTP/1.1 health server so Render/Zeabur free Web Services stay happy."""

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=5)
            active_count = len(await asyncio.to_thread(db.list_filters, only_active=True))
            payload = json.dumps(
                {
                    "status": "ok",
                    "uptime_seconds": int(time.time() - started_at),
                    "active_filters": active_count,
                    "database": "postgres" if db.is_postgres else "sqlite",
                }
            ).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(payload)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + payload
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_client, host="0.0.0.0", port=port)
    logger.info("HTTP healthcheck server listening on 0.0.0.0:%d", port)
    return server


async def _scheduler_loop(
    app: Application,
    db: Database,
    config: Config,
    proxy_manager: ProxyManager,
) -> None:
    """Periodically check active filters according to each filter's interval_minutes."""
    logger.info("OLX scheduler started (tick=%ds).", config.scheduler_tick_seconds)
    while True:
        try:
            now = time.time()
            active_filters = await asyncio.to_thread(db.list_filters, only_active=True)
            due_filters = []
            for rec in active_filters:
                # Apply exponential backoff when consecutive errors happen (e.g., temporary 429)
                backoff_minutes = 0
                if rec.consecutive_errors > 0:
                    backoff_minutes = min(60, 2 ** min(rec.consecutive_errors, 6))
                effective_interval = max(rec.interval_minutes, backoff_minutes) * 60
                if now - rec.last_checked_at >= effective_interval:
                    due_filters.append(rec)

            for idx, rec in enumerate(due_filters):
                if idx > 0:
                    # Small random jitter between searches so requests stay polite
                    await asyncio.sleep(random.uniform(2.0, 5.0))
                await check_filter_once(
                    app.bot,
                    db,
                    rec,
                    timeout=config.request_timeout_seconds,
                    proxy_manager=proxy_manager,
                )

        except asyncio.CancelledError:
            logger.info("OLX scheduler stopped.")
            raise
        except Exception as exc:
            logger.exception("Unexpected error in scheduler loop: %s", exc)

        await asyncio.sleep(config.scheduler_tick_seconds)


def main() -> None:
    config = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    db = Database(sqlite_path=config.sqlite_path, database_url=config.database_url)
    proxy_manager = ProxyManager(db)
    logger.info("Database ready (%s).", "PostgreSQL" if db.is_postgres else f"SQLite: {config.sqlite_path}")

    started_at = time.time()
    bg_state: dict[str, object] = {}

    async def post_init(app: Application) -> None:
        await app.bot.set_my_commands(
            [
                BotCommand("list", "Gestionează filtrele salvate"),
                BotCommand("add", "Adaugă un filtru OLX de urmărit"),
                BotCommand("check", "Verifică acum toate filtrele active"),
                BotCommand("proxy", "Configurează sau testează proxy-ul"),
                BotCommand("proxies", "Listă proxy-uri & rotație automată"),
                BotCommand("stats", "Statistici și status bot"),
                BotCommand("clear", "Șterge notificările recente (48h)"),
                BotCommand("help", "Ajutor și instrucțiuni"),
            ]
        )
        if config.port is not None:
            bg_state["health_server"] = await _start_health_server(config.port, db, started_at)
        bg_state["scheduler_task"] = asyncio.create_task(_scheduler_loop(app, db, config, proxy_manager))

    async def post_shutdown(app: Application) -> None:
        task = bg_state.get("scheduler_task")
        if isinstance(task, asyncio.Task):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        server = bg_state.get("health_server")
        if isinstance(server, asyncio.AbstractServer):
            server.close()
            await server.wait_closed()

    async def error_handler(update: object, context: object) -> None:
        err = getattr(context, "error", None)
        logger.warning("Telegram handler error: %s", err)

    app = (
        Application.builder()
        .token(config.telegram_bot_token)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    register_handlers(app, db, config, proxy_manager=proxy_manager)
    app.add_error_handler(error_handler)

    logger.info("Starting Telegram bot polling...")
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
