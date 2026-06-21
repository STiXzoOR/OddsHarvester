"""Direct-API match-link listing — offline unit tests.

The decryptor is validated by ROUND-TRIP: a payload is encrypted with the same
scheme OddsPortal uses (the bundle key/salt the module hard-codes) and decrypted
back, so no live feed is needed. Orchestration runs on injected fetchers.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json

from Crypto.Cipher import AES
import pytest

from oddsharvester.core import listing_api as api


def _encrypt(obj, *, gzipped: bool = True) -> bytes:
    """Mirror OddsPortal's wire format: base64(base64(AES-CBC):hexIV), payload
    optionally gzipped — the same framing decrypt_feed reverses."""
    pt = json.dumps(obj).encode()
    if gzipped:
        pt = gzip.compress(pt)
    pad = 16 - (len(pt) % 16)
    pt += bytes([pad]) * pad
    iv = bytes(range(16))
    ct = AES.new(api._FEED_KEY, AES.MODE_CBC, iv).encrypt(pt)
    inner = base64.b64encode(ct).decode() + ":" + iv.hex()
    return base64.b64encode(inner.encode())


# --- decryptor ---------------------------------------------------------------
def test_decrypt_feed_roundtrips_gzipped_and_plain() -> None:
    payload = {"s": 1, "d": {"data": [{"url": "/football/x/y/a-b-12345678/"}]}}
    assert api.decrypt_feed(_encrypt(payload, gzipped=True)) == payload
    assert api.decrypt_feed(_encrypt(payload, gzipped=False)) == payload


def test_decrypt_feed_raises_on_garbage() -> None:
    # A rotated key / corrupted blob must raise (caller falls back to browser).
    with pytest.raises((ValueError, binascii.Error)):
        api.decrypt_feed(base64.b64encode(b"not-a-valid:blob"))


def test_decrypt_feed_detects_anti_bot_stub() -> None:
    # A bare (sessionless) request gets a ~156-byte URL-echo stub; it must raise
    # distinctly so the caller falls back instead of emitting a decode error.
    stub = b"URL:/ajax-sport-country-tournament-archive_/1/M1LNWYP7/X0/1/0/"
    with pytest.raises(ValueError, match="anti-bot"):
        api.decrypt_feed(stub)


# --- identity parse ----------------------------------------------------------
def test_parse_archive_identity_reads_pageoutrightsvar() -> None:
    html = 'x var pageOutrightsVar = \'{"id":"M1LNWYP7","sid":1,"cid":61}\'; y'
    ident = api.parse_archive_identity(html)
    assert ident.tid == "M1LNWYP7"
    assert ident.sid == 1


def test_parse_archive_identity_raises_without_marker() -> None:
    with pytest.raises(ValueError, match="pageOutrightsVar"):
        api.parse_archive_identity("<html>no marker here</html>")


def test_parse_archive_identity_raises_without_id() -> None:
    with pytest.raises(ValueError, match="tournament id"):
        api.parse_archive_identity("pageOutrightsVar = '{\"sid\":1}'")


# --- url builder -------------------------------------------------------------
def test_build_archive_url_shape() -> None:
    ident = api.ArchiveIdentity(sid=1, tid="ABC123")
    url = api.build_archive_url("https://www.oddsportal.com", ident, "X0MASK", 3)
    assert url == ("https://www.oddsportal.com/ajax-sport-country-tournament-archive_/1/ABC123/X0MASK/3/0/?_=1")


# --- row location + conversion -----------------------------------------------
def test_iter_match_rows_finds_nested_match_array() -> None:
    decoded = {"s": 1, "d": {"meta": {"n": 2}, "rows": [{"url": "/a/b/c-d-12345678/"}]}}
    rows = api.iter_match_rows(decoded)
    assert len(rows) == 1
    assert rows[0]["url"].endswith("12345678/")


def test_iter_match_rows_empty_when_no_match_array() -> None:
    assert api.iter_match_rows({"s": 1, "d": {"nullResultText": "no odds"}}) == []
    assert api.iter_match_rows({"d": {"buckets": [{"foo": 1}]}}) == []  # dicts but not match-shaped


def test_row_to_match_link_prefers_direct_url_relative_and_absolute() -> None:
    assert (
        api.row_to_match_link({"url": "/football/cyprus/cyprus-league/aek-apoel-Ab12Cd34/"})
        == "/football/cyprus/cyprus-league/aek-apoel-Ab12Cd34/"
    )
    # absolute → path, trailing slash normalised
    assert (
        api.row_to_match_link({"url": "https://www.oddsportal.com/football/h2h/a-x/b-y/"}) == "/football/h2h/a-x/b-y/"
    )


def test_row_to_match_link_preserves_h2h_match_id_fragment() -> None:
    # h2h match pages carry the match id in the fragment; it MUST survive, after
    # the trailing slash and WITHOUT a slash of its own — the canonical DOM shape
    # the per-match scraper navigates to. (Regression: the old code appended the
    # slash past the fragment -> ".../#id/", corrupting the hash so no odds loaded;
    # observed live as 50/50 "invalid URL" navigation failures, 2026-06-21.)
    assert (
        api.row_to_match_link({"url": "/football/h2h/cape-verde-MocyWdm7/uruguay-xMk44orG/#4pPp9nn3"})
        == "/football/h2h/cape-verde-MocyWdm7/uruguay-xMk44orG/#4pPp9nn3"
    )
    # absolute form with a fragment normalises identically
    assert (
        api.row_to_match_link({"url": "https://www.oddsportal.com/football/h2h/a-x/b-y/#Zz9MtchId"})
        == "/football/h2h/a-x/b-y/#Zz9MtchId"
    )


def test_row_to_match_link_rejects_non_match_anchors() -> None:
    assert api.row_to_match_link({"url": "/football/cyprus/cyprus-league/standings/"}) is None
    assert api.row_to_match_link({"url": "/football/cyprus/cyprus-league-2024-2025/"}) is None
    assert api.row_to_match_link({"name": "no url field"}) is None


def test_bookmaker_bitmask_env_override(monkeypatch) -> None:
    assert api.bookmaker_bitmask() == api._DEFAULT_BITMASK
    monkeypatch.setenv("ODDSPORTAL_BOOKMAKER_BITMASK", "CUSTOMMASK")
    assert api.bookmaker_bitmask() == "CUSTOMMASK"


# --- orchestration (injected fetchers, no network) ---------------------------
_HTML = 'pageOutrightsVar = \'{"id":"TID9","sid":1}\''


def _page_feed(*links: str) -> bytes:
    return _encrypt({"s": 1, "d": {"rows": [{"url": link} for link in links]}})


def _fetchers(pages: dict[int, bytes], *, html: str = _HTML):
    """Build (fetch_text, fetch_bytes, calls) over a {page_number: feed_body} map.
    A page absent from the map raises (simulates a failed page)."""
    calls: list[str] = []

    async def fetch_text(url, referer):
        calls.append(f"TEXT {url}")
        return html

    async def fetch_bytes(url, referer):
        calls.append(f"BYTES {url}")
        page = int(url.split("/TID9/")[1].split("/")[1])  # .../TID9/<mask>/<page>/0/
        if page not in pages:
            raise RuntimeError(f"page {page} unavailable")
        return pages[page]

    return fetch_text, fetch_bytes, calls


async def test_collect_links_walks_pages_until_dry() -> None:
    pages = {
        1: _page_feed("/football/c/l/a-b-11111111/", "/football/c/l/c-d-22222222/"),
        2: _page_feed("/football/c/l/e-f-33333333/"),
        3: _page_feed("/football/c/l/e-f-33333333/"),  # all duplicates → 0 new → stop
    }
    ft, fb, _ = _fetchers(pages)
    res = await api.collect_links_via_api(
        base_url="https://www.oddsportal.com/football/c/l/results/", fetch_text=ft, fetch_bytes=fb
    )
    assert res.links == [
        "/football/c/l/a-b-11111111/",
        "/football/c/l/c-d-22222222/",
        "/football/c/l/e-f-33333333/",
    ]
    assert res.successful_pages == 3
    assert res.failed_pages == []


async def test_collect_links_respects_max_pages_cap() -> None:
    # Every page returns a fresh link, so only the cap stops the walk.
    pages = {n: _page_feed(f"/football/c/l/p{n}-x-{n:08d}/") for n in range(1, 10)}
    ft, fb, _ = _fetchers(pages)
    res = await api.collect_links_via_api(
        base_url="https://www.oddsportal.com/football/c/l/results/", fetch_text=ft, fetch_bytes=fb, max_pages=2
    )
    assert len(res.links) == 2
    assert res.successful_pages == 2


async def test_collect_links_stops_after_consecutive_failures() -> None:
    pages = {1: _page_feed("/football/c/l/a-b-11111111/")}  # pages 2,3 raise
    ft, fb, _ = _fetchers(pages)
    res = await api.collect_links_via_api(
        base_url="https://www.oddsportal.com/football/c/l/results/", fetch_text=ft, fetch_bytes=fb
    )
    assert res.links == ["/football/c/l/a-b-11111111/"]
    assert res.successful_pages == 1
    assert res.failed_pages == [2, 3]


async def test_collect_links_raises_when_listing_cannot_start() -> None:
    # Bad HTML (no identity) → raise so the caller falls back to the browser path.
    ft, fb, _ = _fetchers({}, html="<html>no marker</html>")
    with pytest.raises(ValueError):
        await api.collect_links_via_api(
            base_url="https://www.oddsportal.com/football/c/l/results/", fetch_text=ft, fetch_bytes=fb
        )
