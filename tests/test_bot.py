"""Unit tests for OLX URL parsing, keyword exclusions, change/price detection, and SQLite DB."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from python_socks import ProxyError

from db import Database
from monitor import build_ad_keyboard, detect_changes, format_event_message, format_sample_ads_message
from olx import (
    InvalidOlxUrlError,
    OlxAd,
    OlxFetchError,
    _build_async_client,
    _extract_photos,
    build_offers_api_url,
    clean_description_snippet,
    derive_offers_api_url,
    fetch_olx_search,
    mask_proxy_url,
    matches_excluded_word,
    normalize_olx_url,
    parse_offers_api_json,
    validate_proxy_url,
)


def _sample_ad(
    ad_id: int = 1001,
    title: str = "Subwoofer JBL 500W",
    price_value: float | None = 800.0,
    price_currency: str | None = "RON",
    price_display: str = "800 lei",
    created_time: str = "2026-12-30T10:00:00+02:00",
    last_refresh_time: str = "2026-12-30T10:00:00+02:00",
    is_promoted: bool = False,
    description: str = "Stare foarte bună",
    photos: list[str] | None = None,
    item_condition: str = "Nou",
    is_business: bool = False,
    has_olx_delivery: bool = True,
) -> OlxAd:
    photo_list = photos if photos is not None else [f"https://cdn.olx.ro/{ad_id}_1.jpg"]
    return OlxAd(
        ad_id=ad_id,
        title=title,
        url=f"https://www.olx.ro/d/oferta/test-ID{ad_id}.html",
        price_display=price_display,
        price_value=price_value,
        price_currency=price_currency,
        negotiable=False,
        location="Constanta, Harsova",
        created_time=created_time,
        last_refresh_time=last_refresh_time,
        is_promoted=is_promoted,
        photo_url=photo_list[0] if photo_list else None,
        description=description,
        photos=photo_list,
        item_condition=item_condition,
        is_business=is_business,
        has_olx_delivery=has_olx_delivery,
    )


class TestOlxUrlAndFilters(unittest.TestCase):
    def test_normalize_mobile_url(self) -> None:
        raw = (
            "https://m.olx.ro/harsova_76559/q-Subwoofer/"
            "?search%5Bdist%5D=75&search%5Bfilter_float_price:from%5D=200&utm_source=app"
        )
        orig, fetch = normalize_olx_url(raw)
        self.assertTrue(orig.startswith("https://www.olx.ro/harsova_76559/q-Subwoofer/"))
        self.assertNotIn("utm_source", orig)
        self.assertNotIn("[", orig)
        self.assertNotIn("]", orig)
        self.assertIn("search%5Border%5D=created_at:desc", fetch)
        self.assertIn("search%5Bdist%5D=75", fetch)

    def test_reject_single_ad_url(self) -> None:
        with self.assertRaises(InvalidOlxUrlError):
            normalize_olx_url("https://www.olx.ro/d/oferta/subwoofer-jbl-IDlcRx5.html")

    def test_reject_non_olx_url(self) -> None:
        with self.assertRaises(InvalidOlxUrlError):
            normalize_olx_url("https://www.publi24.ro/anunturi/")

    def test_excluded_words_diacritic_insensitive(self) -> None:
        ad = _sample_ad(title="Telefon cu husă și sticlă", description="Vândut de la amanet")
        self.assertEqual(matches_excluded_word(ad, "defect, husa, sticla"), "husa")
        self.assertEqual(matches_excluded_word(ad, "amanet"), "amanet")
        self.assertIsNone(matches_excluded_word(ad, "defect, spart"))

    def test_clean_description_and_multi_photos(self) -> None:
        raw_desc = "Amplificator Pioneer<br />\r\nStare <b>impecabila</b> &amp; garantie. " + ("word " * 80)
        snippet = clean_description_snippet(raw_desc, max_chars=120)
        self.assertNotIn("<br", snippet)
        self.assertNotIn("<b>", snippet)
        self.assertIn("& garantie", snippet)
        self.assertTrue(snippet.endswith("…"))
        self.assertLessEqual(len(snippet), 120)

        raw_ad = {
            "photosSet": [
                "https://cdn.olx.ro/1/image;s=389x272 1x,https://cdn.olx.ro/1/image;s=1000x700 3x",
                "https://cdn.olx.ro/2/image;s=389x272 1x,https://cdn.olx.ro/2/image;s=1000x700 3x",
            ],
            "photos": [
                "https://cdn.olx.ro/1/image;s=3000x4000",
                "https://cdn.olx.ro/2/image;s=3000x4000",
                "https://cdn.olx.ro/3/image;s=3000x4000",
            ],
        }
        photos = _extract_photos(raw_ad, limit=8)
        self.assertEqual(len(photos), 3)
        self.assertTrue(all(";s=1000x700" in p for p in photos))


class TestChangeDetectionAndDb(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Database(sqlite_path=self.db_path)
        self.filter_rec = self.db.create_filter(
            chat_id=12345,
            name='"Subwoofer" • Harsova (+75km)',
            original_url="https://www.olx.ro/harsova_76559/q-Subwoofer/",
            fetch_url="https://www.olx.ro/harsova_76559/q-Subwoofer/?search[order]=created_at:desc",
            interval_minutes=5,
            excluded_words="amanet, defect",
        )

    def tearDown(self) -> None:
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_new_price_drop_price_up_and_refresh(self) -> None:
        # Seed initial ads
        ad1 = _sample_ad(ad_id=1, price_value=1000.0, price_display="1 000 lei")
        ad2 = _sample_ad(ad_id=2, price_value=500.0, price_display="500 lei")
        ad3 = _sample_ad(ad_id=3, price_value=300.0, price_display="300 lei")
        self.db.upsert_seen_ads(self.filter_rec.id, [ad1, ad2, ad3])

        # Next poll:
        # - ad1 drops price 1000 -> 800 AND refreshes
        # - ad2 increases price 500 -> 600
        # - ad3 refreshes with same price
        # - ad4 is brand new
        # - ad5 is excluded ("amanet")
        next_ads = [
            _sample_ad(ad_id=4, title="Subwoofer nou", price_value=450.0, price_display="450 lei"),
            _sample_ad(
                ad_id=1,
                price_value=800.0,
                price_display="800 lei",
                last_refresh_time="2026-12-31T12:00:00+02:00",
            ),
            _sample_ad(ad_id=2, price_value=600.0, price_display="600 lei"),
            _sample_ad(
                ad_id=3,
                price_value=300.0,
                price_display="300 lei",
                last_refresh_time="2026-12-31T13:00:00+02:00",
            ),
            _sample_ad(ad_id=5, title="Subwoofer amanet super oferta", price_value=250.0, price_display="250 lei"),
        ]

        seen_map = self.db.get_seen_ads_map(self.filter_rec.id)
        events, to_upsert = detect_changes(self.filter_rec, next_ads, seen_map)
        self.assertEqual(len(to_upsert), 5)

        by_id = {e.ad.ad_id: e for e in events}
        self.assertEqual(set(by_id.keys()), {1, 2, 3, 4})

        # Verify price drop before -> after formatting
        self.assertEqual(by_id[1].kind, "price_down")
        self.assertEqual(by_id[1].price_diff, -200.0)
        self.assertEqual(by_id[1].price_diff_pct, -20.0)
        self.assertTrue(by_id[1].also_refreshed)
        msg1 = format_event_message(by_id[1], self.filter_rec)
        self.assertIn("<s>1 000 lei</s> → <b>800 lei</b>", msg1)
        self.assertIn("-200 lei", msg1)
        self.assertIn("-20.0%", msg1)

        # Verify price increase
        self.assertEqual(by_id[2].kind, "price_up")
        msg2 = format_event_message(by_id[2], self.filter_rec)
        self.assertIn("<s>500 lei</s> → <b>600 lei</b>", msg2)

        # Verify refresh only
        self.assertEqual(by_id[3].kind, "refreshed")
        msg3 = format_event_message(by_id[3], self.filter_rec)
        self.assertIn("REACTUALIZAT", msg3)

        # Verify brand new ad includes expandable blockquote, title hyperlink, badges, and fits 1024-char limit
        self.assertEqual(by_id[4].kind, "new")
        msg4 = format_event_message(by_id[4], self.filter_rec)
        self.assertIn("ANUNȚ NOU", msg4)
        self.assertIn('<a href="https://www.olx.ro/d/oferta/test-ID4.html"><b>Subwoofer nou</b></a>', msg4)
        self.assertIn("<blockquote expandable>Stare foarte bună</blockquote>", msg4)
        self.assertIn("✨ Nou", msg4)
        self.assertIn("👤 Privat", msg4)
        self.assertIn("📦 Livrare OLX", msg4)
        self.assertLessEqual(len(msg4), 1024)

        # Verify buttons: [Deschide anunțul] [Șterge] + optional [Vezi pozele (N)]
        kb_single = build_ad_keyboard(self.filter_rec.id, by_id[4].ad)
        self.assertEqual(len(kb_single.inline_keyboard), 1)
        self.assertEqual(kb_single.inline_keyboard[0][1].callback_data, "delmsg")

        multi_photo_ad = _sample_ad(ad_id=99, photos=["https://a/1.jpg", "https://a/2.jpg", "https://a/3.jpg"])
        kb_multi = build_ad_keyboard(self.filter_rec.id, multi_photo_ad)
        self.assertEqual(len(kb_multi.inline_keyboard), 2)
        self.assertEqual(kb_multi.inline_keyboard[1][0].callback_data, f"photos:{self.filter_rec.id}:99")

        # Verify DB update prevents re-alerting on identical subsequent poll
        self.db.upsert_seen_ads(self.filter_rec.id, to_upsert)
        events_again, _ = detect_changes(self.filter_rec, next_ads, self.db.get_seen_ads_map(self.filter_rec.id))
        self.assertEqual(events_again, [])

        # Verify second price drop on ad1 (1000 -> 800 -> 700) shows cumulative diff vs initial price (1000)
        ad1_second_drop = _sample_ad(ad_id=1, price_value=700.0, price_display="700 lei")
        events_drop2, _ = detect_changes(
            self.filter_rec, [ad1_second_drop], self.db.get_seen_ads_map(self.filter_rec.id)
        )
        self.assertEqual(len(events_drop2), 1)
        msg_drop2 = format_event_message(events_drop2[0], self.filter_rec)
        self.assertIn("<s>800 lei</s> → <b>700 lei</b>", msg_drop2)
        self.assertIn("Față de primul preț (1 000 lei)", msg_drop2)
        self.assertIn("-300 lei", msg_drop2)
        self.assertIn("-30.0%", msg_drop2)

    def test_only_private_and_ignore_promoted_toggles(self) -> None:
        self.db.update_filter(self.filter_rec.id, ignore_promoted=True, only_private=True)
        updated = self.db.get_filter(self.filter_rec.id)
        assert updated is not None
        ads = [
            _sample_ad(ad_id=201, title="Promovat", is_promoted=True, is_business=False),
            _sample_ad(ad_id=202, title="Firma", is_promoted=False, is_business=True),
            _sample_ad(ad_id=203, title="Privat ok", is_promoted=False, is_business=False),
        ]
        events, _ = detect_changes(updated, ads, {})
        self.assertEqual([e.ad.ad_id for e in events], [203])

    def test_related_messages_link_and_pop(self) -> None:
        self.db.link_related_messages(12345, 500, [501, 502, 503])
        popped = self.db.pop_related_messages(12345, 500)
        self.assertEqual(sorted(popped), [501, 502, 503])
        self.assertEqual(self.db.pop_related_messages(12345, 500), [])

    def test_proxy_settings_and_routing(self) -> None:
        # DB setting overrides OLX_PROXY env var
        with patch.dict(os.environ, {"OLX_PROXY": "socks5://1.2.3.4:1080"}):
            url, src = self.db.get_effective_proxy()
            self.assertEqual(url, "socks5://1.2.3.4:1080")
            self.assertIn("OLX_PROXY", src)

            self.db.set_setting("olx_proxy", "https://user:secret@5.6.7.8:8443")
            url2, src2 = self.db.get_effective_proxy()
            self.assertEqual(url2, "https://user:secret@5.6.7.8:8443")
            self.assertIn("/proxy", src2)
            self.assertEqual(mask_proxy_url(url2), "https://user:***@5.6.7.8:8443")

            # Explicit off overrides env var
            self.db.set_setting("olx_proxy", "")
            url3, _ = self.db.get_effective_proxy()
            self.assertEqual(url3, "")

        # Validate schemes and build clients for http, https, socks4, socks5
        for good in [
            "http://127.0.0.1:8080",
            "https://127.0.0.1:8443",
            "socks4://127.0.0.1:1080",
            "socks5://user:pass@127.0.0.1:1080",
        ]:
            self.assertEqual(validate_proxy_url(good), good)
            client = _build_async_client(timeout=10, proxy_url=good)
            asyncio.run(client.aclose())

        with self.assertRaises(ValueError):
            validate_proxy_url("ftp://127.0.0.1:21")

    def test_proxy_error_converted_to_olx_fetch_error(self) -> None:
        from unittest.mock import MagicMock

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.stream = MagicMock(side_effect=ProxyError("Invalid proxy response"))

        with patch("olx._build_async_client", return_value=fake_client):
            with self.assertRaises(OlxFetchError) as ctx:
                asyncio.run(fetch_olx_search("https://www.olx.ro/oferte/", proxy_url="http://127.0.0.1:8080"))
            self.assertIn("Invalid proxy response", str(ctx.exception))

    def test_hard_timeout_reports_exact_stage(self) -> None:
        from olx import FetchTrace

        class SlowStream:
            async def __aenter__(self):
                await asyncio.sleep(5)

            async def __aexit__(self, *args):
                return False

        fake_client = AsyncMock()
        fake_client.__aenter__.return_value = fake_client
        fake_client.stream = lambda *a, **kw: SlowStream()

        trace = FetchTrace()
        with patch("olx._build_async_client", return_value=fake_client):
            with self.assertRaises(OlxFetchError) as ctx:
                asyncio.run(
                    fetch_olx_search(
                        "https://www.olx.ro/oferte/",
                        timeout=0.05,
                        proxy_url="http://127.0.0.1:8080",
                        trace=trace,
                    )
                )
            msg = str(ctx.exception)
            self.assertIn("connect", msg)
            self.assertIn("Proxy-ul nu răspunde", msg)

    def test_json_api_primary_and_html_fallback(self) -> None:
        # 1. URL derivation & builder
        api_u = derive_offers_api_url(
            "https://www.olx.ro/harsova_76559/q-Subwoofer/?search%5Bdist%5D=75&search%5Bfilter_float_price:from%5D=200"
        )
        self.assertIn("https://www.olx.ro/api/v1/offers?", api_u)
        self.assertIn("query=Subwoofer", api_u)
        self.assertIn("city_id=76559", api_u)
        self.assertIn("distance=75", api_u)
        self.assertIn("sort_by=created_at:desc", api_u)

        built = build_offers_api_url({"category_id": 183, "query": "bmw"})
        self.assertIn("category_id=183", built)
        self.assertIn("limit=40", built)

        # 2. JSON API offer parser
        sample_payload = {
            "data": [
                {
                    "id": 777,
                    "title": "Subwoofer activ JBL",
                    "url": "https://www.olx.ro/d/oferta/sub-ID777.html",
                    "description": "Stare impecabila",
                    "created_time": "2027-01-01T12:00:00+02:00",
                    "last_refresh_time": "2027-01-02T08:00:00+02:00",
                    "business": False,
                    "promotion": {"top_ad": False, "highlighted": False},
                    "delivery": {"rock": {"active": True}},
                    "location": {"region": {"name": "Constanta"}, "city": {"name": "Harsova"}},
                    "params": [
                        {"key": "price", "value": {"label": "860 lei", "value": 860, "currency": "RON", "negotiable": True}},
                        {"key": "state", "value": {"label": "Utilizat"}},
                    ],
                    "photos": [{"link": "https://cdn.olx.ro/img1;s={width}x{height}"}],
                }
            ],
            "metadata": {"total_elements": 42},
        }
        parsed = parse_offers_api_json(sample_payload, "https://www.olx.ro/oferte/q-subwoofer/", api_u)
        self.assertEqual(parsed.source, "json_api")
        self.assertEqual(parsed.total_elements, 42)
        self.assertEqual(len(parsed.ads), 1)
        ad = parsed.ads[0]
        self.assertEqual(ad.ad_id, 777)
        self.assertEqual(ad.price_value, 860.0)
        self.assertTrue(ad.negotiable)
        self.assertEqual(ad.item_condition, "Utilizat")
        self.assertTrue(ad.has_olx_delivery)
        self.assertEqual(ad.photos, ["https://cdn.olx.ro/img1;s=1000x700"])

        # 3. Primary JSON returns 200 -> does NOT fall back to HTML
        import json as _json

        calls: list[tuple[str, bool]] = []

        async def fake_stream_ok(url, timeout, effective_proxy, trace, accept_json=False):
            calls.append((url, accept_json))
            return 200, url, _json.dumps(sample_payload)

        with patch("olx._stream_url", side_effect=fake_stream_ok):
            res = asyncio.run(fetch_olx_search("https://www.olx.ro/oferte/q-subwoofer/", api_url=api_u))
        self.assertEqual(res.source, "json_api")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1])

        # 4. Primary JSON returns 403 -> automatically falls back to HTML
        calls.clear()
        html_state = _json.dumps(
            {
                "listing": {
                    "listing": {
                        "totalElements": 1,
                        "params": {"query": "subwoofer", "category_id": 12},
                        "ads": [],
                    },
                    "seo": {"title": "Subwoofer - OLX.ro"},
                }
            }
        )
        fake_html = f'<script>window.__PRERENDERED_STATE__ = {_json.dumps(html_state)};</script>'

        async def fake_stream_fallback(url, timeout, effective_proxy, trace, accept_json=False):
            calls.append((url, accept_json))
            if accept_json:
                return 403, url, ""
            return 200, url, fake_html

        with patch("olx._stream_url", side_effect=fake_stream_fallback):
            res_fb = asyncio.run(fetch_olx_search("https://www.olx.ro/oferte/q-subwoofer/", api_url=api_u))
        self.assertEqual(res_fb.source, "html")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][1])
        self.assertFalse(calls[1][1])
        self.assertIn("category_id=12", res_fb.api_url)

    def test_safe_telegram_url_and_long_filter_summary(self) -> None:
        from handlers import _build_filter_summary_text, _safe_telegram_url

        dirty_url = "https://www.olx.ro/hârșova_76559/q-Sub woofer/?search[dist]=75&search[order]=created_at:desc"
        clean = _safe_telegram_url(dirty_url)
        self.assertNotIn("[", clean)
        self.assertNotIn("]", clean)
        self.assertNotIn(" ", clean)
        self.assertTrue(clean.isascii())

        self.db.update_filter(
            self.filter_rec.id,
            excluded_words=", ".join(f"brand{i}" for i in range(100)),
            last_error="E" * 500,
        )
        rec = self.db.get_filter(self.filter_rec.id)
        assert rec is not None
        summary = _build_filter_summary_text(rec)
        self.assertLessEqual(len(summary), 3800)
        self.assertIn("total)", summary)


class TestProxyRotationManager(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Database(sqlite_path=self.db_path)

    def tearDown(self) -> None:
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_empty_pool_falls_back_to_single_or_direct(self) -> None:
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db)
        pm.set_enabled(True)
        # Empty list + no single proxy -> direct [""]
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OLX_PROXY", None)
            cands, using_rot = pm.get_candidate_proxies()
            self.assertEqual(cands, [""])
            self.assertFalse(using_rot)

        # Empty list + single /proxy set -> single proxy
        self.db.set_setting("olx_proxy", "http://10.0.0.1:8080")
        cands2, using_rot2 = pm.get_candidate_proxies()
        self.assertEqual(cands2, ["http://10.0.0.1:8080"])
        self.assertFalse(using_rot2)

    def test_single_valid_proxy_and_persistence(self) -> None:
        import json as _json
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db)
        added, dupes, _ = pm.add_proxies("1.2.3.4:8080")
        self.assertEqual(added, ["http://1.2.3.4:8080"])
        self.assertEqual(dupes, [])
        pm.set_enabled(True)

        # Reload a fresh ProxyManager instance to verify DB persistence across restarts
        pm2 = ProxyManager(self.db)
        cands, using_rot = pm2.get_candidate_proxies()
        self.assertTrue(using_rot)
        self.assertEqual(cands, ["http://1.2.3.4:8080"])

        sample_json = _json.dumps({"data": [], "metadata": {"total_elements": 0}})

        async def fake_stream(url, timeout, effective_proxy, trace, accept_json=False):
            self.assertEqual(effective_proxy, "http://1.2.3.4:8080")
            return 200, url, sample_json

        with patch("olx._stream_url", side_effect=fake_stream):
            res = asyncio.run(
                fetch_olx_search(
                    "https://www.olx.ro/oferte/q-test/",
                    proxy_manager=pm2,
                )
            )
        self.assertEqual(res.source, "json_api")
        self.assertEqual(pm2.get_state().entries[0].status, "ok")

    def test_invalid_proxy_then_valid_proxy_failover_and_cooldown(self) -> None:
        import json as _json
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db, cooldown_seconds=60)
        pm.add_proxies("bad.proxy:8080\nsocks5://user:pass@good.proxy:1080")
        pm.set_enabled(True)

        tried: list[str] = []
        sample_json = _json.dumps({"data": [], "metadata": {"total_elements": 0}})

        async def fake_stream(url, timeout, effective_proxy, trace, accept_json=False):
            tried.append(effective_proxy)
            if "bad.proxy" in effective_proxy:
                raise OlxFetchError("Timeout proxy")
            return 200, url, sample_json

        with patch("olx._stream_url", side_effect=fake_stream):
            res = asyncio.run(
                fetch_olx_search(
                    "https://www.olx.ro/oferte/q-test/",
                    proxy_manager=pm,
                )
            )

        self.assertEqual(res.source, "json_api")
        self.assertEqual(tried, ["http://bad.proxy:8080", "socks5://user:pass@good.proxy:1080"])

        st = pm.get_state()
        # After bad.proxy fails and good.proxy succeeds, good.proxy is auto-promoted to primary #1 (index 0)!
        self.assertEqual(st.entries[0].url, "socks5://user:pass@good.proxy:1080")
        self.assertEqual(st.entries[0].status, "ok")
        self.assertEqual(st.entries[1].url, "http://bad.proxy:8080")
        self.assertEqual(st.entries[1].status, "failed")
        self.assertTrue(st.entries[1].is_in_cooldown())
        self.assertEqual(st.current_index, 0)

        # Next candidate list should put the promoted primary proxy FIRST and cooled-down proxy LAST
        next_cands, _ = pm.get_candidate_proxies()
        self.assertEqual(next_cands[0], "socks5://user:pass@good.proxy:1080")
        self.assertEqual(next_cands[1], "http://bad.proxy:8080")

    def test_all_proxies_invalid_returns_clear_error(self) -> None:
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db)
        pm.add_proxies("bad1.proxy:8080, bad2.proxy:8080")
        pm.set_enabled(True)

        tried: list[str] = []

        async def fake_stream(url, timeout, effective_proxy, trace, accept_json=False):
            tried.append(effective_proxy)
            raise OlxFetchError(f"Conexiune refuzată ({effective_proxy})")

        with patch("olx._stream_url", side_effect=fake_stream):
            with self.assertRaises(OlxFetchError) as ctx:
                asyncio.run(
                    fetch_olx_search(
                        "https://www.olx.ro/oferte/q-test/",
                        proxy_manager=pm,
                    )
                )

        self.assertEqual(tried, ["http://bad1.proxy:8080", "http://bad2.proxy:8080"])
        self.assertIn("Toate proxy-urile din listă au eșuat (2/2)", str(ctx.exception))
        self.assertIn("bad2.proxy", str(ctx.exception))

        # Test remove & clear operations
        removed, st_after_del = pm.remove_proxy_by_index(1)
        self.assertIsNotNone(removed)
        self.assertEqual(len(st_after_del.entries), 1)
        st_cleared = pm.clear_proxies()
        self.assertEqual(len(st_cleared.entries), 0)

    def test_pool_test_checks_all_proxies_with_min_30s_timeout_and_per_proxy_report(self) -> None:
        from olx import OlxSearchResult, test_olx_connection
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db)
        pm.add_proxies("socks5://good1.proxy:1080\nsocks4://bad.proxy:1080\nhttp://good2.proxy:8080")
        pm.set_enabled(True)

        seen_calls: list[tuple[str, int]] = []

        async def fake_single(fetch_url, timeout, effective_proxy, t, api_url=""):
            seen_calls.append((effective_proxy, timeout))
            if "bad.proxy" in effective_proxy:
                t.stage = "connect proxy / TLS"
                raise OlxFetchError("Timeout (30.0s/30s) în faza [connect proxy / TLS].")
            return OlxSearchResult(ads=[], total_elements=5, source="json_api")

        with patch("olx._fetch_olx_with_single_proxy", side_effect=fake_single):
            ok, items, report = asyncio.run(
                test_olx_connection(timeout=10, proxy_manager=pm, test_all_pool=True)
            )

        self.assertTrue(ok)
        # Must test ALL 3 proxies, not stop at the first working one, with >= 30s timeout each
        self.assertEqual(len(seen_calls), 3)
        self.assertTrue(all(to >= 30 for _, to in seen_calls))
        self.assertEqual([it.ok for it in items], [True, False, True])
        self.assertIn("2/3 proxy-uri funcționale", report)
        self.assertIn("connect proxy / TLS", report)
        self.assertIn("good1.proxy", report)
        self.assertIn("bad.proxy", report)
        self.assertIn("good2.proxy", report)

    def test_auto_promote_fastest_best_proxy_and_7day_stale_cleanup(self) -> None:
        import time as _time
        from proxy_manager import ProxyManager

        pm = ProxyManager(self.db, cooldown_seconds=60, stale_days=7)
        pm.add_proxies("http://slow.proxy:8080\nhttp://fast.proxy:8080\nhttp://dead.proxy:8080")
        pm.set_enabled(True)

        t0 = _time.time()
        # slow.proxy succeeds at 4500ms, fast.proxy succeeds at 600ms -> fast.proxy promoted to #1!
        pm.mark_success("http://slow.proxy:8080", latency_ms=4500.0, now=t0)
        pm.mark_success("http://fast.proxy:8080", latency_ms=600.0, now=t0 + 1)
        st = pm.get_state(now=t0 + 2)
        self.assertEqual(st.entries[0].url, "http://fast.proxy:8080")
        self.assertEqual(st.entries[1].url, "http://slow.proxy:8080")

        # Mark dead.proxy as failed right now (0 days old -> must NOT be removed yet!)
        pm.mark_failure("http://dead.proxy:8080", "Timeout", now=t0 + 2)
        self.assertEqual(len(pm.get_state(now=t0 + 3).entries), 3)

        # Simulate 8 days later -> dead.proxy has had no response for >= 7 days, auto-removed!
        eight_days_later = t0 + 8 * 86400
        # Keep fast & slow alive (or check that only failed >=7d is pruned)
        pm.mark_success("http://fast.proxy:8080", latency_ms=550.0, now=eight_days_later)
        st_after = pm.get_state(now=eight_days_later)
        urls_after = [e.url for e in st_after.entries]
        self.assertNotIn("http://dead.proxy:8080", urls_after)
        self.assertIn("http://fast.proxy:8080", urls_after)
        self.assertIn("http://slow.proxy:8080", urls_after)

    def test_sample_ads_preview_prioritizes_non_promoted(self) -> None:
        ads = [
            _sample_ad(ad_id=10, title="Promovat 1", is_promoted=True),
            _sample_ad(ad_id=11, title="Normal 1", is_promoted=False),
            _sample_ad(ad_id=12, title="Normal 2", is_promoted=False),
            _sample_ad(ad_id=13, title="Normal 3", is_promoted=False),
            _sample_ad(ad_id=14, title="Normal 4", is_promoted=False),
            _sample_ad(ad_id=15, title="Normal 5", is_promoted=False),
            _sample_ad(ad_id=16, title="Normal 6", is_promoted=False),
        ]
        preview = format_sample_ads_message(ads, limit=5)
        self.assertIn("primele 5 anunțuri existente", preview)
        self.assertIn("Normal 1", preview)
        self.assertIn("Normal 5", preview)
        self.assertNotIn("Promovat 1", preview)
        self.assertNotIn("Normal 6", preview)

        empty_preview = format_sample_ads_message([], limit=5)
        self.assertIn("nu există anunțuri", empty_preview)


if __name__ == "__main__":
    unittest.main()
