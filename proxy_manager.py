"""Persistent proxy pool & rotation manager with failover, auto-promotion, cooldown, and 7-day cleanup."""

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
DEFAULT_STALE_DAYS = 7


def normalize_proxy_input(raw: str) -> str:
    """Normalize proxy input, allowing bare 'ip:port' or 'user:pass@ip:port' (defaults to http://)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("URL-ul proxy este gol.")
    if "://" not in cleaned:
        cleaned = f"http://{cleaned}"
    return validate_proxy_url(cleaned)


def parse_proxy_bulk_input(raw_text: str) -> list[str]:
    """Parse one or multiple proxy entries separated by newlines, commas, or semicolons."""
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
    added_at: float = field(default_factory=time.time)
    last_checked_at: float = 0.0
    last_success_at: float = 0.0
    cooldown_until: float = 0.0
    last_error: str = ""
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    avg_latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status": self.status,
            "added_at": self.added_at,
            "last_checked_at": self.last_checked_at,
            "last_success_at": self.last_success_at,
            "cooldown_until": self.cooldown_until,
            "last_error": self.last_error,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "consecutive_failures": self.consecutive_failures,
            "avg_latency_ms": round(self.avg_latency_ms, 1),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProxyEntry":
        now = time.time()
        status = str(data.get("status") or "unknown")
        last_checked = float(data.get("last_checked_at") or 0.0)
        added_at = float(data.get("added_at") or last_checked or now)
        last_success = float(data.get("last_success_at") or (last_checked if status == "ok" else 0.0))
        return cls(
            url=str(data.get("url") or "").strip(),
            status=status,
            added_at=added_at,
            last_checked_at=last_checked,
            last_success_at=last_success,
            cooldown_until=float(data.get("cooldown_until") or 0.0),
            last_error=str(data.get("last_error") or ""),
            success_count=int(data.get("success_count") or (1 if status == "ok" else 0)),
            failure_count=int(data.get("failure_count") or (1 if status == "failed" else 0)),
            consecutive_failures=int(data.get("consecutive_failures") or (1 if status == "failed" else 0)),
            avg_latency_ms=float(data.get("avg_latency_ms") or 0.0),
        )

    def is_in_cooldown(self, now: float | None = None) -> bool:
        t = time.time() if now is None else now
        return self.cooldown_until > t

    def cooldown_remaining(self, now: float | None = None) -> int:
        t = time.time() if now is None else now
        return max(0, int(self.cooldown_until - t))

    @property
    def reliability(self) -> float:
        total = self.success_count + self.failure_count
        if total == 0:
            return 0.5
        return self.success_count / total

    def is_stale_dead(self, now: float, stale_days: int = DEFAULT_STALE_DAYS) -> bool:
        """True if this proxy has failed and has not succeeded for >= stale_days."""
        if self.status != "failed" or self.last_checked_at <= 0:
            return False
        cutoff = now - stale_days * 86400
        reference_ts = self.last_success_at if self.last_success_at > 0 else self.added_at
        return reference_ts < cutoff

    def rank_key(self, now: float) -> tuple[int, int, float, float]:
        """Sort key where smaller is better (promoted to primary #1).

        Tier 0: Healthy ('ok', 0 consecutive failures, not in cooldown)
        Tier 1: Untested ('unknown', not in cooldown)
        Tier 2: Failed but cooldown expired (ready to retry)
        Tier 3: Currently in failure cooldown
        """
        if self.status == "ok" and self.consecutive_failures == 0 and not self.is_in_cooldown(now):
            tier = 0
        elif self.status == "unknown" and not self.is_in_cooldown(now):
            tier = 1
        elif not self.is_in_cooldown(now):
            tier = 2
        else:
            tier = 3

        # Within tier: fewer consecutive failures -> higher reliability -> lower latency
        latency = self.avg_latency_ms if self.avg_latency_ms > 0 else 999999.0
        return (tier, self.consecutive_failures, -round(self.reliability, 3), latency)


@dataclass
class ProxyPoolState:
    enabled: bool = False
    current_index: int = 0
    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    stale_days: int = DEFAULT_STALE_DAYS
    entries: list[ProxyEntry] = field(default_factory=list)


class ProxyManager:
    """Manages a persistent proxy pool with failover, best-proxy auto-promotion, cooldown, and 7-day cleanup."""

    def __init__(
        self,
        db: Database,
        cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
        stale_days: int = DEFAULT_STALE_DAYS,
    ) -> None:
        self.db = db
        self.default_cooldown_seconds = max(5, int(cooldown_seconds))
        self.default_stale_days = max(1, int(stale_days))
        self._lock = threading.RLock()

    def _load(self) -> ProxyPoolState:
        raw = self.db.get_setting(SETTINGS_KEY)
        if not raw:
            return ProxyPoolState(
                cooldown_seconds=self.default_cooldown_seconds,
                stale_days=self.default_stale_days,
            )
        try:
            data = json.loads(raw)
        except Exception:
            return ProxyPoolState(
                cooldown_seconds=self.default_cooldown_seconds,
                stale_days=self.default_stale_days,
            )

        entries: list[ProxyEntry] = []
        for item in data.get("entries") or []:
            if isinstance(item, dict) and item.get("url"):
                entries.append(ProxyEntry.from_dict(item))

        idx = int(data.get("current_index") or 0)
        idx = (idx % len(entries)) if entries else 0

        return ProxyPoolState(
            enabled=bool(data.get("enabled", False)),
            current_index=idx,
            cooldown_seconds=max(5, int(data.get("cooldown_seconds") or self.default_cooldown_seconds)),
            stale_days=max(1, int(data.get("stale_days") or self.default_stale_days)),
            entries=entries,
        )

    def _save(self, state: ProxyPoolState) -> None:
        payload = json.dumps(
            {
                "enabled": state.enabled,
                "current_index": state.current_index,
                "cooldown_seconds": state.cooldown_seconds,
                "stale_days": state.stale_days,
                "entries": [e.to_dict() for e in state.entries],
            },
            ensure_ascii=False,
        )
        self.db.set_setting(SETTINGS_KEY, payload)

    def _prune_stale_locked(self, st: ProxyPoolState, now: float) -> list[str]:
        removed_urls: list[str] = []
        kept: list[ProxyEntry] = []
        for entry in st.entries:
            if entry.is_stale_dead(now, stale_days=st.stale_days):
                removed_urls.append(entry.url)
                logger.info(
                    "Auto-removed dead proxy %s (no successful response for >= %d days).",
                    mask_proxy_url(entry.url),
                    st.stale_days,
                )
            else:
                kept.append(entry)

        if removed_urls:
            st.entries = kept
            st.current_index = 0
        return removed_urls

    def _promote_best_locked(self, st: ProxyPoolState, now: float) -> str | None:
        """Sort proxies by health + reliability + speed so the best working proxy becomes primary #1."""
        if len(st.entries) <= 1:
            st.current_index = 0
            return None
        old_primary = st.entries[0].url
        st.entries.sort(key=lambda e: e.rank_key(now))
        st.current_index = 0
        new_primary = st.entries[0].url
        if new_primary != old_primary and st.entries[0].status == "ok":
            logger.info(
                "Promoted best-performing proxy to primary #1: %s (avg=%.0fms, reliability=%.0f%%).",
                mask_proxy_url(new_primary),
                st.entries[0].avg_latency_ms,
                st.entries[0].reliability * 100,
            )
            return new_primary
        return None

    def prune_stale_proxies(self, now: float | None = None) -> list[str]:
        """Remove any failed proxies that have not succeeded for >= stale_days. Returns removed URLs."""
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            removed = self._prune_stale_locked(st, t)
            if removed:
                self._save(st)
            return removed

    def get_state(self, now: float | None = None) -> ProxyPoolState:
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            removed = self._prune_stale_locked(st, t)
            if removed:
                self._save(st)
            return st

    def is_rotation_active(self) -> bool:
        st = self.get_state()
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
        now = time.time()
        with self._lock:
            st = self._load()
            existing = {e.url for e in st.entries}
            added: list[str] = []
            duplicates: list[str] = []
            for url in urls:
                if url in existing:
                    duplicates.append(url)
                else:
                    st.entries.append(ProxyEntry(url=url, added_at=now))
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
            if not st.entries or st.current_index >= len(st.entries):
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

        Automatically prunes 7-day dead proxies and orders candidates best-first (with non-cooldown first).
        """
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            if self._prune_stale_locked(st, t):
                self._save(st)

            if st.enabled and st.entries:
                ranked = sorted(st.entries, key=lambda e: e.rank_key(t))
                ready = [e.url for e in ranked if not e.is_in_cooldown(t)]
                cooled = [
                    e.url
                    for e in sorted(
                        [e for e in ranked if e.is_in_cooldown(t)],
                        key=lambda x: x.cooldown_until,
                    )
                ]
                return ready + cooled, True

        single_url, _ = self.db.get_effective_proxy()
        return ([single_url] if single_url else [""]), False

    def mark_success(
        self,
        proxy_url: str,
        attempt_index: int = 0,
        latency_ms: float | None = None,
        now: float | None = None,
    ) -> None:
        """Record a successful request, update EMA latency, and auto-promote the best proxy to #1."""
        if not proxy_url:
            return
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            matched = False
            for idx, entry in enumerate(st.entries):
                if entry.url == proxy_url:
                    matched = True
                    entry.status = "ok"
                    entry.last_checked_at = t
                    entry.last_success_at = t
                    entry.cooldown_until = 0.0
                    entry.last_error = ""
                    entry.success_count += 1
                    entry.consecutive_failures = 0
                    if latency_ms is not None and latency_ms > 0:
                        if entry.avg_latency_ms <= 0:
                            entry.avg_latency_ms = float(latency_ms)
                        else:
                            entry.avg_latency_ms = 0.7 * entry.avg_latency_ms + 0.3 * float(latency_ms)
                    if attempt_index > 0:
                        logger.info(
                            "Proxy failover succeeded via #%d (%s) in %.0fms after %d failed attempt(s).",
                            idx + 1,
                            mask_proxy_url(proxy_url),
                            latency_ms or 0.0,
                            attempt_index,
                        )
                    break

            if matched:
                self._prune_stale_locked(st, t)
                self._promote_best_locked(st, t)
                self._save(st)

    def mark_failure(
        self,
        proxy_url: str,
        error_msg: str,
        now: float | None = None,
    ) -> None:
        """Record a failed request, apply cooldown, auto-prune 7-day dead proxies, and re-rank primary."""
        if not proxy_url:
            return
        t = time.time() if now is None else now
        with self._lock:
            st = self._load()
            matched = False
            for idx, entry in enumerate(st.entries):
                if entry.url == proxy_url:
                    matched = True
                    entry.status = "failed"
                    entry.last_checked_at = t
                    entry.cooldown_until = t + st.cooldown_seconds
                    entry.last_error = (error_msg or "")[:200]
                    entry.failure_count += 1
                    entry.consecutive_failures += 1
                    logger.warning(
                        "Proxy #%d (%s) failed (%s); cooldown %ds (streak=%d).",
                        idx + 1,
                        mask_proxy_url(proxy_url),
                        entry.last_error,
                        st.cooldown_seconds,
                        entry.consecutive_failures,
                    )
                    break

            if matched:
                self._prune_stale_locked(st, t)
                self._promote_best_locked(st, t)
                self._save(st)
