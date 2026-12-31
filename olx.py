"""OLX.ro search URL normalizer, fetcher, HTML state parser, and keyword filter."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx
from httpx_socks import AsyncProxyTransport

ALLOWED_HOSTS = {"olx.ro", "www.olx.ro", "m.olx.ro"}
URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
PRERENDERED_MARKER_REGEX = re.compile(r'window\.__PRERENDERED_STATE__\s*=\s*"')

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


@dataclass
class OlxSearchResult:
    ads: list[OlxAd] = field(default_factory=list)
    total_elements: int = 0
    seo_title: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    suggested_name: str = ""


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

    photos = raw.get("photos") or []
    photo_url: str | None = None
    if isinstance(photos, list) and photos:
        first_photo = photos[0]
        if isinstance(first_photo, str) and first_photo.startswith("http"):
            photo_url = first_photo
        elif isinstance(first_photo, dict) and first_photo.get("link"):
            photo_url = str(first_photo["link"]).replace("{width}", "800").replace("{height}", "600")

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
        photo_url=photo_url,
        description=str(raw.get("description") or ""),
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

    return OlxSearchResult(
        ads=ads,
        total_elements=total_elements,
        seo_title=seo_title,
        params=params,
        suggested_name=suggested_name,
    )


def parse_iso_timestamp(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


async def fetch_olx_search(fetch_url: str, timeout: int = 25) -> OlxSearchResult:
    """Fetch an OLX.ro search page asynchronously and return parsed results."""
    proxy_url = os.getenv("OLX_PROXY", "").strip()
    transport = AsyncProxyTransport.from_url(proxy_url) if proxy_url else None

    try:
        async with httpx.AsyncClient(
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            timeout=httpx.Timeout(timeout),
            transport=transport,
        ) as client:
            resp = await client.get(fetch_url)
    except httpx.TimeoutException as exc:
        raise OlxFetchError("Timeout la conectarea către OLX.ro.") from exc
    except httpx.HTTPError as exc:
        raise OlxFetchError(f"Eroare de rețea la OLX.ro: {exc}") from exc

    if resp.status_code == 429:
        raise OlxFetchError("OLX a limitat temporar cererile (HTTP 429).", status_code=429)
    if resp.status_code == 403:
        raise OlxFetchError("Acces refuzat temporar de OLX (HTTP 403).", status_code=403)
    if resp.status_code >= 400:
        raise OlxFetchError(f"OLX a răspuns cu eroarea HTTP {resp.status_code}.", status_code=resp.status_code)

    return parse_prerendered_state(resp.text, str(resp.url))
