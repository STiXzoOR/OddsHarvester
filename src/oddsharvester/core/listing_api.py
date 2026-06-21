"""Direct-API match-link listing — collect a results page's match links from
OddsPortal's encrypted AJAX feed instead of rendering + DOM-scraping the SPA.

OddsPortal's results pages are a Vue single-page app: the HTML carries only the
tournament identity, and the match list is delivered by a separate AJAX feed
whose body is encrypted. The browser path (``OddsPortalScraper._collect_match_links``)
renders that SPA, scrolls until the row count stabilises, and reads the anchors
from the DOM — the single flakiest step in the scraper ("0 links one run, 50 the
next", the render race P1/P2 hardened but did not eliminate).

This module reproduces the feed directly, no browser render:

    results HTML  →  tournament id  →  archive feed  →  decrypt  →  match links

Decryption is WebCrypto on the client: PBKDF2-SHA256 (1000 iters) → AES-256-CBC,
then gunzip. The passphrase and salt are **static constants in the site's JS
bundle** (`/build/assets/app-*.js`); there is no rotating server signature, so
the feed is reproducible. The IV travels with each response (the hex tail). The
only maintenance risk is OddsPortal rotating the two constants — a minutes-long
re-extract from the bundle, signalled by a decrypt failure here (which falls
back to the browser path, never a crash).

Properties / limits (see the Cassandra repo's plans/007 for the full
reverse-engineering write-up):
  * Render-free and ~100x faster for the listing; kills the render race.
  * Does NOT lift the per-IP rate cap (that's edge-level, browser-independent).
  * Needs the "all-books" bookmaker BITMASK — the default/empty ``X0`` mask
    returns an empty feed ("no odds available from your selected bookmakers").
    The mask is a static per-region constant (DE egress default below);
    override via ``ODDSPORTAL_BOOKMAKER_BITMASK`` when scraping from another geo.

IO is injected (``fetch_text`` / ``fetch_bytes``) so the orchestration is unit
tested fully offline; the production wiring uses urllib (no browser needed for
the listing).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import gzip
import hashlib
import json
import logging
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit
import urllib.request

from Crypto.Cipher import AES

from oddsharvester.utils.constants import (
    MAX_CONSECUTIVE_PAGE_FAILURES,
    MAX_PAGINATION_PAGES,
)

logger = logging.getLogger("ListingAPI")

_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"

# --- Feed decryption (static bundle constants — see module docstring) ---------
_FEED_PASSPHRASE = b"J*8sQ!p$7aD_fR2yW@gHn*3bVp#sAdLd_k"
_FEED_SALT = b"5b9a8f2c3e6d1a4b7c8e9d0f1a2b3c4d"
_FEED_PBKDF2_ITERS = 1000
_FEED_KEY = hashlib.pbkdf2_hmac("sha256", _FEED_PASSPHRASE, _FEED_SALT, _FEED_PBKDF2_ITERS, dklen=32)

# The "all-books" bookmaker bitmask for a DE egress (captured from the live
# request the SPA sends). An empty/default mask returns an empty feed, so this
# must be sent. It's a per-region constant, NOT a crypto token — override for a
# different scrape geo via the env var.
_DEFAULT_BITMASK = "X0X0X0X0X0X0X16384X0X0X0X0X0X0X0X0X0X0X0X0X0X0X268468224X0X0X0X512X0X167772160X0X0X8"

# pageOutrightsVar = '{"id":"M1LNWYP7","sid":1,...}'  in the results HTML.
_IDENTITY_RE = re.compile(r"pageOutrightsVar\s*=\s*'([^']+)'")
# A match-page path: /football/<country>/<league>/<slug>-<8id>/ or /football/h2h/...
_MATCH_PATH_RE = re.compile(r"^/[^/]+/[^/]+/[^/]+/[^/]+-[A-Za-z0-9]{8}/?$|^/[^/]+/h2h/")

FetchText = Callable[[str, str | None], Awaitable[str]]
FetchBytes = Callable[[str, str | None], Awaitable[bytes]]


@dataclass
class LinkCollectionResult:  # mirrors OddsPortalScraper.LinkCollectionResult
    """Result of collecting match links — same shape the browser path returns."""

    links: list[str]
    successful_pages: int = 0
    failed_pages: list[int] | None = None

    def __post_init__(self) -> None:
        if self.failed_pages is None:
            self.failed_pages = []


@dataclass(frozen=True)
class ArchiveIdentity:
    sid: int
    tid: str


def bookmaker_bitmask() -> str:
    """The bookmaker bitmask to send (env override → DE default)."""
    return os.environ.get("ODDSPORTAL_BOOKMAKER_BITMASK", "").strip() or _DEFAULT_BITMASK


def decrypt_feed(raw: bytes) -> Any:
    """Decode an OddsPortal feed body → its JSON. Pure.

    Wire format: ``base64( base64(AES-CBC ciphertext) : <hex IV> )`` → PKCS7
    strip → (gzip) → JSON. Raises on a malformed/rotated blob — callers treat
    that as "fall back to the browser path", never a crash.

    Note (2026-06-11): a bare urllib request (no real browser session) is
    intermittently answered with a ~156-byte anti-bot **URL-echo stub**
    (``URL:/ajax-...``) instead of the feed; it's detected here and raised
    distinctly so the caller falls back rather than emits a confusing decode
    error. The robust production fetcher shares the browser session — see the
    ``fetch_bytes`` note on :func:`collect_links_via_api`."""
    if raw[:4] == b"URL:":
        raise ValueError("anti-bot URL-echo stub (no real feed — needs a browser session)")
    outer = base64.b64decode(raw).decode("ascii")
    b64cipher, hex_iv = outer.rsplit(":", 1)
    cipher = base64.b64decode(b64cipher)
    pt = AES.new(_FEED_KEY, AES.MODE_CBC, bytes.fromhex(hex_iv)).decrypt(cipher)
    pad = pt[-1]
    if 1 <= pad <= 16:
        pt = pt[:-pad]  # strip PKCS7
    if pt[:2] == b"\x1f\x8b":
        pt = gzip.decompress(pt)
    return json.loads(pt)


def parse_archive_identity(html: str) -> ArchiveIdentity:
    """Tournament id + sport id from the results HTML's ``pageOutrightsVar``.
    Pure. Raises ValueError when the marker is absent (page shape changed)."""
    m = _IDENTITY_RE.search(html)
    if not m:
        raise ValueError("pageOutrightsVar not found in results HTML")
    pv = json.loads(m.group(1))
    tid = pv.get("id")
    if not tid:
        raise ValueError(f"no tournament id in pageOutrightsVar: {pv!r}")
    return ArchiveIdentity(sid=int(pv.get("sid", 1)), tid=str(tid))


def build_archive_url(base_origin: str, ident: ArchiveIdentity, mask: str, page: int) -> str:
    """The archive AJAX feed URL for one page. Pure (cache-buster injected by
    the caller in production; fixed here so it's deterministic for tests — the
    server ignores its value)."""
    return f"{base_origin}/ajax-sport-country-tournament-archive_/{ident.sid}/{ident.tid}/{mask}/{page}/0/?_=1"


def iter_match_rows(decoded: Any) -> list[dict]:
    """Locate the match-row array inside a decoded archive feed. Pure.

    The feed nests as ``{"s":1,"d":{...}}``; the match list sits under ``d`` (the
    exact key has varied: ``rows`` / ``data`` / a numbered bucket). Rather than
    hard-code one path, find the first list of dicts whose rows look like
    matches (carry a participant/url-ish key). Returns [] when none is found."""
    match_keys = {"url", "home-name", "away-name", "home", "away", "name-home", "participants"}

    def walk(node: Any) -> list[dict] | None:
        if isinstance(node, list) and node and isinstance(node[0], dict):
            if match_keys & set(node[0].keys()):
                return node
            return None
        if isinstance(node, dict):
            for v in node.values():
                found = walk(v)
                if found is not None:
                    return found
        return None

    return walk(decoded) or []


def row_to_match_link(row: dict) -> str | None:
    """Convert one archive row → its match-link path (e.g.
    ``/football/cyprus/cyprus-league/team-a-team-b-xxxxxxxx/``), or None when
    the row carries no usable URL. Pure.

    Prefers a direct URL field on the row (the SPA needs one to render the
    anchor); normalises an absolute URL to a path and validates it against the
    match-page shape so a stray non-match anchor (standings/outrights) can never
    leak through. Field-name tolerant — OddsPortal has used several."""
    for key in ("url", "match-url", "matchUrl", "link", "mu"):
        val = row.get(key)
        if not val or not isinstance(val, str):
            continue
        parts = urlsplit(val)
        path = parts.path
        if not path.startswith("/"):
            path = "/" + path
        if not _MATCH_PATH_RE.match(path):
            continue
        if not path.endswith("/"):
            path += "/"
        # h2h match pages carry the match id in the URL FRAGMENT ("…/b-id/#<id>");
        # the SPA selects the specific match by that hash, so it must be preserved
        # — appended AFTER the path's trailing slash, never given a slash of its own.
        # (The old ``path + "/"`` ran past the fragment to ``…#<id>/``, corrupting
        # the hash so the page loaded no odds.)
        return f"{path}#{parts.fragment}" if parts.fragment else path
    return None


async def collect_links_via_api(
    *,
    base_url: str,
    fetch_text: FetchText,
    fetch_bytes: FetchBytes,
    mask: str | None = None,
    max_pages: int | None = None,
    request_delay: float = 0.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> LinkCollectionResult:
    """Collect every match link for a resolved results page via the feed.

    Fetches the results HTML once for the tournament id, then walks archive
    feed pages until one adds no new links (the same stop condition the browser
    path uses), bounded by ``max_pages`` / ``MAX_PAGINATION_PAGES``. A page that
    errors or won't decrypt is recorded and skipped; ``MAX_CONSECUTIVE_PAGE_FAILURES``
    in a row stops the walk. Raises only when the LISTING can't start at all
    (HTML fetch / identity parse fails) so the caller can fall back to the
    browser path; per-page faults degrade in place."""
    mask = mask or bookmaker_bitmask()
    origin = f"{urlsplit(base_url).scheme}://{urlsplit(base_url).netloc}"
    hard_cap = max_pages if max_pages else MAX_PAGINATION_PAGES

    html = await fetch_text(base_url, None)
    ident = parse_archive_identity(html)  # raises -> caller falls back to browser
    logger.info(f"API listing: tournament={ident.tid} sid={ident.sid} cap={hard_cap} pages")

    links: list[str] = []
    seen: set[str] = set()
    successful = 0
    failed: list[int] = []
    consecutive = 0

    for page in range(1, hard_cap + 1):
        url = build_archive_url(origin, ident, mask, page)
        try:
            body = await fetch_bytes(url, base_url)
            decoded = decrypt_feed(body)
            page_links = [link for row in iter_match_rows(decoded) if (link := row_to_match_link(row))]
        except Exception as exc:
            failed.append(page)
            consecutive += 1
            logger.warning(f"API listing page {page} failed: {exc}")
            if consecutive >= MAX_CONSECUTIVE_PAGE_FAILURES:
                logger.warning(f"{consecutive} consecutive API page failures — stopping at page {page}.")
                break
            continue

        consecutive = 0
        new = [link for link in page_links if link not in seen]
        seen.update(new)
        links.extend(new)
        successful += 1
        logger.info(f"API listing page {page}: {len(page_links)} links, {len(new)} new (total {len(links)})")
        if not new:
            logger.info(f"API listing page {page} added 0 new links — last page reached.")
            break
        if request_delay:
            await sleep(request_delay)
    else:
        logger.warning(f"API listing stopped at the hard cap of {hard_cap} pages.")

    return LinkCollectionResult(links=links, successful_pages=successful, failed_pages=failed)


# --- Default production IO (urllib; browser-free) -----------------------------
def _blocking_get(url: str, referer: str | None, *, xhr: bool, timeout: float) -> bytes:
    headers = {"User-Agent": _USER_AGENT, "Accept-Language": "en-GB"}
    if xhr:
        headers["X-Requested-With"] = "XMLHttpRequest"
        headers["Accept"] = "application/json, text/plain, */*"
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - https only, fixed host
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


async def urllib_fetch_text(url: str, referer: str | None) -> str:
    raw = await asyncio.to_thread(_blocking_get, url, referer, xhr=False, timeout=30.0)
    return raw.decode("utf-8", "replace")


async def urllib_fetch_bytes(url: str, referer: str | None) -> bytes:
    # Cache-buster so a stale intermediary can't serve an old page.
    sep = "&" if "?" in url else "?"
    return await asyncio.to_thread(
        _blocking_get, f"{url}{sep}_={int(time.time() * 1000)}", referer, xhr=True, timeout=30.0
    )
