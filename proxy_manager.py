"""Persistent proxy pool & rotation manager with failover and failure cooldown."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from db import Database
from olx import mask_proxy_url, validate_proxy_url

logger = logging.getLogger(__name__)

SETTINGS_KEY = "proxy_pool"
DEFAULT_COOLDOWN_SECONDS = 60


def normalize_proxy_input(raw: str) -> str:
    """Normalize proxy input, allowing bare 'ip:port' or 'user:pass@ip:port' (defaults to http://)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("URL-ul proxy este gol.")
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    return validate_proxy_url(cleaned)


def parse_proxy_bulk_input(raw_text: str) -> list[str]:
    """Parse one or multiple proxy entries separated by newlines, commas, or spaces."""
    tokens = [t.strip() for t in re.split(r"[\r\n,;]+", raw_text or "") if t.strip()]
    results: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        url = normalize_proxy_input(token)
        if url not in seen:
            seen.add(url)
            results.append(url)
    if not results:
        raise ValueError("Nu am găsit niciun proxy valid în mesaj.")
    return results


@dataclass
class ProxyEntry:
    url: str
    status: str = "unknown"  # "unknown" | "ok" | "failed"
    last_checked_at: float = 0.0
    cooldown_until: float = 0.0
    last_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status": self.status,
            "last_checked_at": self.last_checked_at,
            "cooldown_until": self.cooldown_until,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProxyEntry":
        return cls(
            url=str(data.get("url") or "").strip(),
            status=str(data.get("status") or "unknown"),
            last_checked_at=float(data.get("last_checked_at") or 0.0),
            cooldown_until=float(data.get("cooldown_until") or 0.0),
            last_error=str(data.get("last_error") or ""),
        )

    def is_in_cooldown(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return self.cooldown_until > t

    def cooldown_remaining(self, now: float | None = None) -> int:
        t = time.time() if now is None else now
        return max(0, int(self.cooldown_until - t))


@dataclass
class ProxyPoolState:
    enabled: bool = False
    current_index: int = 0
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    entries: list[ProxyEntry] = field(default_factory=list)


class ProxyManager:
    """Manages a persistent list of proxies with round-robin/failover selection and cooldowns."""

    def __init__(self, db: Database, cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS) -> None:
        self.db = db
        self.default_cooldown_seconds = max(5, int(cooldown_seconds))
        self._lock = threading.RLock()

    def _load(self) -> ProxyPoolState:
        raw = self.db.get_setting(SETTINGS_KEY)
        if not raw:
            return ProxyPoolState(cooldown_seconds=self.default_cooldown_seconds)
        try:
            data = json.loads(raw)
        except Exception:
            return ProxyPoolState(cooldown_seconds=self.default_cooldown_seconds)

        entries: list[ProxyEntry] = []
        for item in data.get("entries") or []:
            if isinstance(item, dict) and item.get("url"):
                entries.append(ProxyEntry.from_dict(item))

        idx = int(data.get("current_index") or 0)
        if entries:
            idx = idx % len(entries)
        else:
            idx = 0

        return ProxyPoolState(
            enabled=bool(data.get("enabled", False)),
            current_index=idx,
            cooldown_seconds=max(5, int(data.get("cooldown_seconds") or self.default_cooldown_seconds)),
            entries=entries,
        )

    def _save(self, state: ProxyPoolState) -> None:
        payload = json.dumps(
            {
                "enabled": state.enabled,
                "current_index": state.current_index,
                "cooldown_seconds": state.cooldown_seconds,
                "entries": [e.to_dict() for e in state.entries],
            },
            ensure_ascii=False,
        )
        self.db.set_setting(SETTINGS_KEY, payload)

    def get_state(self) -> ProxyPoolState:
        with self._lock:
            return self._load()

    def is_rotation_active(self) -> bool:
        with self._lock:
            st = self._load()
            return st.enabled and bool(st.entries)

    def set_enabled(self, enabled: bool) -> ProxyPoolState:
        with self._lock:
            st = self._load()
            st.enabled = bool(enabled)
            self._save(st)
            return st

    def add_proxies(self, raw_text: str) -> tuple[list[str], list[str], ProxyPoolState]:
        """Add one or more proxies. Returns (added_urls, duplicate_urls, updated_state)."""
        urls = parse_proxy_bulk_input(raw_text)
        with self._lock:
            st = self._load()
            existing = {e.url for e in st.entries}
            added: list[str] = []
            duplicates: list[str] = []
            for url in urls:
                if url in existing:
                    duplicates.append(url)
                else:
                    st.entries.append(ProxyEntry(url=url))
                    existing.add(url)
                    added.append(url)
            self._save(st)
            return added, duplicates, st

    def remove_proxy_by_index(self, one_based_index: int) -> tuple[ProxyEntry | None, ProxyPoolState]:
        """Remove a proxy by 1-based index."""
        with self._lock:
            st = self._load()
            idx = one_based_index - 1
            if idx < 0 or idx >= len(st.entries):
                return None, st
            removed = st.entries.pop(idx)
            if not st.entries:
                st.current_index = 0
            elif st.current_index >= len(st.entries):
                st.current_index = 0
            self._save(st)
            return removed, st

    def clear_proxies(self) -> ProxyPoolState:
        with self._lock:
            st = self._load()
            st.entries = []
            st.current_index = 0
            self._save(st)
            return st

    def get_candidate_proxies(self, now: float | None = None) -> tuple[list[str], bool]:
        """Return (ordered_proxy_urls, using_rotation_pool).

        - If rotation is enabled and the pool is non-empty: returns pool URLs ordered from
          `current_index` with ready (non-cooldown) proxies first, followed by cooled-down ones.
        - Otherwise: falls back to single `/proxy` / `OLX_PROXY` (or `[""]` for direct connection).
        """
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            if st.enabled and st.entries:
                n = len(st.entries)
                start = st.current_index % n
                rotated = [st.entries[(start + offset) % n] for offset in range(n)]
                ready = [e.url for e in rotated if not e.is_in_cooldown(t)]
                cooled = [
                    e.url
                    for e in sorted(
                        [e for e in rotated if e.is_in_cooldown(t)],
                        key=lambda x: x.cooldown_until,
                    )
                ]
                return ready + cooled, True

        single_url, _ = self.db.get_effective_proxy()
        return ([single_url] if single_url else [""]), False

    def mark_success(self, proxy_url: str, attempt_index: int = 0) -> None:
        """Record a successful request through `proxy_url` and keep it as the sticky active index."""
        if not proxy_url:
            return
        now = time.time()
        with self._lock:
            st = self._load()
            for idx, entry in enumerate(st.entries):
                if entry.url == proxy_url:
                    entry.status = "ok"
                    entry.last_checked_at = now
                    entry.cooldown_until = 0.0
                    entry.last_error = ""
                    st.current_index = idx
                    self._save(st)
                    if attempt_index > 0:
                        logger.info(
                            "Proxy failover succeeded via #%d (%s) after %d failed attempt(s).",
                            idx + 1,
                            mask_proxy_url(proxy_url),
                            attempt_index,
                        )
                    return

    def mark_failure(self, proxy_url: str, error_msg: str) -> None:
        """Record a failed request through `proxy_url`, put it on cooldown, and advance index."""
        if not proxy_url:
            return
        now = time.time()
        with self._lock:
            st = self._load()
            n = len(st.entries)
            for idx, entry in enumerate(st.entries):
                if entry.url == proxy_url:
                    entry.status = "failed"
                    entry.last_checked_at = now
                    entry.cooldown_until = now + st.cooldown_seconds
                    entry.last_error = (error_msg or "")[:200]
                    if n > 0:
                        st.current_index = (idx + 1) % n
                    self._save(st)
                    logger.warning(
                        "Proxy #%d (%s) failed (%s); cooldown %ds.",
                        idx + 1,
                        mask_proxy_url(proxy_url),
                        entry.last_error,
                        st.cooldown_seconds,
                    )
                    return
