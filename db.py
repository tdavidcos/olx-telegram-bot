"""Unified database layer supporting both local SQLite and cloud PostgreSQL (DATABASE_URL)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

from olx import OlxAd


@dataclass
class FilterRecord:
    id: int
    chat_id: int
    name: str
    original_url: str
    fetch_url: str
    interval_minutes: int
    excluded_words: str
    notify_updates: bool
    ignore_promoted: bool
    only_private: bool
    active: bool
    last_checked_at: float
    last_error: str
    consecutive_errors: int
    created_at: float
    api_url: str = ""


@dataclass
class SeenAdRecord:
    filter_id: int
    ad_id: int
    title: str
    price_value: float | None
    price_currency: str | None
    price_display: str
    initial_price_value: float | None
    initial_price_currency: str | None
    initial_price_display: str
    last_refresh_time: str
    created_time: str
    url: str
    first_seen_at: float
    updated_at: float
    photos: list[str] = field(default_factory=list)


class Database:
    """Stores filters, seen ads (with prices & refresh timestamps), and sent messages."""

    def __init__(self, sqlite_path: str = "olx_bot.db", database_url: str = "") -> None:
        self.database_url = database_url.strip()
        self.sqlite_path = sqlite_path
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))
        self._pg_lock = threading.RLock()
        self._pg_conn: Any = None
        self._init_schema()

    def _open_pg_conn(self) -> Any:
        import psycopg
        from psycopg.rows import dict_row

        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://") :]
        return psycopg.connect(url, row_factory=dict_row, connect_timeout=15)

    def _get_pg_conn(self) -> Any:
        if self._pg_conn is not None and not getattr(self._pg_conn, "closed", True):
            try:
                # Lightweight liveness check only if connection might have gone idle
                return self._pg_conn
            except Exception:
                pass
        self._pg_conn = self._open_pg_conn()
        return self._pg_conn

    def _reset_pg_conn(self) -> None:
        if self._pg_conn is not None:
            try:
                self._pg_conn.close()
            except Exception:
                pass
            self._pg_conn = None

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        if self.is_postgres:
            import psycopg

            with self._pg_lock:
                conn = self._get_pg_conn()
                try:
                    # Verify connection is still alive before handing it out (Neon closes idle sockets)
                    conn.execute("SELECT 1")
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    self._reset_pg_conn()
                    conn = self._get_pg_conn()

                try:
                    yield conn
                    conn.commit()
                except (psycopg.OperationalError, psycopg.InterfaceError):
                    self._reset_pg_conn()
                    raise
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        self._reset_pg_conn()
                    raise
        else:
            conn = sqlite3.connect(self.sqlite_path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_postgres else query

    def _init_schema(self) -> None:
        pk_def = "SERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS filters (
                    id {pk_def},
                    chat_id BIGINT NOT NULL,
                    name TEXT NOT NULL,
                    original_url TEXT NOT NULL,
                    fetch_url TEXT NOT NULL,
                    api_url TEXT NOT NULL DEFAULT '',
                    interval_minutes INTEGER NOT NULL DEFAULT 10,
                    excluded_words TEXT NOT NULL DEFAULT '',
                    notify_updates INTEGER NOT NULL DEFAULT 1,
                    ignore_promoted INTEGER NOT NULL DEFAULT 0,
                    only_private INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    last_checked_at DOUBLE PRECISION NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    consecutive_errors INTEGER NOT NULL DEFAULT 0,
                    created_at DOUBLE PRECISION NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_ads (
                    filter_id INTEGER NOT NULL REFERENCES filters(id) ON DELETE CASCADE,
                    ad_id BIGINT NOT NULL,
                    title TEXT NOT NULL,
                    price_value DOUBLE PRECISION,
                    price_currency TEXT,
                    price_display TEXT NOT NULL,
                    initial_price_value DOUBLE PRECISION,
                    initial_price_currency TEXT,
                    initial_price_display TEXT NOT NULL DEFAULT '',
                    photos_json TEXT NOT NULL DEFAULT '[]',
                    last_refresh_time TEXT NOT NULL DEFAULT '',
                    created_time TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    first_seen_at DOUBLE PRECISION NOT NULL,
                    updated_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (filter_id, ad_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sent_messages (
                    chat_id BIGINT NOT NULL,
                    message_id BIGINT NOT NULL,
                    sent_at DOUBLE PRECISION NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS related_messages (
                    chat_id BIGINT NOT NULL,
                    parent_message_id BIGINT NOT NULL,
                    child_message_id BIGINT NOT NULL,
                    PRIMARY KEY (chat_id, parent_message_id, child_message_id)
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT '',
                    updated_at DOUBLE PRECISION NOT NULL
                )
                """
            )
            self._apply_migrations(cur)
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_filters_chat_id ON filters (chat_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_seen_ads_filter_updated ON seen_ads (filter_id, updated_at)"
            )

    def _apply_migrations(self, cur: Any) -> None:
        """Safely add new columns to existing SQLite or PostgreSQL databases."""
        migrations = [
            ("filters", "only_private", "INTEGER NOT NULL DEFAULT 0"),
            ("filters", "api_url", "TEXT NOT NULL DEFAULT ''"),
            ("seen_ads", "initial_price_value", "DOUBLE PRECISION"),
            ("seen_ads", "initial_price_currency", "TEXT"),
            ("seen_ads", "initial_price_display", "TEXT NOT NULL DEFAULT ''"),
            ("seen_ads", "photos_json", "TEXT NOT NULL DEFAULT '[]'"),
        ]
        if self.is_postgres:
            for table, col, col_def in migrations:
                cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {col_def}")
        else:
            existing_cols: dict[str, set[str]] = {}
            for table, col, col_def in migrations:
                if table not in existing_cols:
                    cur.execute(f"PRAGMA table_info({table})")
                    existing_cols[table] = {str(r["name"]) for r in cur.fetchall()}
                if col not in existing_cols[table]:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")
                    existing_cols[table].add(col)

        # Backfill initial price baseline for pre-existing seen_ads rows
        cur.execute(
            """
            UPDATE seen_ads
            SET initial_price_value = price_value,
                initial_price_currency = price_currency,
                initial_price_display = price_display
            WHERE initial_price_display = '' AND price_display != ''
            """
        )

    @staticmethod
    def _row_to_filter(row: Any) -> FilterRecord:
        d = dict(row)
        return FilterRecord(
            id=int(d["id"]),
            chat_id=int(d["chat_id"]),
            name=str(d["name"]),
            original_url=str(d["original_url"]),
            fetch_url=str(d["fetch_url"]),
            interval_minutes=int(d["interval_minutes"]),
            excluded_words=str(d["excluded_words"] or ""),
            notify_updates=bool(d["notify_updates"]),
            ignore_promoted=bool(d["ignore_promoted"]),
            only_private=bool(d.get("only_private", 0)),
            active=bool(d["active"]),
            last_checked_at=float(d["last_checked_at"] or 0),
            last_error=str(d["last_error"] or ""),
            consecutive_errors=int(d["consecutive_errors"] or 0),
            created_at=float(d["created_at"] or 0),
            api_url=str(d.get("api_url") or ""),
        )

    @staticmethod
    def _row_to_seen_ad(row: Any) -> SeenAdRecord:
        d = dict(row)
        raw_photos = d.get("photos_json") or "[]"
        try:
            photos = json.loads(raw_photos)
            if not isinstance(photos, list):
                photos = []
        except Exception:
            photos = []
        return SeenAdRecord(
            filter_id=int(d["filter_id"]),
            ad_id=int(d["ad_id"]),
            title=str(d["title"]),
            price_value=float(d["price_value"]) if d["price_value"] is not None else None,
            price_currency=str(d["price_currency"]) if d["price_currency"] is not None else None,
            price_display=str(d["price_display"] or ""),
            initial_price_value=(
                float(d["initial_price_value"]) if d.get("initial_price_value") is not None else None
            ),
            initial_price_currency=(
                str(d["initial_price_currency"]) if d.get("initial_price_currency") is not None else None
            ),
            initial_price_display=str(d.get("initial_price_display") or ""),
            last_refresh_time=str(d["last_refresh_time"] or ""),
            created_time=str(d["created_time"] or ""),
            url=str(d["url"] or ""),
            first_seen_at=float(d["first_seen_at"] or 0),
            updated_at=float(d["updated_at"] or 0),
            photos=[str(u) for u in photos if isinstance(u, str)],
        )

    def create_filter(
        self,
        chat_id: int,
        name: str,
        original_url: str,
        fetch_url: str,
        interval_minutes: int = 10,
        excluded_words: str = "",
        api_url: str = "",
    ) -> FilterRecord:
        now = time.time()
        with self._conn() as conn:
            cur = conn.cursor()
            if self.is_postgres:
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO filters
                            (chat_id, name, original_url, fetch_url, api_url, interval_minutes, excluded_words, last_checked_at, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        RETURNING id
                        """
                    ),
                    (chat_id, name, original_url, fetch_url, api_url, interval_minutes, excluded_words, now, now),
                )
                row = cur.fetchone()
                filter_id = int(row["id"])
            else:
                cur.execute(
                    """
                    INSERT INTO filters
                        (chat_id, name, original_url, fetch_url, api_url, interval_minutes, excluded_words, last_checked_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (chat_id, name, original_url, fetch_url, api_url, interval_minutes, excluded_words, now, now),
                )
                filter_id = int(cur.lastrowid)

        rec = self.get_filter(filter_id)
        assert rec is not None
        return rec

    def get_filter(self, filter_id: int) -> FilterRecord | None:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("SELECT * FROM filters WHERE id = ?"), (filter_id,))
            row = cur.fetchone()
            return self._row_to_filter(row) if row else None

    def list_filters(self, chat_id: int | None = None, only_active: bool = False) -> list[FilterRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("chat_id = ?")
            params.append(chat_id)
        if only_active:
            clauses.append("active = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql(f"SELECT * FROM filters {where} ORDER BY id ASC"), tuple(params))
            return [self._row_to_filter(r) for r in cur.fetchall()]

    def update_filter(self, filter_id: int, **fields: Any) -> None:
        allowed = {
            "name",
            "api_url",
            "interval_minutes",
            "excluded_words",
            "notify_updates",
            "ignore_promoted",
            "only_private",
            "active",
            "last_checked_at",
            "last_error",
            "consecutive_errors",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        for bool_key in ("notify_updates", "ignore_promoted", "only_private", "active"):
            if bool_key in updates:
                updates[bool_key] = 1 if updates[bool_key] else 0
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [filter_id]
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql(f"UPDATE filters SET {set_clause} WHERE id = ?"), tuple(values))

    def delete_filter(self, filter_id: int, chat_id: int | None = None) -> bool:
        with self._conn() as conn:
            cur = conn.cursor()
            if chat_id is not None:
                cur.execute(
                    self._sql("DELETE FROM filters WHERE id = ? AND chat_id = ?"),
                    (filter_id, chat_id),
                )
            else:
                cur.execute(self._sql("DELETE FROM filters WHERE id = ?"), (filter_id,))
            return cur.rowcount > 0

    def get_seen_ad(self, filter_id: int, ad_id: int) -> SeenAdRecord | None:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql("SELECT * FROM seen_ads WHERE filter_id = ? AND ad_id = ?"),
                (filter_id, ad_id),
            )
            row = cur.fetchone()
            return self._row_to_seen_ad(row) if row else None

    def get_seen_ads_map(self, filter_id: int) -> dict[int, SeenAdRecord]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("SELECT * FROM seen_ads WHERE filter_id = ?"), (filter_id,))
            return {int(r["ad_id"]): self._row_to_seen_ad(r) for r in cur.fetchall()}

    def upsert_seen_ads(self, filter_id: int, ads: list[OlxAd]) -> None:
        if not ads:
            return
        now = time.time()
        sql = self._sql(
            """
            INSERT INTO seen_ads
                (filter_id, ad_id, title, price_value, price_currency, price_display,
                 initial_price_value, initial_price_currency, initial_price_display,
                 photos_json, last_refresh_time, created_time, url, first_seen_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (filter_id, ad_id) DO UPDATE SET
                title = EXCLUDED.title,
                price_value = EXCLUDED.price_value,
                price_currency = EXCLUDED.price_currency,
                price_display = EXCLUDED.price_display,
                initial_price_value = COALESCE(seen_ads.initial_price_value, EXCLUDED.initial_price_value),
                initial_price_currency = COALESCE(seen_ads.initial_price_currency, EXCLUDED.initial_price_currency),
                initial_price_display = CASE
                    WHEN seen_ads.initial_price_display = '' THEN EXCLUDED.initial_price_display
                    ELSE seen_ads.initial_price_display
                END,
                photos_json = EXCLUDED.photos_json,
                last_refresh_time = EXCLUDED.last_refresh_time,
                created_time = EXCLUDED.created_time,
                url = EXCLUDED.url,
                updated_at = EXCLUDED.updated_at
            """
        )
        rows = [
            (
                filter_id,
                ad.ad_id,
                ad.title,
                ad.price_value,
                ad.price_currency,
                ad.price_display,
                ad.price_value,
                ad.price_currency,
                ad.price_display,
                json.dumps(ad.photos or ([ad.photo_url] if ad.photo_url else [])),
                ad.last_refresh_time,
                ad.created_time,
                ad.url,
                now,
                now,
            )
            for ad in ads
        ]
        with self._conn() as conn:
            cur = conn.cursor()
            cur.executemany(sql, rows)

    def prune_old_seen_ads(self, filter_id: int, keep_max: int = 1500) -> None:
        """Keep the most recent `keep_max` seen ads per filter so DB stays small forever."""
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    DELETE FROM seen_ads
                    WHERE filter_id = ?
                      AND ad_id NOT IN (
                          SELECT ad_id FROM seen_ads
                          WHERE filter_id = ?
                          ORDER BY updated_at DESC
                          LIMIT ?
                      )
                    """
                ),
                (filter_id, filter_id, keep_max),
            )

    def count_seen_ads(self, chat_id: int | None = None) -> int:
        with self._conn() as conn:
            cur = conn.cursor()
            if chat_id is None:
                cur.execute("SELECT COUNT(*) AS cnt FROM seen_ads")
            else:
                cur.execute(
                    self._sql(
                        """
                        SELECT COUNT(*) AS cnt
                        FROM seen_ads s
                        JOIN filters f ON f.id = s.filter_id
                        WHERE f.chat_id = ?
                        """
                    ),
                    (chat_id,),
                )
            row = cur.fetchone()
            return int(row["cnt"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])

    def record_sent_message(self, chat_id: int, message_id: int) -> None:
        now = time.time()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO sent_messages (chat_id, message_id, sent_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (chat_id, message_id) DO NOTHING
                    """
                ),
                (chat_id, message_id, now),
            )

    def pop_recent_sent_messages(self, chat_id: int, max_age_seconds: int = 47 * 3600) -> list[int]:
        cutoff = time.time() - max_age_seconds
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    "SELECT message_id FROM sent_messages WHERE chat_id = ? AND sent_at >= ? ORDER BY message_id DESC"
                ),
                (chat_id, cutoff),
            )
            ids = [int(r["message_id"]) for r in cur.fetchall()]
            cur.execute(self._sql("DELETE FROM sent_messages WHERE chat_id = ?"), (chat_id,))
            return ids

    def link_related_messages(self, chat_id: int, parent_message_id: int, child_message_ids: list[int]) -> None:
        if not child_message_ids:
            return
        with self._conn() as conn:
            cur = conn.cursor()
            cur.executemany(
                self._sql(
                    """
                    INSERT INTO related_messages (chat_id, parent_message_id, child_message_id)
                    VALUES (?, ?, ?)
                    ON CONFLICT (chat_id, parent_message_id, child_message_id) DO NOTHING
                    """
                ),
                [(chat_id, parent_message_id, cid) for cid in child_message_ids],
            )

    def pop_related_messages(self, chat_id: int, parent_message_id: int) -> list[int]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    "SELECT child_message_id FROM related_messages WHERE chat_id = ? AND parent_message_id = ?"
                ),
                (chat_id, parent_message_id),
            )
            ids = [int(r["child_message_id"]) for r in cur.fetchall()]
            cur.execute(
                self._sql("DELETE FROM related_messages WHERE chat_id = ? AND parent_message_id = ?"),
                (chat_id, parent_message_id),
            )
            return ids

    def get_setting(self, key: str) -> str | None:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("SELECT value FROM settings WHERE key = ?"), (key,))
            row = cur.fetchone()
            return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        now = time.time()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (key) DO UPDATE SET
                        value = EXCLUDED.value,
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                (key, value, now),
            )

    def delete_setting(self, key: str) -> None:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(self._sql("DELETE FROM settings WHERE key = ?"), (key,))

    def get_effective_proxy(self) -> tuple[str, str]:
        """Return (proxy_url, source_label). DB setting overrides OLX_PROXY env var."""
        db_val = self.get_setting("olx_proxy")
        if db_val is not None:
            cleaned = db_val.strip()
            return cleaned, ("bot (/proxy)" if cleaned else "direct (/proxy off)")
        env_val = os.getenv("OLX_PROXY", "").strip()
        if env_val:
            return env_val, "env (OLX_PROXY)"
        return "", "direct"
