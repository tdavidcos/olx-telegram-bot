"""OLX.ro search URL normalizer, fetcher, HTML state parser, and keyword filter."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx
from httpx_socks import AsyncProxyTransport
from python_socks import ProxyConnectionError, ProxyError, ProxyTimeoutError

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = {"olx.ro", "www.olx.ro", "m.olx.ro"}
HTTP_PROXY_SCHEMES = {"http", "https"}
SOCKS_PROXY_SCHEMES = {"socks4", "socks4a", "socks5", "socks5h"}
ALL_PROXY_SCHEMES = HTTP_PROXY_SCHEMES | SOCKS_PROXY_SCHEMES
PROXY_FAILOVER_STATUSES = {403, 407, 429, 502, 503, 504}
URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MAX_PHOTOS_PER_AD = 8
PHOTO_SIZE_REGEX = re.compile(r";s=(\d+)x(\d+)")
HTML_BR_REGEX = re.compile(r"<\s*(?:br\s*/?|/p|/div)\s*>", re.IGNORECASE)
HTML_TAG_REGEX = re.compile(r"<[^>]+>")

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
    "reason",
    "search_reason",
    "fbclid",
    "gclid",
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ro-RO,ro;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
}


class OlxError(Exception):
    """Base error for OLX operations."""


class InvalidOlxUrlError(OlxError):
    """Raised when a user supplies a URL that is not a valid OLX.ro search link."""


class OlxFetchError(OlxError):
    """Raised when fetching or parsing OLX.ro fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


PRERENDERED_MARKER_REGEX = re.compile(r'window\.__PRERENDERED_STATE__\s*=\s*"')


@dataclass
class OlxAd:
    ad_id: int
    title: str
    url: str
    price_display: str
    price_value: float | None
    price_currency: str | None
    negotiable: bool
    location: str
    created_time: str
    last_refresh_time: str
    is_promoted: bool
    photo_url: str | None
    description: str = ""
    photos: list[str] = field(default_factory=list)
    item_condition: str = ""
    is_business: bool = False
    has_olx_delivery: bool = False


@dataclass
class OlxSearchResult:
    ads: list[OlxAd] = field(default_factory=list)
    total_elements: int = 0
    seo_title: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    suggested_name: str = ""
    api_url: str = ""
    source: str = "html"


def strip_diacritics(text: str) -> str:
    """Normalize Romanian diacritics and lowercase for reliable matching."""
    normalized = unicodedata.normalize("NFKD", text)
    without_marks = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    return without_marks.lower()


def parse_excluded_words(csv_text: str) -> list[str]:
    """Split comma/newline-separated excluded words into a clean unique list."""
    parts = re.split(r"[,;\n]+", csv_text or "")
    cleaned: list[str] = []
    seen: set[str] = set()
    for p in parts:
        w = p.strip()
        key = strip_diacritics(w)
        if w and key not in seen:
            seen.add(key)
            cleaned.append(w)
    return cleaned


def matches_excluded_word(ad: OlxAd, excluded_words_csv: str) -> str | None:
    """Return the first excluded keyword matched in ad title or description, or None."""
    words = parse_excluded_words(excluded_words_csv)
    if not words:
        return None
    haystack = strip_diacritics(f"{ad.title} {ad.description}")
    for word in words:
        needle = strip_diacritics(word)
        if needle and needle in haystack:
            return word
    return None


def extract_first_url(text: str) -> str | None:
    """Extract the first http(s) URL from arbitrary message text."""
    match = URL_REGEX.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,);]")


def normalize_olx_url(raw_input: str) -> tuple[str, str]:
    """Validate an OLX.ro search URL and return (original_clean_url, fetch_url).

    `fetch_url` always forces `search[order]=created_at:desc` so newest listings
    always appear on page 1 regardless of how the user originally sorted them.
    """
    extracted = extract_first_url(raw_input.strip())
    if not extracted:
        raise InvalidOlxUrlError(
            "Nu am găsit niciun link valid în mesaj. Trimite un link de căutare de pe olx.ro."
        )

    parsed = urlparse(extracted)
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise InvalidOlxUrlError(
            "Momentan botul suportă doar link-uri de pe <b>olx.ro</b> (ex: https://www.olx.ro/oferte/q-iphone/)."
        )

    path = parsed.path or "/"
    if "/oferta/" in path.lower():
        raise InvalidOlxUrlError(
            "Acesta pare a fi link-ul unui <b>anunț individual</b>, nu al unei căutări.\n"
            "Caută pe OLX, aplică filtrele dorite și copiază link-ul paginii cu rezultate."
        )

    # Keep query parameters except tracking noise.
    raw_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    clean_pairs = [(k, v) for k, v in raw_pairs if k.lower() not in TRACKING_PARAMS]

    # Percent-encode brackets (%5B / %5D) per RFC 3986 so Telegram inline URL buttons never reject them.
    original_query = urlencode(clean_pairs, safe=":")
    original_url = urlunparse(("https", "www.olx.ro", path, "", original_query, ""))

    # Build fetch_url with newest-first sorting enforced.
    fetch_pairs = [(k, v) for k, v in clean_pairs if k != "search[order]"]
    fetch_pairs.append(("search[order]", "created_at:desc"))
    fetch_query = urlencode(fetch_pairs, safe=":")
    fetch_url = urlunparse(("https", "www.olx.ro", path, "", fetch_query, ""))

    return original_url, fetch_url


def build_filter_name(url: str, params: dict[str, Any], seo_title: str) -> str:
    """Create a concise readable filter title like '"Subwoofer" • harsova (+75km)'."""
    parsed = urlparse(url)
    segments = [unquote(s) for s in parsed.path.split("/") if s]

    query = str(params.get("query") or "").strip()
    if not query:
        for seg in segments:
            if seg.startswith("q-"):
                query = seg[2:].replace("-", " ").strip()
                break

    # Try to find a location or category slug from path segments
    non_query_segments = [s for s in segments if not s.startswith("q-") and s.lower() not in {"oferte", "d"}]
    location_or_cat = ""
    if non_query_segments:
        # Clean trailing numeric city ID like harsova_76559 -> Harsova
        last_seg = re.sub(r"_\d+$", "", non_query_segments[-1])
        location_or_cat = last_seg.replace("-", " ").strip().title()

    dist = params.get("distance")
    dist_suffix = f" (+{dist}km)" if dist and str(dist) != "0" else ""

    if query and location_or_cat:
        name = f'"{query}" • {location_or_cat}{dist_suffix}'
    elif query:
        name = f'"{query}"{dist_suffix}'
    elif location_or_cat:
        name = f"{location_or_cat}{dist_suffix}"
    elif seo_title:
        cleaned = re.split(r"\s*[-|'•]\s*(?:OLX|Anunturi|Anunțuri)", seo_title, maxsplit=1)[0].strip()
        name = cleaned[:60] or "Căutare OLX"
    else:
        name = "Căutare OLX"

    return name[:75]


def _parse_price(raw_price: dict[str, Any] | None) -> tuple[str, float | None, str | None, bool]:
    if not isinstance(raw_price, dict):
        return "Nespecificat", None, None, False

    display = str(raw_price.get("displayValue") or "").strip()
    regular = raw_price.get("regularPrice")

    value: float | None = None
    currency: str | None = None
    negotiable = False

    if isinstance(regular, dict):
        raw_val = regular.get("value")
        if raw_val is not None:
            try:
                value = float(raw_val)
            except (TypeError, ValueError):
                value = None
        currency = regular.get("currencyCode") or regular.get("currencySymbol")
        negotiable = bool(regular.get("negotiable", False))

    if not display:
        if raw_price.get("free"):
            display = "Gratuit"
        elif raw_price.get("exchange"):
            display = "Schimb"
        elif value is not None:
            sym = "lei" if currency == "RON" else (currency or "")
            display = f"{value:g} {sym}".strip()
        else:
            display = "Nespecificat"

    return display, value, str(currency) if currency else None, negotiable


def clean_description_snippet(raw_desc: str, max_chars: int = 240) -> str:
    """Strip OLX HTML tags (<br /> etc.), normalize whitespace, and truncate cleanly."""
    if not raw_desc:
        return ""
    text = HTML_BR_REGEX.sub(" ", raw_desc)
    text = HTML_TAG_REGEX.sub("", text)
    text = html_lib.unescape(text)
    text = " ".join(text.split()).strip()
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    if len(cut) < max_chars // 2:
        cut = text[: max_chars - 1].rstrip()
    return f"{cut}…"


def _optimize_photo_url(url: str) -> str:
    """Ensure OLX CDN image dimensions stay within fast Telegram-friendly limits."""
    def _cap(match: re.Match[str]) -> str:
        w, h = int(match.group(1)), int(match.group(2))
        if max(w, h) > 1600:
            return ";s=1000x700"
        return match.group(0)

    return PHOTO_SIZE_REGEX.sub(_cap, url.strip())


def _extract_photos(raw: dict[str, Any], limit: int = MAX_PHOTOS_PER_AD) -> list[str]:
    """Extract all listing photo URLs (preferring crisp 1000x700 srcset entries)."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(u: str) -> None:
        if not u or not u.startswith("http"):
            return
        opt = _optimize_photo_url(u)
        # Deduplicate by base image ID (before ';s=WxH') so photosSet and photos never duplicate the same photo
        dedup_key = opt.split(";", 1)[0]
        if dedup_key not in seen:
            seen.add(dedup_key)
            urls.append(opt)

    photos_set = raw.get("photosSet")
    if isinstance(photos_set, list) and photos_set:
        for entry in photos_set:
            if not isinstance(entry, str):
                continue
            # Format: "https://.../image;s=389x272 1x,https://.../image;s=1000x700 3x"
            candidates = [part.strip().split()[0] for part in entry.split(",") if part.strip()]
            if candidates:
                _add(candidates[-1])
            if len(urls) >= limit:
                return urls

    raw_photos = raw.get("photos")
    if isinstance(raw_photos, list):
        for item in raw_photos:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict) and item.get("link"):
                _add(str(item["link"]).replace("{width}", "1000").replace("{height}", "700"))
            if len(urls) >= limit:
                break

    return urls


def _parse_ad(raw: dict[str, Any]) -> OlxAd | None:
    ad_id = raw.get("id")
    if ad_id is None:
        return None
    try:
        ad_id_int = int(ad_id)
    except (TypeError, ValueError):
        return None

    title = str(raw.get("title") or "Fără titlu").strip()
    url = str(raw.get("url") or "").strip()
    if url.startswith("/"):
        url = f"https://www.olx.ro{url}"

    price_display, price_value, price_currency, negotiable = _parse_price(raw.get("price"))

    loc = raw.get("location") or {}
    location = str(
        loc.get("pathName")
        or ", ".join(filter(None, [loc.get("regionName"), loc.get("cityName")]))
        or "România"
    ).strip()

    photo_urls = _extract_photos(raw)

    item_condition = str(raw.get("itemCondition") or "").strip()
    if not item_condition:
        for p in raw.get("params") or []:
            if isinstance(p, dict) and p.get("key") == "state" and p.get("value"):
                item_condition = str(p["value"]).strip()
                break

    is_business = bool(raw.get("isBusiness", False))
    delivery_rock_active = bool(((raw.get("delivery") or {}).get("rock") or {}).get("active", False))
    has_olx_delivery = bool(raw.get("payAndShip")) or delivery_rock_active

    return OlxAd(
        ad_id=ad_id_int,
        title=title,
        url=url,
        price_display=price_display,
        price_value=price_value,
        price_currency=price_currency,
        negotiable=negotiable,
        location=location,
        created_time=str(raw.get("createdTime") or ""),
        last_refresh_time=str(raw.get("lastRefreshTime") or ""),
        is_promoted=bool(raw.get("isPromoted") or (raw.get("promotion") or {}).get("top_ad")),
        photo_url=photo_urls[0] if photo_urls else None,
        description=str(raw.get("description") or ""),
        photos=photo_urls,
        item_condition=item_condition,
        is_business=is_business,
        has_olx_delivery=has_olx_delivery,
    )


def build_offers_api_url(params: dict[str, Any]) -> str:
    """Build a lightweight https://www.olx.ro/api/v1/offers?... URL from resolved OLX search params."""
    if not params:
        return ""
    api_params: list[tuple[str, str]] = []
    # Always start at page 1, newest-first, up to 40 offers
    merged = dict(params)
    merged["offset"] = 0
    merged["limit"] = 40
    merged["sort_by"] = "created_at:desc"
    for k, v in merged.items():
        if v is None or v == "":
            continue
        if isinstance(v, list):
            for idx, item in enumerate(v):
                api_params.append((f"{k}[{idx}]", str(item)))
        elif isinstance(v, bool):
            api_params.append((k, "true" if v else "false"))
        else:
            api_params.append((k, str(v)))
    return f"https://www.olx.ro/api/v1/offers?{urlencode(api_params, safe=':')}"


def derive_offers_api_url(olx_url: str) -> str:
    """Best-effort conversion of a simple OLX search URL into /api/v1/offers?... when resolved params aren't cached."""
    parsed = urlparse(olx_url)
    segments = [unquote(s) for s in parsed.path.split("/") if s]
    params: dict[str, Any] = {"offset": 0, "limit": 40, "sort_by": "created_at:desc"}

    for seg in segments:
        if seg.startswith("q-"):
            params["query"] = seg[2:].replace("-", " ").strip()
        else:
            city_match = re.search(r"_(\d+)$", seg)
            if city_match:
                params["city_id"] = int(city_match.group(1))
            elif seg.lower() not in {"oferte", "d"}:
                # Category slug cannot be mapped to numeric category_id without HTML resolution
                return ""

    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        if k == "search[dist]":
            params["distance"] = v
        elif k == "search[order]":
            continue
        elif k.startswith("search[") and k.endswith("]"):
            inner = k[len("search[") : -1]
            params[inner] = v

    if "query" not in params and "city_id" not in params:
        return ""
    return build_offers_api_url(params)


def _parse_api_offer(raw: dict[str, Any]) -> OlxAd | None:
    """Parse a single offer object from https://www.olx.ro/api/v1/offers JSON."""
    ad_id = raw.get("id")
    if ad_id is None:
        return None
    try:
        ad_id_int = int(ad_id)
    except (TypeError, ValueError):
        return None

    title = str(raw.get("title") or "Fără titlu").strip()
    url = str(raw.get("url") or "").strip()
    if url.startswith("/"):
        url = f"https://www.olx.ro{url}"

    price_display = "Nespecificat"
    price_value: float | None = None
    price_currency: str | None = None
    negotiable = False
    item_condition = ""

    for p in raw.get("params") or []:
        if not isinstance(p, dict):
            continue
        key = str(p.get("key") or "")
        val = p.get("value")
        if key == "price" and isinstance(val, dict):
            price_display = str(val.get("label") or "").strip() or price_display
            if val.get("value") is not None:
                try:
                    price_value = float(val["value"])
                except (TypeError, ValueError):
                    price_value = None
            price_currency = str(val.get("currency") or "") or None
            negotiable = bool(val.get("negotiable", False))
            if not price_display or price_display == "Nespecificat":
                ptype = str(val.get("type") or "").lower()
                if ptype == "free":
                    price_display = "Gratuit"
                elif ptype == "exchange":
                    price_display = "Schimb"
        elif key == "state":
            if isinstance(val, dict) and val.get("label"):
                item_condition = str(val["label"]).strip()
            elif isinstance(val, str):
                item_condition = val.strip()

    loc = raw.get("location") or {}
    city_name = (loc.get("city") or {}).get("name") if isinstance(loc.get("city"), dict) else None
    region_name = (loc.get("region") or {}).get("name") if isinstance(loc.get("region"), dict) else None
    loc_parts = [p for p in [region_name, city_name] if p]
    location = ", ".join(dict.fromkeys(loc_parts)) if loc_parts else "România"

    promo = raw.get("promotion") or {}
    is_promoted = bool(promo.get("top_ad") or promo.get("highlighted"))
    is_business = bool(raw.get("business", False))
    delivery_rock = bool(((raw.get("delivery") or {}).get("rock") or {}).get("active", False))
    safedeal_status = str((raw.get("safedeal") or {}).get("status") or "").lower()
    has_olx_delivery = delivery_rock or safedeal_status == "active"

    photo_urls = _extract_photos(raw)

    return OlxAd(
        ad_id=ad_id_int,
        title=title,
        url=url,
        price_display=price_display,
        price_value=price_value,
        price_currency=price_currency,
        negotiable=negotiable,
        location=location,
        created_time=str(raw.get("created_time") or ""),
        last_refresh_time=str(raw.get("last_refresh_time") or ""),
        is_promoted=is_promoted,
        photo_url=photo_urls[0] if photo_urls else None,
        description=str(raw.get("description") or ""),
        photos=photo_urls,
        item_condition=item_condition,
        is_business=is_business,
        has_olx_delivery=has_olx_delivery,
    )


def parse_offers_api_json(payload: dict[str, Any], source_url: str, api_url: str) -> OlxSearchResult:
    """Parse JSON response from https://www.olx.ro/api/v1/offers."""
    raw_ads = payload.get("data")
    if not isinstance(raw_ads, list):
        raise OlxFetchError("Răspuns JSON OLX invalid (lipsește câmpul 'data').")

    ads: list[OlxAd] = []
    seen_ids: set[int] = set()
    for raw_ad in raw_ads:
        if not isinstance(raw_ad, dict):
            continue
        ad = _parse_api_offer(raw_ad)
        if ad and ad.ad_id not in seen_ids:
            seen_ids.add(ad.ad_id)
            ads.append(ad)

    meta = payload.get("metadata") or {}
    total_elements = int(meta.get("total_elements") or meta.get("visible_total_count") or len(ads))
    parsed_q = dict(parse_qsl(urlparse(api_url).query))
    suggested_name = build_filter_name(source_url, parsed_q, "")

    return OlxSearchResult(
        ads=ads,
        total_elements=total_elements,
        seo_title="",
        params=parsed_q,
        suggested_name=suggested_name,
        api_url=api_url,
        source="json_api",
    )


def parse_prerendered_state(html: str, source_url: str) -> OlxSearchResult:
    """Extract listings and metadata from OLX's embedded __PRERENDERED_STATE__ JSON."""
    match = PRERENDERED_MARKER_REGEX.search(html)
    if not match:
        raise OlxFetchError(
            "Nu am putut citi lista de anunțuri din pagina OLX (posibil link invalid sau protecție temporară)."
        )

    try:
        # __PRERENDERED_STATE__ is a JS/JSON string literal containing JSON.
        # raw_decode starting at the opening quote is C-accelerated and avoids regex backtracking.
        quote_start = match.end() - 1
        json_str, _ = json.JSONDecoder().raw_decode(html, quote_start)
        state = json.loads(json_str)
    except Exception as exc:
        raise OlxFetchError(f"Eroare la decodarea datelor OLX: {exc}") from exc

    listing_root = state.get("listing") or {}
    listing = listing_root.get("listing") or {}
    seo = listing_root.get("seo") or {}
    params = listing.get("params") or {}
    raw_ads = listing.get("ads") or []

    ads: list[OlxAd] = []
    seen_ids: set[int] = set()
    for raw_ad in raw_ads:
        if not isinstance(raw_ad, dict):
            continue
        ad = _parse_ad(raw_ad)
        if ad and ad.ad_id not in seen_ids:
            seen_ids.add(ad.ad_id)
            ads.append(ad)

    seo_title = str(seo.get("title") or "")
    total_elements = int(listing.get("totalElements") or len(ads))
    suggested_name = build_filter_name(source_url, params, seo_title)
    api_url = build_offers_api_url(params)

    return OlxSearchResult(
        ads=ads,
        total_elements=total_elements,
        seo_title=seo_title,
        params=params,
        suggested_name=suggested_name,
        api_url=api_url,
        source="html",
    )


def parse_iso_timestamp(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def validate_proxy_url(raw: str) -> str:
    """Validate and normalize a proxy URL (http, https, socks4, socks4a, socks5, socks5h)."""
    url = (raw or "").strip()
    if not url:
        raise ValueError("URL-ul proxy este gol.")

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALL_PROXY_SCHEMES:
        raise ValueError(
            f"Schemă proxy nesuportată: '{scheme or 'lipsă'}'. "
            "Folosește una dintre: http://, https://, socks4://, socks5:// (ex: http://ip:port sau socks5://ip:port)."
        )
    if not parsed.hostname:
        raise ValueError("Proxy-ul trebuie să conțină un host/IP valid (ex: http://1.2.3.4:8080).")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Portul proxy-ului este invalid (trebuie să fie un număr între 1 și 65535).") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Portul proxy-ului trebuie să fie între 1 și 65535.")

    return url


def mask_proxy_url(proxy_url: str) -> str:
    """Hide password in proxy URLs before displaying in Telegram or logs."""
    if not proxy_url:
        return "Direct (fără proxy)"
    parsed = urlparse(proxy_url)
    if parsed.password is None:
        return proxy_url
    user = parsed.username or ""
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{user}:***@{host}{port}"


def _build_async_client(timeout: int = 25, proxy_url: str = "") -> httpx.AsyncClient:
    """Build an httpx.AsyncClient using native httpx proxy for HTTP/HTTPS and httpx-socks for SOCKS."""
    cleaned = (proxy_url or "").strip()
    common_kwargs: dict[str, Any] = {
        "headers": DEFAULT_HEADERS,
        "follow_redirects": True,
        "timeout": httpx.Timeout(timeout),
        "trust_env": False,
    }
    if not cleaned:
        return httpx.AsyncClient(**common_kwargs)

    validated = validate_proxy_url(cleaned)
    scheme = urlparse(validated).scheme.lower()
    if scheme in HTTP_PROXY_SCHEMES:
        # httpx supports http:// (including HTTPS tunneling via CONNECT) and https:// (TLS-to-proxy) natively.
        return httpx.AsyncClient(**common_kwargs, proxy=validated)

    # SOCKS4 / SOCKS4a / SOCKS5 / SOCKS5h via httpx-socks
    transport = AsyncProxyTransport.from_url(validated)
    return httpx.AsyncClient(**common_kwargs, transport=transport)


@dataclass
class FetchTrace:
    """Tracks live stage & timings of an OLX fetch so slow checks report exact bottlenecks."""

    stage: str = "inițializare"
    proxy_label: str = "Direct (fără proxy)"
    bytes_received: int = 0
    started_at: float = field(default_factory=time.perf_counter)
    connect_ms: int | None = None
    download_ms: int | None = None
    parse_ms: int | None = None

    @property
    def elapsed_seconds(self) -> float:
        return time.perf_counter() - self.started_at

    def describe_bottleneck(self) -> str:
        using_proxy = self.proxy_label != "Direct (fără proxy)"
        if "connect" in self.stage or "conectare" in self.stage:
            return (
                "Proxy-ul nu răspunde sau handshake-ul TCP/TLS e blocat"
                if using_proxy
                else "OLX.ro sau rețeaua serverului răspunde greu"
            )
        if "citire" in self.stage or "descărcare" in self.stage:
            kb = self.bytes_received // 1024
            if using_proxy:
                return f"Proxy lent la citirea răspunsului ({kb} KB primiți până acum)"
            return f"Citire lentă de la OLX ({kb} KB primiți până acum)"
        if "parsare" in self.stage:
            return "CPU-ul serverului e încărcat la parsarea paginii OLX"
        if self.stage == "salvare DB":
            return "Baza de date (Neon / SQLite) răspunde greu"
        return "Operațiune în curs"

    def format_timings(self) -> str:
        parts: list[str] = []
        if self.connect_ms is not None:
            parts.append(f"connect/TLS: {self.connect_ms / 1000:.1f}s")
        if self.download_ms is not None:
            parts.append(f"citire: {self.download_ms / 1000:.1f}s")
        if self.parse_ms is not None:
            parts.append(f"parsare: {self.parse_ms / 1000:.1f}s")
        return " · ".join(parts)


async def _stream_url(
    url: str,
    timeout: float,
    effective_proxy: str,
    trace: FetchTrace,
    accept_json: bool = False,
) -> tuple[int, str, str]:
    """Stream an HTTP GET request with hard total deadline, phase tracking, and detailed failure logging."""
    trace.stage = "connect proxy / TLS"
    req_t0 = time.perf_counter()

    async def _do_http_fetch() -> tuple[int, str, str]:
        async with _build_async_client(timeout=int(max(5, timeout)), proxy_url=effective_proxy) as client:
            req_headers = {"Accept": "application/json, text/plain, */*"} if accept_json else None
            t_conn0 = time.perf_counter()
            async with client.stream("GET", url, headers=req_headers) as resp:
                trace.connect_ms = int((time.perf_counter() - t_conn0) * 1000)
                status = resp.status_code
                final_url = str(resp.url)
                if status >= 400:
                    return status, final_url, ""

                trace.stage = "citire răspuns JSON" if accept_json else "citire răspuns HTML"
                t_dl0 = time.perf_counter()
                chunks: list[bytes] = []
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    trace.bytes_received += len(chunk)
                trace.download_ms = int((time.perf_counter() - t_dl0) * 1000)
                encoding = resp.encoding or "utf-8"
                body_text = b"".join(chunks).decode(encoding, errors="ignore")
                return status, final_url, body_text

    try:
        return await asyncio.wait_for(_do_http_fetch(), timeout=timeout)
    except (asyncio.TimeoutError, ProxyTimeoutError, httpx.TimeoutException) as exc:
        elapsed = time.perf_counter() - req_t0
        logger.warning(
            "OLX timeout after %.2fs in phase [%s] via %s (received=%dB)",
            elapsed,
            trace.stage,
            trace.proxy_label,
            trace.bytes_received,
        )
        raise OlxFetchError(
            f"Timeout ({elapsed:.1f}s/{timeout:g}s) în faza [{trace.stage}]. "
            f"Cauză: {trace.describe_bottleneck()}."
        ) from exc
    except (ProxyConnectionError, httpx.ConnectError) as exc:
        elapsed = time.perf_counter() - req_t0
        logger.warning(
            "OLX connect error after %.2fs in phase [%s] via %s: %s",
            elapsed,
            trace.stage,
            trace.proxy_label,
            exc,
        )
        raise OlxFetchError(
            f"Eroare conectare după {elapsed:.1f}s în faza [{trace.stage}]: {exc}"
        ) from exc
    except (ProxyError, httpx.ProxyError) as exc:
        elapsed = time.perf_counter() - req_t0
        logger.warning(
            "OLX proxy error after %.2fs in phase [%s] via %s: %s",
            elapsed,
            trace.stage,
            trace.proxy_label,
            exc,
        )
        raise OlxFetchError(
            f"Eroare proxy după {elapsed:.1f}s în faza [{trace.stage}]: {exc}"
        ) from exc
    except ValueError as exc:
        raise OlxFetchError(f"Configurare proxy invalidă: {exc}") from exc
    except (httpx.HTTPError, OSError) as exc:
        elapsed = time.perf_counter() - req_t0
        logger.warning(
            "OLX network error after %.2fs in phase [%s] via %s: %s",
            elapsed,
            trace.stage,
            trace.proxy_label,
            exc,
        )
        raise OlxFetchError(f"Eroare rețea după {elapsed:.1f}s în faza [{trace.stage}]: {exc}") from exc


async def _fetch_olx_with_single_proxy(
    fetch_url: str,
    timeout: int,
    effective_proxy: str,
    t: FetchTrace,
    api_url: str = "",
) -> OlxSearchResult:
    """Execute one OLX search attempt (JSON primary -> HTML fallback) using one specific proxy (or direct)."""
    t.proxy_label = mask_proxy_url(effective_proxy)
    t.bytes_received = 0
    attempt_started = time.perf_counter()

    resolved_api_url = (api_url or "").strip() or derive_offers_api_url(fetch_url)

    # 1. Primary path: lightweight OLX JSON offers API (~45-80 KB)
    if resolved_api_url:
        status_code, _, body_text = await _stream_url(
            resolved_api_url,
            timeout=timeout,
            effective_proxy=effective_proxy,
            trace=t,
            accept_json=True,
        )
        if status_code == 200 and body_text:
            t.stage = "parsare anunțuri (CPU)"
            t_parse0 = time.perf_counter()
            try:
                payload = json.loads(body_text)
                parsed = parse_offers_api_json(payload, source_url=fetch_url, api_url=resolved_api_url)
                t.parse_ms = int((time.perf_counter() - t_parse0) * 1000)
                return parsed
            except (json.JSONDecodeError, OlxFetchError):
                pass
        remaining = max(8.0, timeout - (time.perf_counter() - attempt_started))
    else:
        remaining = float(timeout)

    # 2. Fallback path: full HTML page (__PRERENDERED_STATE__), which also resolves exact api_url for next checks
    t.bytes_received = 0
    status_code, final_url, html_text = await _stream_url(
        fetch_url,
        timeout=remaining,
        effective_proxy=effective_proxy,
        trace=t,
        accept_json=False,
    )

    if status_code == 429:
        raise OlxFetchError("OLX a limitat temporar cererile (HTTP 429).", status_code=429)
    if status_code == 403:
        raise OlxFetchError("Acces refuzat temporar de OLX (HTTP 403).", status_code=403)
    if status_code == 407:
        raise OlxFetchError("Proxy necesită autentificare (HTTP 407).", status_code=407)
    if status_code >= 400:
        raise OlxFetchError(f"OLX a răspuns cu eroarea HTTP {status_code}.", status_code=status_code)

    t.stage = "parsare anunțuri (CPU)"
    t_parse0 = time.perf_counter()
    parsed = await asyncio.to_thread(parse_prerendered_state, html_text, final_url)
    t.parse_ms = int((time.perf_counter() - t_parse0) * 1000)
    return parsed


async def fetch_olx_search(
    fetch_url: str,
    timeout: int = 25,
    proxy_url: str | None = None,
    trace: FetchTrace | None = None,
    api_url: str = "",
    proxy_manager: Any = None,
) -> OlxSearchResult:
    """Fetch OLX search results, with optional multi-proxy failover via ProxyManager."""
    t = trace if trace is not None else FetchTrace()
    t.started_at = time.perf_counter()

    if proxy_manager is not None:
        candidates, using_rotation = await asyncio.to_thread(proxy_manager.get_candidate_proxies)
    else:
        effective = os.getenv("OLX_PROXY", "").strip() if proxy_url is None else proxy_url.strip()
        candidates, using_rotation = [effective], False

    if not candidates:
        candidates = [""]

    last_error: OlxFetchError | None = None
    total = len(candidates)

    for attempt_idx, candidate in enumerate(candidates):
        t_cand = time.perf_counter()
        try:
            result = await _fetch_olx_with_single_proxy(
                fetch_url=fetch_url,
                timeout=timeout,
                effective_proxy=candidate,
                t=t,
                api_url=api_url,
            )
            elapsed_ms = (time.perf_counter() - t_cand) * 1000
            if proxy_manager is not None and using_rotation and candidate:
                await asyncio.to_thread(proxy_manager.mark_success, candidate, attempt_idx, elapsed_ms)
            return result
        except OlxFetchError as exc:
            last_error = exc
            if proxy_manager is not None and using_rotation and candidate:
                await asyncio.to_thread(proxy_manager.mark_failure, candidate, str(exc))
            # If using rotation pool and more proxies remain, try the next one automatically
            if using_rotation and attempt_idx < total - 1:
                logger.info(
                    "Proxy %s failed (%s); failing over to candidate %d/%d.",
                    mask_proxy_url(candidate),
                    exc,
                    attempt_idx + 2,
                    total,
                )
                continue
            break

    if using_rotation:
        raise OlxFetchError(
            f"Toate proxy-urile din listă au eșuat ({total}/{total}). Ultima eroare: {last_error}",
            status_code=last_error.status_code if last_error else None,
        ) from last_error

    assert last_error is not None
    raise last_error


TEST_OLX_HTML_URL = "https://www.olx.ro/oferte/q-telefon/?search%5Border%5D=created_at:desc"
TEST_OLX_API_URL = "https://www.olx.ro/api/v1/offers?offset=0&limit=5&query=telefon&sort_by=created_at:desc"


@dataclass
class ProxyTestItem:
    proxy_url: str
    ok: bool
    elapsed_seconds: float
    stage: str
    source: str = ""
    ads_count: int = 0
    error: str = ""


async def test_olx_connection(
    proxy_url: str = "",
    timeout: int = 30,
    proxy_manager: Any = None,
    test_all_pool: bool = False,
    on_progress: Any = None,
) -> tuple[bool, list[ProxyTestItem], str]:
    """Test OLX connectivity using the EXACT same client & JSON/HTML fetch path as real searches.

    - Uses at least 30s timeout per proxy (SOCKS proxies can have high latency).
    - When testing a proxy pool, tests EVERY proxy in the list and reports per-proxy timings & phase errors.
    Returns (any_ok, items, summary_report).
    """
    effective_timeout = max(30, int(timeout))
    using_pool = False

    if proxy_manager is not None:
        st = await asyncio.to_thread(proxy_manager.get_state)
        if (test_all_pool and st.entries) or (st.enabled and st.entries):
            candidates = [e.url for e in st.entries]
            using_pool = True
        else:
            candidates = [proxy_url]
    else:
        candidates = [proxy_url]

    if not candidates:
        candidates = [""]

    items: list[ProxyTestItem] = []
    total = len(candidates)

    for idx, candidate in enumerate(candidates, start=1):
        if on_progress is not None:
            try:
                await on_progress(idx, total, candidate)
            except Exception:
                pass

        trace = FetchTrace(proxy_label=mask_proxy_url(candidate))
        t_start = time.perf_counter()
        try:
            res = await _fetch_olx_with_single_proxy(
                fetch_url=TEST_OLX_HTML_URL,
                timeout=effective_timeout,
                effective_proxy=candidate,
                t=trace,
                api_url=TEST_OLX_API_URL,
            )
            elapsed = time.perf_counter() - t_start
            if proxy_manager is not None and using_pool and candidate:
                await asyncio.to_thread(proxy_manager.mark_success, candidate, 0, elapsed * 1000)
            logger.info(
                "Proxy test OK (%d/%d) via %s in %.2fs [source=%s, ads=%d, %s]",
                idx,
                total,
                mask_proxy_url(candidate),
                elapsed,
                res.source,
                len(res.ads),
                trace.format_timings(),
            )
            items.append(
                ProxyTestItem(
                    proxy_url=candidate,
                    ok=True,
                    elapsed_seconds=elapsed,
                    stage="ok",
                    source=res.source,
                    ads_count=len(res.ads),
                )
            )
        except OlxFetchError as exc:
            elapsed = time.perf_counter() - t_start
            err_text = str(exc)
            if proxy_manager is not None and using_pool and candidate:
                await asyncio.to_thread(proxy_manager.mark_failure, candidate, err_text)
            logger.warning(
                "Proxy test FAILED (%d/%d) via %s after %.2fs in phase [%s]: %s",
                idx,
                total,
                mask_proxy_url(candidate),
                elapsed,
                trace.stage,
                err_text,
            )
            items.append(
                ProxyTestItem(
                    proxy_url=candidate,
                    ok=False,
                    elapsed_seconds=elapsed,
                    stage=trace.stage,
                    error=err_text,
                )
            )

    ok_count = sum(1 for it in items if it.ok)
    report_lines: list[str] = []
    for idx, it in enumerate(items, start=1):
        label = mask_proxy_url(it.proxy_url)
        prefix = f"{idx}. " if total > 1 else ""
        if it.ok:
            src_label = "JSON API" if it.source == "json_api" else "HTML"
            report_lines.append(
                f"{prefix}✅ {label} — {it.elapsed_seconds:.1f}s ({src_label}, {it.ads_count} anunțuri)"
            )
        else:
            short_err = it.error[:140] + ("…" if len(it.error) > 140 else "")
            report_lines.append(
                f"{prefix}❌ {label} — {it.elapsed_seconds:.1f}s [{it.stage}]: {short_err}"
            )

    if total > 1:
        header = f"Rezultat: {ok_count}/{total} proxy-uri funcționale (timeout {effective_timeout}s/proxy)"
        summary = header + "\n" + "\n".join(report_lines)
    else:
        summary = report_lines[0] if report_lines else "Niciun proxy testat."

    return ok_count > 0, items, summary
