"""Change detection (new ads, price drops/increases, refreshed ads) and Telegram formatting."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from typing import Literal

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import TelegramError

from db import Database, FilterRecord, SeenAdRecord
from olx import (
    OlxAd,
    OlxFetchError,
    fetch_olx_search,
    matches_excluded_word,
    parse_iso_timestamp,
)

logger = logging.getLogger(__name__)

EventKind = Literal["new", "price_down", "price_up", "price_changed", "refreshed"]


@dataclass
class AdEvent:
    kind: EventKind
    ad: OlxAd
    old_price_display: str | None = None
    old_price_value: float | None = None
    price_diff: float | None = None
    price_diff_pct: float | None = None
    also_refreshed: bool = False


def _norm_price_text(text: str) -> str:
    return " ".join((text or "").lower().split())


def _is_refreshed(old_ts: str, new_ts: str) -> bool:
    if not new_ts or new_ts == old_ts:
        return False
    dt_old = parse_iso_timestamp(old_ts)
    dt_new = parse_iso_timestamp(new_ts)
    if dt_old and dt_new:
        return (dt_new - dt_old).total_seconds() >= 60
    return bool(old_ts and new_ts != old_ts)


def _detect_price_change(old: SeenAdRecord, new: OlxAd) -> tuple[EventKind | None, float | None, float | None]:
    # Case 1: both have numeric prices in the same currency
    if (
        old.price_value is not None
        and new.price_value is not None
        and (old.price_currency or "") == (new.price_currency or "")
    ):
        diff = round(new.price_value - old.price_value, 2)
        if abs(diff) < 0.01:
            return None, None, None
        pct = round((diff / old.price_value) * 100, 1) if old.price_value > 0 else None
        kind: EventKind = "price_down" if diff < 0 else "price_up"
        return kind, diff, pct

    # Case 2: currency changed or text price changed (e.g. "Gratuit" -> "200 lei", EUR -> RON)
    if _norm_price_text(old.price_display) != _norm_price_text(new.price_display):
        return "price_changed", None, None

    return None, None, None


def detect_changes(
    filter_rec: FilterRecord,
    current_ads: list[OlxAd],
    seen_map: dict[int, SeenAdRecord],
) -> tuple[list[AdEvent], list[OlxAd]]:
    """Compare freshly scraped ads against DB history.

    Returns (events_to_notify, ads_to_upsert).
    """
    events: list[AdEvent] = []
    ads_to_upsert: list[OlxAd] = []

    for ad in current_ads:
        if filter_rec.ignore_promoted and ad.is_promoted:
            continue

        # Always store/refresh in seen_ads so later un-excluded words don't trigger old floods
        old = seen_map.get(ad.ad_id)
        ads_to_upsert.append(ad)

        if matches_excluded_word(ad, filter_rec.excluded_words):
            continue

        if old is None:
            events.append(AdEvent(kind="new", ad=ad))
            continue

        price_kind, diff, pct = _detect_price_change(old, ad)
        refreshed = _is_refreshed(old.last_refresh_time, ad.last_refresh_time)

        if price_kind is not None:
            events.append(
                AdEvent(
                    kind=price_kind,
                    ad=ad,
                    old_price_display=old.price_display,
                    old_price_value=old.price_value,
                    price_diff=diff,
                    price_diff_pct=pct,
                    also_refreshed=refreshed,
                )
            )
        elif refreshed and filter_rec.notify_updates:
            events.append(AdEvent(kind="refreshed", ad=ad))

    # Send older discoveries first so the newest listing lands at the bottom of Telegram chat
    events.reverse()
    return events, ads_to_upsert


def _format_money_delta(diff: float, currency: str | None) -> str:
    sign = "+" if diff > 0 else "-"
    abs_val = abs(diff)
    num = f"{int(abs_val):,}".replace(",", " ") if abs_val.is_integer() else f"{abs_val:,.2f}".replace(",", " ")
    sym = "lei" if currency == "RON" else ("€" if currency == "EUR" else (currency or ""))
    return f"{sign}{num} {sym}".strip()


def _format_ro_datetime(iso_ts: str) -> str:
    dt = parse_iso_timestamp(iso_ts)
    if not dt:
        return iso_ts or "—"
    return dt.strftime("%d.%m.%Y %H:%M")


def format_event_message(event: AdEvent, filter_rec: FilterRecord) -> str:
    """Format an HTML Telegram message/caption for a new, price-changed, or refreshed ad."""
    ad = event.ad
    title = html.escape(ad.title)
    location = html.escape(ad.location)
    filter_name = html.escape(filter_rec.name)
    price_now = html.escape(ad.price_display)
    neg_tag = " (negociabil)" if ad.negotiable else ""
    promo_tag = " • ⭐ Promovat" if ad.is_promoted else ""

    if event.kind == "new":
        header = f"🆕 <b>Anunț nou</b>{promo_tag}"
        price_line = f"💰 <b>Preț:</b> {price_now}{neg_tag}"
    elif event.kind == "price_down":
        delta_parts: list[str] = []
        if event.price_diff is not None:
            delta_parts.append(_format_money_delta(event.price_diff, ad.price_currency))
        if event.price_diff_pct is not None:
            delta_parts.append(f"{event.price_diff_pct:+.1f}%")
        delta_str = f" ({' / '.join(delta_parts)})" if delta_parts else ""
        extra = " + reactualizat" if event.also_refreshed else ""
        header = f"📉 <b>Preț scăzut{extra}!</b>{html.escape(delta_str)}"
        old_p = html.escape(event.old_price_display or "—")
        price_line = f"💰 <b>Preț:</b> <s>{old_p}</s> → <b>{price_now}</b>{neg_tag}"
    elif event.kind == "price_up":
        delta_parts = []
        if event.price_diff is not None:
            delta_parts.append(_format_money_delta(event.price_diff, ad.price_currency))
        if event.price_diff_pct is not None:
            delta_parts.append(f"{event.price_diff_pct:+.1f}%")
        delta_str = f" ({' / '.join(delta_parts)})" if delta_parts else ""
        extra = " + reactualizat" if event.also_refreshed else ""
        header = f"📈 <b>Preț crescut{extra}</b>{html.escape(delta_str)}"
        old_p = html.escape(event.old_price_display or "—")
        price_line = f"💰 <b>Preț:</b> <s>{old_p}</s> → <b>{price_now}</b>{neg_tag}"
    elif event.kind == "price_changed":
        extra = " + reactualizat" if event.also_refreshed else ""
        header = f"💱 <b>Preț modificat{extra}</b>"
        old_p = html.escape(event.old_price_display or "—")
        price_line = f"💰 <b>Preț:</b> <s>{old_p}</s> → <b>{price_now}</b>{neg_tag}"
    else:  # refreshed
        header = f"🔄 <b>Anunț reactualizat</b>{promo_tag}"
        price_line = f"💰 <b>Preț:</b> {price_now}{neg_tag} <i>(nemodificat)</i>"

    lines = [
        header,
        "",
        f"<b>{title}</b>",
        price_line,
        f"📍 {location}",
    ]

    if event.kind == "new":
        lines.append(f"🕒 Publicat: {_format_ro_datetime(ad.created_time)}")
    else:
        lines.append(
            f"🕒 Actualizat: {_format_ro_datetime(ad.last_refresh_time)} "
            f"(creat: {_format_ro_datetime(ad.created_time)})"
        )

    lines.append(f"🔍 Filtru: <i>{filter_name}</i>")
    text = "\n".join(lines)
    # Telegram photo caption limit is 1024 characters
    if len(text) > 1000:
        text = text[:997] + "..."
    return text


def format_sample_ads_message(ads: list[OlxAd], limit: int = 5) -> str:
    """Format a compact preview of up to `limit` existing ads (non-promoted first)."""
    if not ads:
        return "ℹ️ Momentan nu există anunțuri pe această căutare — te anunț imediat ce apare primul!"

    non_promoted = [a for a in ads if not a.is_promoted]
    promoted = [a for a in ads if a.is_promoted]
    sample = (non_promoted + promoted)[:limit]

    lines = [f"📋 <b>Exemple din căutare (primele {len(sample)} anunțuri existente):</b>", ""]
    for idx, ad in enumerate(sample, start=1):
        title = html.escape(ad.title[:90] + ("..." if len(ad.title) > 90 else ""))
        url = html.escape(ad.url, quote=True)
        price = html.escape(ad.price_display)
        loc = html.escape(ad.location)
        date_str = _format_ro_datetime(ad.created_time)
        promo = " ⭐" if ad.is_promoted else ""
        lines.append(f'{idx}. <a href="{url}">{title}</a>{promo}')
        lines.append(f"   💰 {price} · 📍 {loc} · 🕒 {date_str}")
        lines.append("")

    text = "\n".join(lines).strip()
    if len(text) > 3900:
        text = text[:3897] + "..."
    return text


async def send_event_notification(
    bot: Bot,
    db: Database,
    filter_rec: FilterRecord,
    event: AdEvent,
) -> None:
    """Send a single ad notification to Telegram (with photo if available)."""
    caption = format_event_message(event, filter_rec)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔗 Deschide anunțul pe OLX", url=event.ad.url)]]
    )

    msg = None
    if event.ad.photo_url:
        try:
            msg = await bot.send_photo(
                chat_id=filter_rec.chat_id,
                photo=event.ad.photo_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except TelegramError as exc:
            logger.debug("send_photo failed for ad %s (%s), falling back to text.", event.ad.ad_id, exc)

    if msg is None:
        msg = await bot.send_message(
            chat_id=filter_rec.chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
            disable_web_page_preview=False,
        )

    db.record_sent_message(filter_rec.chat_id, msg.message_id)


async def check_filter_once(
    bot: Bot,
    db: Database,
    filter_rec: FilterRecord,
    timeout: int = 25,
) -> tuple[int, str | None]:
    """Check one filter against OLX, notify on changes, and update DB.

    Returns (notifications_sent, error_message_or_none).
    """
    now = time.time()
    try:
        result = await fetch_olx_search(filter_rec.fetch_url, timeout=timeout)
    except OlxFetchError as exc:
        err_msg = str(exc)
        new_err_count = filter_rec.consecutive_errors + 1
        db.update_filter(
            filter_rec.id,
            last_checked_at=now,
            last_error=err_msg,
            consecutive_errors=new_err_count,
        )
        logger.warning("Filter #%s (%s) check failed (#%s): %s", filter_rec.id, filter_rec.name, new_err_count, err_msg)
        return 0, err_msg

    seen_map = db.get_seen_ads_map(filter_rec.id)
    events, ads_to_upsert = detect_changes(filter_rec, result.ads, seen_map)

    db.upsert_seen_ads(filter_rec.id, ads_to_upsert)
    db.prune_old_seen_ads(filter_rec.id)
    db.update_filter(
        filter_rec.id,
        last_checked_at=now,
        last_error="",
        consecutive_errors=0,
    )

    sent = 0
    for event in events:
        try:
            await send_event_notification(bot, db, filter_rec, event)
            sent += 1
            if len(events) > 1:
                await asyncio.sleep(0.35)
        except TelegramError as exc:
            logger.error("Failed to send Telegram alert for filter #%s ad %s: %s", filter_rec.id, event.ad.ad_id, exc)

    logger.info(
        "Checked filter #%s (%s): %d ads scraped, %d notifications sent.",
        filter_rec.id,
        filter_rec.name,
        len(result.ads),
        sent,
    )
    return sent, None
