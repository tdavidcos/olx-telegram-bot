"""Telegram bot command & inline-button handlers (modeled after @AlertaAnuntBot)."""

from __future__ import annotations

import asyncio
import html
import logging
import time
import uuid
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
from proxy_manager import ProxyManager, normalize_proxy_input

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


def _cancel_task_keyboard(task_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Anulează", callback_data=f"canceltask:{task_id}")]])


def _cancel_input_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Anulează", callback_data="cancelinput")]])


async def _run_with_slow_notice(
    coro: Any,
    edit_fn: Any,
    label: str,
    trace: FetchTrace,
    timeout_seconds: int,
    slow_after: float = 15.0,
    reply_markup: InlineKeyboardMarkup | None = None,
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
            await edit_fn(diag_text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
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
        ],
        [InlineKeyboardButton("📋 Listă & Rotație (/proxies)", callback_data="poolmenu")],
    ]
    if has_proxy:
        rows.append([InlineKeyboardButton("🚫 Dezactivează proxy (Direct)", callback_data="proxyoff")])
    return InlineKeyboardMarkup(rows)


def _build_proxy_status_text(db: Database, proxy_manager: ProxyManager) -> tuple[str, bool]:
    proxy_url, source = db.get_effective_proxy()
    shown = mask_proxy_url(proxy_url)
    pool_state = proxy_manager.get_state()
    pool_note = ""
    if pool_state.enabled and pool_state.entries:
        pool_note = (
            f"\n• 🔄 <b>Rotație activă:</b> <b>{len(pool_state.entries)}</b> proxy-uri "
            "(lista /proxies are prioritate!)\n"
        )
    elif pool_state.entries:
        pool_note = f"\n• 📋 Listă /proxies: {len(pool_state.entries)} salvate (rotație OFF)\n"

    text = (
        "🌐 <b>Configurare Proxy OLX</b>\n\n"
        f"• Proxy unic: <code>{html.escape(shown)}</code>\n"
        f"• Sursă: <i>{html.escape(source)}</i>"
        f"{pool_note}\n"
        "<b>Formate suportate:</b>\n"
        "• <code>ip:port</code> sau <code>http://ip:port</code>\n"
        "• <code>https://ip:port</code> (proxy cu TLS propriu)\n"
        "• <code>socks4://ip:port</code> / <code>socks5://ip:port</code>\n"
        "• Cu autentificare: <code>http://user:pass@ip:port</code>\n\n"
        "<i>Rapid: <code>/proxy ip:port</code>, <code>/proxy off</code> sau <code>/proxies</code></i>"
    )
    return text, bool(proxy_url)


def _build_pool_status_text(proxy_manager: ProxyManager) -> tuple[str, int]:
    st = proxy_manager.get_state()
    now = time.time()
    rot_badge = "🟢 ACTIVĂ" if st.enabled else "⚪ DEZACTIVATĂ"
    lines = [
        "🔄 <b>Listă Proxy-uri & Rotație Automată</b>",
        f"Status rotație: <b>{rot_badge}</b> · Cooldown: <b>{st.cooldown_seconds}s</b> · Auto-curățare: <b>{st.stale_days} zile</b>",
        "",
    ]
    if not st.entries:
        lines.append("<i>Lista este goală. Apasă ➕ Adaugă proxy sau trimite <code>/proxies add ip:port</code>.</i>")
    else:
        for idx, entry in enumerate(st.entries):
            num = idx + 1
            crown = "🏆 " if idx == 0 and entry.status == "ok" else ""
            if entry.is_in_cooldown(now):
                badge = f"⏳ ({entry.cooldown_remaining(now)}s)"
            elif entry.status == "ok":
                badge = "✅"
            elif entry.status == "failed":
                badge = "❌"
            else:
                badge = "⚪"
            masked = html.escape(mask_proxy_url(entry.url))
            metrics: list[str] = []
            if entry.avg_latency_ms > 0:
                metrics.append(f"{entry.avg_latency_ms / 1000:.1f}s")
            total_req = entry.success_count + entry.failure_count
            if total_req > 0:
                metrics.append(f"{entry.success_count}/{total_req}")
            meta_str = f" <i>({' · '.join(metrics)})</i>" if metrics else ""
            lines.append(f"{num}. {crown}{badge} <code>{masked}</code>{meta_str}")
        lines.append("")
        if st.enabled:
            lines.append("<i>Cel mai rapid și stabil proxy urcă automat pe #1 🏆; cele moarte de ≥7 zile se șterg automat.</i>")
        else:
            lines.append("<i>Rotația este oprită — se folosește proxy-ul unic din /proxy (sau conexiune directă).</i>")

    return "\n".join(lines)[:3800], len(st.entries)


def _build_pool_keyboard(proxy_manager: ProxyManager) -> InlineKeyboardMarkup:
    st = proxy_manager.get_state()
    rot_label = "🔄 Rotație: ON" if st.enabled else "🔄 Rotație: OFF"
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("➕ Adaugă proxy", callback_data="pooladd"),
            InlineKeyboardButton(rot_label, callback_data="pooltoggle"),
        ]
    ]
    if st.entries:
        rows.append(
            [
                InlineKeyboardButton("🧪 Testează rotația", callback_data="pooltest"),
                InlineKeyboardButton("🗑 Șterge proxy", callback_data="pooldelmenu"),
            ]
        )
        rows.append([InlineKeyboardButton("🧹 Golește lista", callback_data="poolclearask")])
    rows.append([InlineKeyboardButton("← Înapoi la /proxy", callback_data="proxymenu")])
    return InlineKeyboardMarkup(rows)


def register_handlers(
    app: Application,
    db: Database,
    config: Config,
    proxy_manager: ProxyManager | None = None,
) -> None:
    """Attach all command, text, and inline-callback handlers to the Telegram Application."""
    pm = proxy_manager if proxy_manager is not None else ProxyManager(db)
    active_tasks: dict[str, tuple[int, asyncio.Task[Any]]] = {}

    async def _clear_pending_prompt_button(bot: Any, chat_id: int, pending: dict[str, Any] | None) -> None:
        if not pending:
            return
        msg_id = pending.get("prompt_msg_id")
        if msg_id:
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=int(msg_id), reply_markup=None)
            except TelegramError:
                pass

    async def _run_cancellable(
        chat_id: int,
        task_id: str,
        coro: Any,
    ) -> Any:
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        active_tasks[task_id] = (chat_id, task)
        try:
            return await task
        finally:
            active_tasks.pop(task_id, None)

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
            "/proxies — 🔄 Listă proxy-uri & rotație automată cu failover\n"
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

        prompt = await update.message.reply_text(
            "➕ Trimite un <b>link de căutare de pe OLX.ro</b>.\n\n"
            "Caută pe OLX ce te interesează, aplică filtrele dorite (preț, locație, rază etc.), apoi copiază link-ul.\n\n"
            "<b>Exemplu:</b>\n"
            "<code>https://www.olx.ro/oferte/q-dji-osmo-360/</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=_cancel_input_keyboard(),
            disable_web_page_preview=True,
        )
        context.user_data["pending"] = {"mode": "awaiting_url", "prompt_msg_id": prompt.message_id}

    async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return
        chat_id = update.effective_chat.id
        pending = context.user_data.pop("pending", None)
        await _clear_pending_prompt_button(context.bot, chat_id, pending)
        cancelled_running = 0
        for tid, (t_chat, task) in list(active_tasks.items()):
            if t_chat == chat_id and not task.done():
                task.cancel()
                cancelled_running += 1
        if cancelled_running:
            await update.message.reply_text(f"🛑 Am anulat {cancelled_running} acțiune(i) în desfășurare.")
        else:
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

        task_id = uuid.uuid4().hex[:8]
        cancel_kb = _cancel_task_keyboard(task_id)
        status_msg = await update.message.reply_text(
            f"🔄 Verific {len(items)} filtru(e) active pe OLX...",
            reply_markup=cancel_kb,
        )
        total_sent = 0
        errors = 0
        checked = 0

        async def _check_all() -> None:
            nonlocal total_sent, errors, checked
            for idx, rec in enumerate(items, start=1):
                trace = FetchTrace()
                try:
                    await status_msg.edit_text(
                        f"🔄 Verific ({idx}/{len(items)}): <b>{html.escape(rec.name)}</b>...",
                        parse_mode=ParseMode.HTML,
                        reply_markup=cancel_kb,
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
                            proxy_manager=pm,
                        ),
                        status_msg.edit_text,
                        rec.name,
                        trace,
                        timeout_seconds=config.request_timeout_seconds,
                        reply_markup=cancel_kb,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("Unexpected error during /check for filter #%s", rec.id)
                    sent, err = 0, str(exc)
                checked += 1
                total_sent += sent
                if err:
                    errors += 1
                if idx < len(items):
                    await asyncio.sleep(0.8)

        try:
            await _run_cancellable(chat_id, task_id, _check_all())
        except asyncio.CancelledError:
            await status_msg.edit_text(
                f"🛑 Verificare anulată ({checked}/{len(items)} verificate, <b>{total_sent}</b> notificări trimise).",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return

        summary = f"✅ Verificare finalizată ({len(items)} filtre): <b>{total_sent}</b> notificări noi."
        if errors:
            summary += f" (⚠️ {errors} erori — vezi detalii în /list)"
        await status_msg.edit_text(summary, parse_mode=ParseMode.HTML, reply_markup=None)

    async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        chat_id = update.effective_chat.id
        all_filters = db.list_filters(chat_id=chat_id)
        active_filters = [f for f in all_filters if f.active]
        seen_count = db.count_seen_ads(chat_id=chat_id)
        backend = "PostgreSQL (cloud)" if db.is_postgres else "SQLite (local)"
        pool_st = pm.get_state()
        if pool_st.enabled and pool_st.entries:
            conn_info = f"Rotație activă ({len(pool_st.entries)} proxy-uri)"
        else:
            proxy_url, proxy_src = db.get_effective_proxy()
            conn_info = f"{mask_proxy_url(proxy_url)} ({proxy_src})"

        await update.message.reply_text(
            "📊 <b>Status bot</b>\n\n"
            f"• Filtre totale: <b>{len(all_filters)}</b> ({len(active_filters)} active)\n"
            f"• Anunțuri memorate (istoric prețuri): <b>{seen_count}</b>\n"
            f"• Conexiune OLX: <code>{html.escape(conn_info)}</code>\n"
            f"• Bază de date: <code>{backend}</code>",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        pending = context.user_data.pop("pending", None)
        await _clear_pending_prompt_button(context.bot, update.effective_chat.id, pending)
        args = context.args or []
        if not args:
            text, has_proxy = _build_proxy_status_text(db, pm)
            await update.message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        raw_arg = " ".join(args).strip()
        if raw_arg.lower() in {"off", "none", "clear", "direct", "disable", "reset"}:
            db.set_setting("olx_proxy", "")
            text, has_proxy = _build_proxy_status_text(db, pm)
            await update.message.reply_text(
                "✅ Proxy unic dezactivat — botul se va conecta <b>direct</b> (dacă rotația /proxies e OFF).\n\n" + text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        try:
            validated = normalize_proxy_input(raw_arg)
        except ValueError as exc:
            await update.message.reply_text(f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        db.set_setting("olx_proxy", validated)
        text, has_proxy = _build_proxy_status_text(db, pm)
        await update.message.reply_text(
            f"✅ Proxy salvat: <code>{html.escape(mask_proxy_url(validated))}</code>\n"
            "Se aplică imediat la următorul request (fără restart).\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=_build_proxy_keyboard(has_proxy),
        )

    async def cmd_proxies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not _is_authorized(update, config):
            await _reject_unauthorized(update)
            return

        pending = context.user_data.pop("pending", None)
        await _clear_pending_prompt_button(context.bot, update.effective_chat.id, pending)
        args = context.args or []
        if not args:
            text, _ = _build_pool_status_text(pm)
            await update.message.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        sub = args[0].lower()
        rest = " ".join(args[1:]).strip()
        if sub in {"on", "enable", "start"}:
            pm.set_enabled(True)
            note = "✅ Rotația automată a fost <b>activată</b>."
        elif sub in {"off", "disable", "stop"}:
            pm.set_enabled(False)
            note = "⚪ Rotația automată a fost <b>dezactivată</b>."
        elif sub == "clear":
            pm.clear_proxies()
            note = "🧹 Lista de proxy-uri a fost golită."
        elif sub in {"add", "+"}:
            if not rest:
                await update.message.reply_text(
                    "Folosire: <code>/proxies add ip:port</code> (sau <code>socks5://user:pass@ip:port</code>).",
                    parse_mode=ParseMode.HTML,
                )
                return
            try:
                added, dupes, _ = pm.add_proxies(rest)
            except ValueError as exc:
                await update.message.reply_text(f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return
            note = f"✅ Adăugate: <b>{len(added)}</b>" + (f" (duplicate ignorate: {len(dupes)})" if dupes else "")
        elif sub in {"del", "rm", "remove", "delete"}:
            if not rest.isdigit():
                await update.message.reply_text("Folosire: <code>/proxies del 1</code>", parse_mode=ParseMode.HTML)
                return
            removed, _ = pm.remove_proxy_by_index(int(rest))
            if not removed:
                await update.message.reply_text("⚠️ Număr de proxy invalid.", parse_mode=ParseMode.HTML)
                return
            note = f"🗑 Șters: <code>{html.escape(mask_proxy_url(removed.url))}</code>"
        else:
            try:
                added, dupes, _ = pm.add_proxies(" ".join(args))
                note = f"✅ Adăugate: <b>{len(added)}</b>" + (f" (duplicate: {len(dupes)})" if dupes else "")
            except ValueError as exc:
                await update.message.reply_text(f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return

        text, _ = _build_pool_status_text(pm)
        await update.message.reply_text(
            f"{note}\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=_build_pool_keyboard(pm),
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

        task_id = uuid.uuid4().hex[:8]
        cancel_kb = _cancel_task_keyboard(task_id)
        checking_msg = await update.message.reply_text(
            "🔎 Verific link-ul pe OLX.ro...",
            reply_markup=cancel_kb,
        )
        trace = FetchTrace()
        try:
            result = await _run_cancellable(
                chat_id,
                task_id,
                _run_with_slow_notice(
                    fetch_olx_search(
                        fetch_url,
                        timeout=config.request_timeout_seconds,
                        trace=trace,
                        proxy_manager=pm,
                    ),
                    checking_msg.edit_text,
                    "link-ul OLX",
                    trace,
                    timeout_seconds=config.request_timeout_seconds,
                    reply_markup=cancel_kb,
                ),
            )
        except asyncio.CancelledError:
            await checking_msg.edit_text("🛑 Verificarea link-ului a fost anulată.", reply_markup=None)
            return
        except OlxFetchError as exc:
            await checking_msg.edit_text(
                f"❌ Nu am putut valida link-ul:\n<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return
        except Exception as exc:
            logger.exception("Unexpected error while validating OLX URL %s", fetch_url)
            await checking_msg.edit_text(
                f"❌ Eroare neașteptată la verificarea link-ului:\n<code>{html.escape(str(exc))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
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
            reply_markup=None,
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
            popped = context.user_data.pop("pending", None)
            await _clear_pending_prompt_button(context.bot, update.effective_chat.id, popped)
            await _handle_new_olx_url(update, context, text)
            return

        if pending and pending.get("mode") == "awaiting_proxy_pool_add":
            popped = context.user_data.pop("pending", None)
            await _clear_pending_prompt_button(context.bot, update.effective_chat.id, popped)
            try:
                added, dupes, _ = pm.add_proxies(text)
            except ValueError as exc:
                prompt = await update.message.reply_text(
                    f"⚠️ {html.escape(str(exc))}\n\nTrimite din nou unul sau mai multe proxy-uri (câte unul pe linie):",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_cancel_input_keyboard(),
                )
                context.user_data["pending"] = {"mode": "awaiting_proxy_pool_add", "prompt_msg_id": prompt.message_id}
                return

            note = f"✅ Adăugate: <b>{len(added)}</b>" + (f" (duplicate ignorate: {len(dupes)})" if dupes else "")
            status_text, _ = _build_pool_status_text(pm)
            await update.message.reply_text(
                f"{note}\n\n{status_text}",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        if pending and pending.get("mode") == "awaiting_proxy":
            popped = context.user_data.pop("pending", None)
            await _clear_pending_prompt_button(context.bot, update.effective_chat.id, popped)
            if text.lower() in {"off", "none", "clear", "direct", "disable"}:
                db.set_setting("olx_proxy", "")
                status_text, has_proxy = _build_proxy_status_text(db, pm)
                await update.message.reply_text(
                    "✅ Proxy dezactivat (conexiune directă).\n\n" + status_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_proxy_keyboard(has_proxy),
                )
                return

            try:
                validated = normalize_proxy_input(text)
            except ValueError as exc:
                prompt = await update.message.reply_text(
                    f"⚠️ {html.escape(str(exc))}\n\nTrimite din nou un URL valid:",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_cancel_input_keyboard(),
                )
                context.user_data["pending"] = {"mode": "awaiting_proxy", "prompt_msg_id": prompt.message_id}
                return

            db.set_setting("olx_proxy", validated)
            status_text, has_proxy = _build_proxy_status_text(db, pm)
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
            popped = context.user_data.pop("pending", None)
            await _clear_pending_prompt_button(context.bot, update.effective_chat.id, popped)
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

        if action == "canceltask" and len(parts) >= 2:
            tid = parts[1]
            entry = active_tasks.get(tid)
            if entry and entry[0] == chat_id and not entry[1].done():
                entry[1].cancel()
                await query.answer("🛑 Anulez acțiunea...")
            else:
                await query.answer("Acțiunea s-a terminat deja.")
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except TelegramError:
                    pass
            return

        if action == "cancelinput":
            context.user_data.pop("pending", None)
            await query.answer("❌ Anulat")
            await query.edit_message_text("❌ Operațiune anulată.", reply_markup=None)
            return

        await query.answer()

        if action == "proxymenu":
            context.user_data.pop("pending", None)
            status_text, has_proxy = _build_proxy_status_text(db, pm)
            await query.edit_message_text(
                status_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if action == "proxyset":
            prompt_id = query.message.message_id if query.message else None
            context.user_data["pending"] = {"mode": "awaiting_proxy", "prompt_msg_id": prompt_id}
            await query.edit_message_text(
                "✏️ Trimite noul URL de proxy:\n\n"
                "<b>Exemple:</b>\n"
                "• <code>ip:port</code> sau <code>http://ip:port</code>\n"
                "• <code>https://ip:port</code> (proxy cu TLS propriu)\n"
                "• <code>socks4://ip:port</code>\n"
                "• <code>socks5://user:pass@ip:port</code>\n\n"
                "<i>Trimite <code>off</code> pentru conexiune directă.</i>",
                parse_mode=ParseMode.HTML,
                reply_markup=_cancel_input_keyboard(),
            )
            return

        if action == "proxyoff":
            context.user_data.pop("pending", None)
            db.set_setting("olx_proxy", "")
            status_text, has_proxy = _build_proxy_status_text(db, pm)
            await query.edit_message_text(
                "✅ Proxy unic dezactivat (conexiune directă).\n\n" + status_text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if action == "proxytest":
            proxy_url, _ = db.get_effective_proxy()
            tid = uuid.uuid4().hex[:8]
            cancel_kb = _cancel_task_keyboard(tid)
            test_timeout = max(30, config.request_timeout_seconds)

            async def _on_proxy_progress(idx: int, total: int, cand: str) -> None:
                step = f" ({idx}/{total})" if total > 1 else ""
                try:
                    await query.edit_message_text(
                        f"🧪 Testez conexiunea OLX{step} (timeout {test_timeout}s):\n"
                        f"<code>{html.escape(mask_proxy_url(cand))}</code>...",
                        parse_mode=ParseMode.HTML,
                        reply_markup=cancel_kb,
                    )
                except TelegramError:
                    pass

            await query.edit_message_text(
                f"🧪 Pornesc testul OLX (timeout {test_timeout}s)...",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
            try:
                ok, _, report = await _run_cancellable(
                    chat_id,
                    tid,
                    test_olx_connection(
                        proxy_url=proxy_url,
                        timeout=test_timeout,
                        proxy_manager=pm,
                        test_all_pool=False,
                        on_progress=_on_proxy_progress,
                    ),
                )
            except asyncio.CancelledError:
                status_text, has_proxy = _build_proxy_status_text(db, pm)
                await query.edit_message_text(
                    f"🛑 Test anulat.\n\n{status_text}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_proxy_keyboard(has_proxy),
                )
                return
            badge = "✅" if ok else "❌"
            status_text, has_proxy = _build_proxy_status_text(db, pm)
            await query.edit_message_text(
                f"{badge} <b>Rezultat test:</b>\n<code>{html.escape(report)}</code>\n\n{status_text}"[:4000],
                parse_mode=ParseMode.HTML,
                reply_markup=_build_proxy_keyboard(has_proxy),
            )
            return

        if action == "poolmenu":
            context.user_data.pop("pending", None)
            text, _ = _build_pool_status_text(pm)
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        if action == "pooltoggle":
            st = pm.get_state()
            pm.set_enabled(not st.enabled)
            text, _ = _build_pool_status_text(pm)
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        if action == "pooladd":
            prompt_id = query.message.message_id if query.message else None
            context.user_data["pending"] = {"mode": "awaiting_proxy_pool_add", "prompt_msg_id": prompt_id}
            await query.edit_message_text(
                "➕ Trimite unul sau mai multe proxy-uri (câte unul pe linie sau separate prin virgulă):\n\n"
                "<b>Exemple:</b>\n"
                "<code>1.2.3.4:8080\n"
                "http://5.6.7.8:3128\n"
                "socks5://user:pass@9.10.11.12:1080</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=_cancel_input_keyboard(),
            )
            return

        if action == "pooldelmenu":
            st = pm.get_state()
            if not st.entries:
                text, _ = _build_pool_status_text(pm)
                await query.edit_message_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_pool_keyboard(pm),
                )
                return
            rows = [
                [
                    InlineKeyboardButton(
                        f"🗑 #{i + 1} {mask_proxy_url(e.url)[:45]}",
                        callback_data=f"pooldel:{i + 1}",
                    )
                ]
                for i, e in enumerate(st.entries)
            ]
            rows.append([InlineKeyboardButton("← Înapoi", callback_data="poolmenu")])
            await query.edit_message_text(
                "🗑 Alege proxy-ul pe care vrei să-l ștergi:",
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return

        if action == "pooldel" and len(parts) >= 2 and parts[1].isdigit():
            removed, _ = pm.remove_proxy_by_index(int(parts[1]))
            note = (
                f"🗑 Șters: <code>{html.escape(mask_proxy_url(removed.url))}</code>\n\n"
                if removed
                else ""
            )
            text, _ = _build_pool_status_text(pm)
            await query.edit_message_text(
                f"{note}{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        if action == "poolclearask":
            await query.edit_message_text(
                "🧹 Sigur vrei să golești toată lista de proxy-uri?",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("✅ Da, golește", callback_data="poolclearok"),
                            InlineKeyboardButton("❌ Anulează", callback_data="poolmenu"),
                        ]
                    ]
                ),
            )
            return

        if action == "poolclearok":
            pm.clear_proxies()
            text, _ = _build_pool_status_text(pm)
            await query.edit_message_text(
                f"🧹 Lista a fost golită.\n\n{text}",
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
            )
            return

        if action == "pooltest":
            tid = uuid.uuid4().hex[:8]
            cancel_kb = _cancel_task_keyboard(tid)
            test_timeout = max(30, config.request_timeout_seconds)

            async def _on_pool_progress(idx: int, total: int, cand: str) -> None:
                try:
                    await query.edit_message_text(
                        f"🧪 Testez proxy <b>{idx}/{total}</b> (timeout {test_timeout}s/proxy):\n"
                        f"<code>{html.escape(mask_proxy_url(cand))}</code>...",
                        parse_mode=ParseMode.HTML,
                        reply_markup=cancel_kb,
                    )
                except TelegramError:
                    pass

            await query.edit_message_text(
                f"🧪 Testez pe rând toate proxy-urile din listă (timeout {test_timeout}s/proxy)...",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
            try:
                ok, _, report = await _run_cancellable(
                    chat_id,
                    tid,
                    test_olx_connection(
                        timeout=test_timeout,
                        proxy_manager=pm,
                        test_all_pool=True,
                        on_progress=_on_pool_progress,
                    ),
                )
            except asyncio.CancelledError:
                text, _ = _build_pool_status_text(pm)
                await query.edit_message_text(
                    f"🛑 Test anulat.\n\n{text}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_build_pool_keyboard(pm),
                )
                return
            badge = "✅" if ok else "❌"
            text, _ = _build_pool_status_text(pm)
            await query.edit_message_text(
                f"{badge} <b>Rezultat test listă:</b>\n<code>{html.escape(report)}</code>\n\n{text}"[:4000],
                parse_mode=ParseMode.HTML,
                reply_markup=_build_pool_keyboard(pm),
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
            tid = uuid.uuid4().hex[:8]
            cancel_kb = _cancel_task_keyboard(tid)
            await query.edit_message_text(
                f"🔎 Verific <b>{html.escape(rec.name)}</b> pe OLX...",
                parse_mode=ParseMode.HTML,
                reply_markup=cancel_kb,
            )
            trace = FetchTrace()
            cancelled = False
            try:
                sent, err = await _run_cancellable(
                    chat_id,
                    tid,
                    _run_with_slow_notice(
                        check_filter_once(
                            context.bot,
                            db,
                            rec,
                            timeout=config.request_timeout_seconds,
                            trace=trace,
                            proxy_manager=pm,
                        ),
                        query.edit_message_text,
                        rec.name,
                        trace,
                        timeout_seconds=config.request_timeout_seconds,
                        reply_markup=cancel_kb,
                    ),
                )
            except asyncio.CancelledError:
                cancelled = True
                sent, err = 0, None
            except Exception as exc:
                logger.exception("Unexpected error in button check for filter #%s", rec.id)
                sent, err = 0, f"Eroare internă în etapa [{trace.stage}]: {exc}"

            updated = await asyncio.to_thread(db.get_filter, rec.id) or rec
            if cancelled:
                note = "🛑 Verificare anulată."
            elif err:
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
    app.add_handler(CommandHandler("proxies", cmd_proxies))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
