"""Telegram bot command & inline-button handlers (modeled after @AlertaAnuntBot)."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

from urllib.parse import quote, urlsplit, urlunsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Config
from db import Database, FilterRecord
from monitor import check_filter_once, send_sample_ads
from olx import (
    FetchTrace,
    InvalidOlxUrlError,
    OlxFetchError,
    fetch_olx_search,
    mask_proxy_url,
    normalize_olx_url,
    parse_excluded_words,
    test_olx_connection,
    validate_proxy_url,
)

logger = logging.getLogger(__name__)

FREQUENCY_OPTIONS = [1, 2, 3, 5, 10, 15, 20, 30, 60]

# Per-user pending text input modes stored in context.user_data:
# - {"mode": "awaiting_url"}
# - {"mode": "awaiting_excluded", "filter_id": int, "is_new": bool}


def _is_authorized(update: Update, config: Config) -> bool:
    if not config.allowed_user_ids:
        return True
    user = update.effective_user
    return bool(user and user.id in config.allowed_user_ids)


async def _reject_unauthorized(update: Update) -> None:
    if update.message:
        await update.message.reply_text("🔒 Acesta este un bot personal.")
    elif update.callback_query:
        await update.callback_query.answer("🔒 Acces restricționat.", show_alert=True)


def _format_interval(minutes: int) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def _safe_telegram_url(url: str) -> str:
    """Percent-encode brackets, spaces, and non-ASCII chars so Telegram never rejects an inline URL button."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return "https://www.olx.ro/"
    parts = urlsplit(raw)
    safe_path = quote(parts.path, safe="/:@-._~!$&'()*+,;=%")
    safe_query = quote(parts.query, safe="=&:@-._~!*+,;/%")
    return urlunsplit((parts.scheme, parts.netloc, safe_path, safe_query, ""))


def _build_filter_keyboard(rec: FilterRecord, include_url_button: bool = True) -> InlineKeyboardMarkup:
    status_icon = "🟢" if rec.active else "⏸"
    excl_list = parse_excluded_words(rec.excluded_words)
    excl_label = f"🚫 ({len(excl_list)})" if excl_list else "🚫"
    upd_label = "🔄 Act: DA" if rec.notify_updates else "🔄 Act: NU"
    promo_label = "⭐ Promo: NU" if rec.ignore_promoted else "⭐ Promo: DA"
    priv_label = "👤 Doar Privat: DA" if rec.only_private else "👤 Doar Privat: NU"
    pause_label = "⏸ Pauză" if rec.active else "▶ Pornește"

    rows: list[list[InlineKeyboardButton]] = []
    if include_url_button:
        label = rec.name[:52] + ("…" if len(rec.name) > 52 else "")
        rows.append([InlineKeyboardButton(f"{status_icon} {label} ↗", url=_safe_telegram_url(rec.original_url))])

    rows.extend(
        [
            [
                InlineKeyboardButton(excl_label, callback_data=f"excl:{rec.id}"),
                InlineKeyboardButton(f"⏱ {_format_interval(rec.interval_minutes)}", callback_data=f"freqmenu:{rec.id}"),
                InlineKeyboardButton(upd_label, callback_data=f"togupd:{rec.id}"),
            ],
            [
                InlineKeyboardButton(promo_label, callback_data=f"togpromo:{rec.id}"),
                InlineKeyboardButton(priv_label, callback_data=f"togpriv:{rec.id}"),
            ],
            [
                InlineKeyboardButton("🔎 Verifică", callback_data=f"check:{rec.id}"),
                InlineKeyboardButton(pause_label, callback_data=f"toggle:{rec.id}"),
                InlineKeyboardButton("🗑", callback_data=f"delask:{rec.id}"),
            ],
        ]
    )
    return InlineKeyboardMarkup(rows)


def _build_filter_summary_text(rec: FilterRecord) -> str:
    status = "🟢 Activ" if rec.active else "⏸ În pauză"
    excl_list = parse_excluded_words(rec.excluded_words)
    if not excl_list:
        excl = "niciunul"
    else:
        joined = ", ".join(excl_list)
        if len(joined) > 260:
            excl = joined[:257].rsplit(",", 1)[0] + f"… (+{len(excl_list)} total)"
        else:
            excl = joined
    upd = "DA (preț + reactualizări)" if rec.notify_updates else "DOAR anunțuri noi & modificări preț"
    promo = "Ignorate" if rec.ignore_promoted else "Incluse"
    seller = "Doar persoane fizice" if rec.only_private else "Toți (privat + firme)"
    checked_ago = "niciodată"
    if rec.last_checked_at > 0:
        mins = max(0, int((time.time() - rec.last_checked_at) // 60))
        checked_ago = "acum <1m" if mins == 0 else f"acum {mins}m"

    lines = [
        f"<b>{html.escape(rec.name)}</b>",
        f"Status: {status} · Frecvență: <b>{_format_interval(rec.interval_minutes)}</b> · Ultima verificare: {checked_ago}",
        f"🚫 Cuvinte excluse: <code>{html.escape(excl)}</code>",
        f"🔄 Actualizări: {upd}",
        f"⭐ Promovate: {promo} · 👤 Vânzători: {seller}",
    ]
    if rec.last_error:
        err_short = rec.last_error[:260] + ("…" if len(rec.last_error) > 260 else "")
        lines.append(f"⚠️ Ultima eroare: <i>{html.escape(err_short)}</i>")
    return "\n".join(lines)[:3800]


def _build_freq_keyboard(filter_id: int, current_minutes: int, back_to_card: bool = True) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for mins in FREQUENCY_OPTIONS:
        mark = "✅ " if mins == current_minutes else ""
        row.append(
            InlineKeyboardButton(
                f"{mark}{_format_interval(mins)}",
                callback_data=f"setfreq:{filter_id}:{mins}:{1 if back_to_card else 0}",
            )
        )
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if back_to_card:
        rows.append([InlineKeyboardButton("← Înapoi", callback_data=f"card:{filter_id}")])
    return InlineKeyboardMarkup(rows)


async def _run_with_slow_notice(
    coro: Any,
    edit_fn: Any,
    label: str,
    trace: FetchTrace,
    timeout_seconds: int,
    slow_after: float = 15.0,
) -> Any:
    """Run an async OLX check; if it takes > slow_after seconds, edit status message with live diagnostic."""

    async def _watchdog() -> None:
        await asyncio.sleep(slow_after)
        elapsed = int(trace.elapsed_seconds)
        diag_text = (
            f"⏳ <b>Verificarea durează deja {elapsed}s</b> pentru <b>{html.escape(label)}</b>...\n"
            f"• Etapă curentă: <code>{html.escape(trace.stage)}</code>\n"
            f"• Conexiune: <code>{html.escape(trace.proxy_label)}</code>\n"
            f"• Diagnostic: <i>{html.escape(trace.describe_bottleneck())}</i>\n"
            f"• Timeout maxim automat: {timeout_seconds}s"
        )
        try:
            await edit_fn(diag_text, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass

    watchdog_task = asyncio.create_task(_watchdog())
    try:
        return await coro
    finally:
        watchdog_task.cancel()
        try:
            await watchdog_task
        except asyncio.CancelledError:
            pass


def _build_proxy_keyboard(has_proxy: bool) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("✏️ Schimbă proxy", callback_data="proxyset"),
            InlineKeyboardButton("🧪 Testează", callback_data="proxytest"),
        ]
    ]
    if has_proxy:
        rows.append([InlineKeyboardButton("🚫 Dezactivează proxy (Direct)", callback_data="proxyoff")])
    return InlineKeyboardMarkup(rows)


def _build_proxy_status_text(db: Database) -> tuple[str, bool]:
    proxy_url, source = db.get_effective_proxy()
    shown = mask_proxy_url(proxy_url)
    text = (
        "🌐 <b>Configurare Proxy OLX</b>\n\n"
        f"• Activ: <code>{html.escape(shown)}</code>\n"
        f"• Sursă: <i>{html.escape(source)}</i>\n\n"
        "<b>Formate suportate:</b>\n"
        "• <code>http://ip:port</code> (proxy HTTP / HTTP CONNECT pt. HTTPS)\n"
        "• <code>https://ip:port</code> (proxy cu TLS propriu)\n"
        "• <code>socks4://ip:port</code> / <code>socks5://ip:port</code>\n"
        "• Cu autentificare: <code>http://user:pass@ip:port</code>\n\n"
        "<i>Rapid: <code>/proxy http://ip:port</code> sau <code>/proxy off</code></i>"
    )
    return text, bool(proxy_url)


def register_handlers(app: Application, db: Database, config: Config) -> None:
    """Attach all command, text, and inline-callback handlers to the Telegram Application."""

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        context.user_data.clear()
        user_id = update.effective_user.id if update.effective_user else 0
        lock_hint = ""
        if not config.allowed_user_ids:
            lock_hint = (
                f"\n\n🔐 <b>Sfat securitate:</b> ID-ul tău Telegram este <code>{user_id}</code>. "
                f"Pune <code>ALLOWED_USER_ID={user_id}</code> în variabilele de mediu ca doar tu să poți folosi botul."
            )

        await update.message.reply_text(
            "👋 <b>OLX Alert Bot Personal</b>\n\n"
            "Primești notificări instant când apar:\n"
            "• 🆕 <b>Anunțuri noi</b> pe căutările tale OLX\n"
            "• 📉/📈 <b>Modificări de preț</b> (afișate <s>înainte</s> → <b>după</b> + diferența)\n"
            "• 🔄 <b>Anunțuri reactualizate</b>\n\n"
            "<b>Comenzi:</b>\n"
            "/add — ➕ Adaugă un link de căutare OLX\n"
            "/list — 📝 Gestionează filtrele (frecvență, cuvinte excluse, pauză, ștergere)\n"
            "/check — 🔄 Verifică acum toate filtrele active\n"
            "/proxy — 🌐 Configurează sau testează proxy-ul\n"
            "/stats — 📊 Statistici bot\n"
            "/clear — 🗑 Șterge notificările recente (ultimele 48h)"
            f"{lock_hint}",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        await update.message.reply_text(
            "📖 <b>Cum folosești botul:</b>\n\n"
            "1. Intră pe <b>olx.ro</b> (sau în aplicația OLX), caută produsul dorit și aplică toate filtrele (preț, oraș, rază, categorie).\n"
            "2. Copiază link-ul căutării și trimite-l aici după /add (sau direct ca mesaj!).\n"
            "3. Alege <b>frecvența</b> (ex. 1m, 5m, 10m, 20m) și opțional <b>cuvinte excluse</b> (ex: <code>amanet, defect, husa</code>).\n\n"
            "💡 Poți modifica oricând frecvența, cuvintele excluse sau să pui pe pauză din /list.",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        context.user_data["pending"] = {"mode": "awaiting_url"}
        await update.message.reply_text(
            "➕ Trimite un <b>link de căutare de pe OLX.ro</b>.\n\n"
            "Caută pe OLX ce te interesează, aplică filtrele dorite (preț, locație, rază etc.), apoi copiază link-ul.\n\n"
            "<b>Exemplu:</b>\n"
            "<code>https://www.olx.ro/oferte/q-dji-osmo-360/</code>\n\n"
            "<i>Trimite /cancel pentru a anula.</i>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return
        context.user_data.pop("pending", None)
        await update.message.reply_text("❌ Operațiune anulată.")

    async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        context.user_data.pop("pending", None)
        chat_id = update.effective_chat.id
        items = await asyncio.to_thread(db.list_filters, chat_id=chat_id)
        if not items:
            await update.message.reply_text(
                "Nu ai încă niciun filtru salvat.\nFolosește /add ca să adaugi primul link de căutare OLX!"
            )
            return

        await update.message.reply_text(
            "<b>Legenda:</b> 🟢 Activ · ⏸ Pauză · 🚫 cuvinte excluse · ⏱ frecvență · 🔄 actualizări · 🗑 șterge\n\n"
            f"<b>Filtre salvate ({len(items)}):</b>",
            parse_mode=ParseMode.HTML,
        )

        for idx, rec in enumerate(items):
            if idx > 0:
                await asyncio.sleep(0.12)
            sent_card = False
            for attempt in range(2):
                try:
                    await update.message.reply_text(
                        _build_filter_summary_text(rec),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_build_filter_keyboard(rec, include_url_button=True),
                        disable_web_page_preview=True,
                    )
                    sent_card = True
                    break
                except RetryAfter as exc:
                    await asyncio.sleep(float(exc.retry_after) + 0.5)
                except TimedOut:
                    if attempt == 0:
                        await asyncio.sleep(1.0)
                    else:
                        logger.warning("Timed out sending /list card for filter #%s", rec.id)
                except TelegramError as exc:
                    logger.warning("Failed sending /list card for filter #%s (%s); retrying without URL button.", rec.id, exc)
                    break

            if not sent_card:
                # Guaranteed fallback without inline URL button so no filter is ever hidden from /list
                try:
                    await update.message.reply_text(
                        _build_filter_summary_text(rec),
                        parse_mode=ParseMode.HTML,
                        reply_markup=_build_filter_keyboard(rec, include_url_button=False),
                        disable_web_page_preview=True,
                    )
                except TelegramError as exc:
                    logger.error("Fallback /list card also failed for filter #%s: %s", rec.id, exc)

    async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        chat_id = update.effective_chat.id
        items = db.list_filters(chat_id=chat_id, only_active=True)
        if not items:
            await update.message.reply_text("Nu ai filtre active de verificat. Folosește /add sau /list.")
            return

        status_msg = await update.message.reply_text(f"🔄 Verific {len(items)} filtru(e) active pe OLX...")
        total_sent = 0
        errors = 0
        for idx, rec in enumerate(items, start=1):
            trace = FetchTrace()
            try:
                await status_msg.edit_text(
                    f"🔄 Verific ({idx}/{len(items)}): <b>{html.escape(rec.name)}</b>...",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass
            try:
                sent, err = await _run_with_slow_notice(
                    check_filter_once(
                        context.bot,
                        db,
                        rec,
                        timeout=config.request_timeout_seconds,
                        trace=trace,
                    ),
                    status_msg.edit_text,
                    rec.name,
                    trace,
                    timeout_seconds=config.request_timeout_seconds,
                )
            except Exception as exc:
                logger.exception("Unexpected error during /check for filter #%s", rec.id)
                sent, err = 0, str(exc)
            total_sent += sent
            if err:
                errors += 1
            if idx < len(items):
                await asyncio.sleep(0.8)

        summary = f"✅ Verificare finalizată ({len(items)} filtre): <b>{total_sent}</b> notificări noi."
        if errors:
            summary += f" (⚠️ {errors} erori — vezi detalii în /list)"
        await status_msg.edit_text(summary, parse_mode=ParseMode.HTML)

    async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        chat_id = update.effective_chat.id
        all_filters = db.list_filters(chat_id=chat_id)
        active_filters = [f for f in all_filters if f.active]
        seen_count = db.count_seen_ads(chat_id=chat_id)
        backend = "PostgreSQL (cloud)" if db.is_postgres else "SQLite (local)"
        proxy_url, proxy_src = db.get_effective_proxy()

        await update.message.reply_text(
            "📊 <b>Status bot</b>\n\n"
            f"• Filtre totale: <b>{len(all_filters)}</b> ({len(active_filters)} active)\n"
            f"• Anunțuri memorate (istoric prețuri): <b>{seen_count}</b>\n"
            f"• Conexiune OLX: <code>{html.escape(mask_proxy_url(proxy_url))}</code> (<i>{html.escape(proxy_src)}</i>)\n"
            f"• Bază de date: <code>{backend}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        context.user_data.pop("pending", None)
        args = context.args or []
        if not args:
            text, has_proxy = _build_proxy_status_text(db)
            await update.message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        raw_arg = " ".join(args).strip()
        if raw_arg.lower() in {"off", "none", "clear", "direct", "disable", "reset"}:
            db.set_setting("olx_proxy", "")
            text, has_proxy = _build_proxy_status_text(db)
            await update.message.reply_text(
                "✅ Proxy dezactivat — botul se va conecta <b>direct</b> de la următorul request.\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        try:
            validated = validate_proxy_url(raw_arg)
        except ValueError as exc:
            await update.message.reply_text(f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        db.set_setting("olx_proxy", validated)
        text, has_proxy = _build_proxy_status_text(db)
        await update.message.reply_text(
            f"✅ Proxy salvat: <code>{html.escape(mask_proxy_url(validated))}</code>\n"
            "Se aplică imediat la următorul request (fără restart).\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=_build_proxy_keyboard(has_proxy),
        )

    async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        chat_id = update.effective_chat.id
        msg_ids = db.pop_recent_sent_messages(chat_id)
        if not msg_ids:
            await update.message.reply_text("Nu există notificări recente (din ultimele 48h) de șters.")
            return

        deleted = 0
        for mid in msg_ids:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=mid)
                deleted += 1
            except TelegramError:
                pass
        await update.message.reply_text(f"🗑 Am șters <b>{deleted}</b> notificări recente.", parse_mode=ParseMode.HTML)

    async def _handle_new_olx_url(update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str) -> None:
        chat_id = update.effective_chat.id
        try:
            original_url, fetch_url = normalize_olx_url(raw_text)
        except InvalidOlxUrlError as exc:
            await update.message.reply_text(f"⚠️ {exc}", parse_mode=ParseMode.HTML)
            return

        checking_msg = await update.message.reply_text("🔎 Verific link-ul pe OLX.ro...")
        proxy_url, _ = await asyncio.to_thread(db.get_effective_proxy)
        trace = FetchTrace(proxy_label=mask_proxy_url(proxy_url))
        try:
            result = await _run_with_slow_notice(
                fetch_olx_search(
                    fetch_url,
                    timeout=config.request_timeout_seconds,
                    proxy_url=proxy_url,
                    trace=trace,
                ),
                checking_msg.edit_text,
                "link-ul OLX",
                trace,
                timeout_seconds=config.request_timeout_seconds,
            )
        except OlxFetchError as exc:
            await checking_msg.edit_text(
                f"❌ Nu am putut valida link-ul:\n<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        except Exception as exc:
            logger.exception("Unexpected error while validating OLX URL %s", fetch_url)
            await checking_msg.edit_text(
                f"❌ Eroare neașteptată la verificarea link-ului:\n<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        rec = db.create_filter(
            chat_id=chat_id,
            name=result.suggested_name,
            original_url=original_url,
            fetch_url=fetch_url,
            interval_minutes=config.default_interval_minutes,
            api_url=result.api_url,
        )
        # Seed existing ads so the user is not flooded on first check
        db.upsert_seen_ads(rec.id, result.ads)

        context.user_data["pending"] = {
            "mode": "awaiting_excluded",
            "filter_id": rec.id,
            "is_new": True,
        }

        await checking_msg.edit_text(
            f"✅ <b>{html.escape(rec.name)}</b> — salvat!\n"
            f"Am găsit <b>{result.total_elements}</b> anunțuri (am memorat <b>{len(result.ads)}</b> existente de pe pagina 1).\n"
            "Îți trimit mai jos 4 anunțuri exemplu cu poze și descriere, apoi primești notificări pentru fiecare anunț nou, modificare de preț sau reactualizare.",
            parse_mode=ParseMode.HTML,
        )

        await send_sample_ads(context.bot, db, rec, result.ads, limit=4)

        await update.message.reply_text(
            f"⏱ Alege <b>frecvența de verificare</b> pentru <b>{html.escape(rec.name)}</b> "
            f"(implicit: <b>{_format_interval(rec.interval_minutes)}</b>):",
            parse_mode=ParseMode.HTML,
            reply_markup=_build_freq_keyboard(rec.id, rec.interval_minutes, back_to_card=False),
        )

        await update.message.reply_text(
            "🚫 Opțional: trimite acum <b>cuvinte excluse</b> separate prin virgulă "
            "(ex: <code>amanet, husa, sticla, defect</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⏭ Sari peste (fără cuvinte excluse)", callback_data=f"skipexcl:{rec.id}")]]
            ),
        )

    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        text = (update.message.text or "").strip()
        if not text:
            return

        pending: dict[str, Any] | None = context.user_data.get("pending")

        # Allow pasting an OLX link directly even without typing /add first!
        if (pending and pending.get("mode") == "awaiting_url") or (
            not pending and ("olx.ro/" in text.lower())
        ):
            context.user_data.pop("pending", None)
            await _handle_new_olx_url(update, context, text)
            return

        if pending and pending.get("mode") == "awaiting_proxy":
            context.user_data.pop("pending", None)
            if text.lower() in {"off", "none", "clear", "direct", "disable"}:
                db.set_setting("olx_proxy", "")
                status_text, has_proxy = _build_proxy_status_text(db)
                await update.message.reply_text(
                    "✅ Proxy dezactivat (conexiune directă).\n\n" + status_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_proxy_keyboard(has_proxy),
                )
                return

            try:
                validated = validate_proxy_url(text)
            except ValueError as exc:
                context.user_data["pending"] = {"mode": "awaiting_proxy"}
                await update.message.reply_text(
                    f"⚠️ {html.escape(str(exc))}\n\nTrimite din nou un URL valid sau /cancel.",
                    parse_mode=ParseMode.HTML,
                )
                return

            db.set_setting("olx_proxy", validated)
            status_text, has_proxy = _build_proxy_status_text(db)
            await update.message.reply_text(
                f"✅ Proxy salvat: <code>{html.escape(mask_proxy_url(validated))}</code>\n"
                "Se aplică imediat la următorul request.\n\n" + status_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if pending and pending.get("mode") == "awaiting_excluded":
            filter_id = int(pending["filter_id"])
            rec = db.get_filter(filter_id)
            context.user_data.pop("pending", None)
            if not rec or rec.chat_id != update.effective_chat.id:
                await update.message.reply_text("⚠️ Filtrul nu mai există.")
                return

            words = parse_excluded_words(text)
            csv_val = ", ".join(words)
            db.update_filter(rec.id, excluded_words=csv_val)
            updated = db.get_filter(rec.id)
            assert updated is not None

            await update.message.reply_text(
                f"🚫 Cuvinte excluse salvate pentru <b>{html.escape(updated.name)}</b>:\n"
                f"<code>{html.escape(csv_val) if csv_val else 'niciunul'}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
            )
            return

        await update.message.reply_text(
            "Trimite un link de căutare de pe <b>olx.ro</b> sau folosește /add și /list.",
            parse_mode=ParseMode.HTML,
        )

    async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        query = update.callback_query
        if not query or not query.data:
            return

        chat_id = update.effective_chat.id
        parts = query.data.split(":")
        action = parts[0]

        if action == "delmsg":
            msg = query.message
            if msg:
                # Also delete any opened photo gallery messages linked to this ad card
                child_ids = db.pop_related_messages(chat_id, msg.message_id)
                for cid in child_ids:
                    try:
                        await context.bot.delete_message(chat_id=chat_id, message_id=cid)
                    except TelegramError:
                        pass
                try:
                    await msg.delete()
                    await query.answer("🗑 Șters")
                except TelegramError:
                    await query.answer("Nu am putut șterge mesajul (probabil mai vechi de 48h).", show_alert=True)
            else:
                await query.answer()
            return

        if action == "photos" and len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit():
            f_id, ad_id = int(parts[1]), int(parts[2])
            seen_ad = db.get_seen_ad(f_id, ad_id)
            if not seen_ad or not seen_ad.photos:
                await query.answer("Pozele pentru acest anunț nu mai sunt disponibile.", show_alert=True)
                return

            photo_urls = seen_ad.photos[:8]
            parent_msg = query.message
            reply_to = parent_msg.message_id if parent_msg else None
            sent_ids: list[int] = []

            try:
                if len(photo_urls) >= 2:
                    media = [
                        InputMediaPhoto(
                            media=u,
                            caption=f"🖼 <b>{html.escape(seen_ad.title[:100])}</b> ({len(photo_urls)} poze)",
                            parse_mode=ParseMode.HTML,
                        )
                        if i == 0
                        else InputMediaPhoto(media=u)
                        for i, u in enumerate(photo_urls)
                    ]
                    msgs = await context.bot.send_media_group(
                        chat_id=chat_id,
                        media=media,
                        reply_to_message_id=reply_to,
                    )
                    sent_ids = [m.message_id for m in msgs]
                else:
                    m = await context.bot.send_photo(
                        chat_id=chat_id,
                        photo=photo_urls[0],
                        reply_to_message_id=reply_to,
                    )
                    sent_ids = [m.message_id]
            except TelegramError as exc:
                logger.warning("Failed to send photo gallery for ad %s: %s", ad_id, exc)
                await query.answer("Nu am putut încărca galeria foto de pe OLX.", show_alert=True)
                return

            await query.answer(f"🖼 Am trimis {len(photo_urls)} poze")
            for sid in sent_ids:
                db.record_sent_message(chat_id, sid)
            if reply_to and sent_ids:
                db.link_related_messages(chat_id, reply_to, sent_ids)

            # Remove the "Vezi pozele" button from the card so it isn't clicked twice
            if parent_msg:
                try:
                    await parent_msg.edit_reply_markup(
                        reply_markup=InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton("🔗 Deschide anunțul", url=seen_ad.url),
                                    InlineKeyboardButton("🗑 Șterge", callback_data="delmsg"),
                                ]
                            ]
                        )
                    )
                except TelegramError:
                    pass
            return

        await query.answer()

        if action == "proxyset":
            context.user_data["pending"] = {"mode": "awaiting_proxy"}
            await query.edit_message_text(
                "✏️ Trimite noul URL de proxy:\n\n"
                "<b>Exemple:</b>\n"
                "• <code>http://ip:port</code> (proxy HTTP / CONNECT pentru HTTPS)\n"
                "• <code>https://ip:port</code> (proxy cu TLS propriu)\n"
                "• <code>socks4://ip:port</code>\n"
                "• <code>socks5://user:pass@ip:port</code>\n\n"
                "<i>Trimite <code>off</code> pentru conexiune directă sau /cancel pentru anulare.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "proxyoff":
            context.user_data.pop("pending", None)
            db.set_setting("olx_proxy", "")
            status_text, has_proxy = _build_proxy_status_text(db)
            await query.edit_message_text(
                "✅ Proxy dezactivat (conexiune directă).\n\n" + status_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if action == "proxytest":
            proxy_url, _ = db.get_effective_proxy()
            await query.edit_message_text(
                f"🧪 Testez conexiunea către OLX.ro prin <code>{html.escape(mask_proxy_url(proxy_url))}</code>...",
                parse_mode=ParseMode.HTML,
            )
            ok, _, _, detail = await test_olx_connection(
                proxy_url=proxy_url,
                timeout=min(15, config.request_timeout_seconds),
            )
            badge = "✅" if ok else "❌"
            status_text, has_proxy = _build_proxy_status_text(db)
            await query.edit_message_text(
                f"{badge} <b>Rezultat test:</b> <code>{html.escape(detail)}</code>\n\n{status_text}",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if action == "skipexcl":
            context.user_data.pop("pending", None)
            await query.edit_message_text("✅ Gata! Filtrul este activ și rulează în fundal. Folosește /list pentru gestionare.")
            return

        if len(parts) < 2 or not parts[1].isdigit():
            return
        filter_id = int(parts[1])
        rec = db.get_filter(filter_id)
        if not rec or rec.chat_id != chat_id:
            await query.edit_message_text("⚠️ Filtrul nu mai există.")
            return

        if action == "card":
            await query.edit_message_text(
                _build_filter_summary_text(rec),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(rec),
                disable_web_page_preview=True,
            )

        elif action == "freqmenu":
            await query.edit_message_text(
                f"⏱ Alege frecvența pentru <b>{html.escape(rec.name)}</b>:",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_freq_keyboard(rec.id, rec.interval_minutes, back_to_card=True),
            )

        elif action == "setfreq" and len(parts) >= 4:
            mins = max(config.min_interval_minutes, int(parts[2]))
            back_to_card = parts[3] == "1"
            db.update_filter(rec.id, interval_minutes=mins)
            updated = db.get_filter(rec.id)
            assert updated is not None
            if back_to_card:
                await query.edit_message_text(
                    _build_filter_summary_text(updated),
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_filter_keyboard(updated),
                    disable_web_page_preview=True,
                )
            else:
                await query.edit_message_text(
                    f"⏱ <b>{html.escape(updated.name)}</b> — frecvență setată la <b>{_format_interval(mins)}</b>",
                    parse_mode=ParseMode.HTML,
                )

        elif action == "excl":
            context.user_data["pending"] = {
                "mode": "awaiting_excluded",
                "filter_id": rec.id,
                "is_new": False,
            }
            current = rec.excluded_words.strip() or "niciunul"
            await query.edit_message_text(
                f"🚫 <b>Cuvinte excluse</b> pentru <b>{html.escape(rec.name)}</b>\n"
                f"Actual: <code>{html.escape(current)}</code>\n\n"
                "Trimite noua listă de cuvinte separate prin virgulă (ex: <code>amanet, defect, husa</code>):",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [InlineKeyboardButton("🧹 Șterge toate cuvintele excluse", callback_data=f"clearexcl:{rec.id}")],
                        [InlineKeyboardButton("← Înapoi", callback_data=f"card:{rec.id}")],
                    ]
                ),
            )

        elif action == "clearexcl":
            context.user_data.pop("pending", None)
            db.update_filter(rec.id, excluded_words="")
            updated = db.get_filter(rec.id)
            assert updated is not None
            await query.edit_message_text(
                _build_filter_summary_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "togupd":
            db.update_filter(rec.id, notify_updates=not rec.notify_updates)
            updated = db.get_filter(rec.id)
            assert updated is not None
            await query.edit_message_text(
                _build_filter_summary_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "togpromo":
            db.update_filter(rec.id, ignore_promoted=not rec.ignore_promoted)
            updated = db.get_filter(rec.id)
            assert updated is not None
            await query.edit_message_text(
                _build_filter_summary_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "togpriv":
            db.update_filter(rec.id, only_private=not rec.only_private)
            updated = db.get_filter(rec.id)
            assert updated is not None
            await query.edit_message_text(
                _build_filter_summary_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "toggle":
            db.update_filter(rec.id, active=not rec.active)
            updated = db.get_filter(rec.id)
            assert updated is not None
            await query.edit_message_text(
                _build_filter_summary_text(updated),
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "check":
            await query.edit_message_text(
                f"🔎 Verific <b>{html.escape(rec.name)}</b> pe OLX...",
                parse_mode=ParseMode.HTML,
            )
            trace = FetchTrace()
            try:
                sent, err = await _run_with_slow_notice(
                    check_filter_once(
                        context.bot,
                        db,
                        rec,
                        timeout=config.request_timeout_seconds,
                        trace=trace,
                    ),
                    query.edit_message_text,
                    rec.name,
                    trace,
                    timeout_seconds=config.request_timeout_seconds,
                )
            except Exception as exc:
                logger.exception("Unexpected error in button check for filter #%s", rec.id)
                sent, err = 0, f"Eroare internă în etapa [{trace.stage}]: {exc}"

            updated = await asyncio.to_thread(db.get_filter, rec.id) or rec
            if err:
                note = f"⚠️ <b>Eroare ({trace.elapsed_seconds:.1f}s):</b> <code>{html.escape(err)}</code>"
            else:
                timings = trace.format_timings()
                timing_str = f" [{timings}]" if timings else ""
                note = f"✅ Verificat în <b>{trace.elapsed_seconds:.1f}s</b> ({sent} notificări noi).{html.escape(timing_str)}"
            await query.edit_message_text(
                f"{note}\n\n{_build_filter_summary_text(updated)}",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_filter_keyboard(updated),
                disable_web_page_preview=True,
            )

        elif action == "delask":
            await query.edit_message_text(
                f"🗑 Sigur vrei să ștergi filtrul <b>{html.escape(rec.name)}</b>?",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("✅ Da, șterge", callback_data=f"delok:{rec.id}"),
                            InlineKeyboardButton("❌ Anulează", callback_data=f"card:{rec.id}"),
                        ]
                    ]
                ),
            )

        elif action == "delok":
            db.delete_filter(rec.id, chat_id=chat_id)
            await query.edit_message_text(
                f"🗑 Filtrul <b>{html.escape(rec.name)}</b> a fost șters.",
                parse_mode=ParseMode.HTML,
            )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("proxy", cmd_proxy))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
