from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import json
import random
from urllib.parse import urlsplit

from playwright.async_api import Page

from oddsharvester.core import listing_api
from oddsharvester.core.base_scraper import BaseScraper
from oddsharvester.core.odds_portal_selectors import OddsPortalSelectors
from oddsharvester.core.scrape_result import ScrapeResult, ScrapeStats
from oddsharvester.core.url_builder import URLBuilder
from oddsharvester.utils.bookies_filter_enum import BookiesFilter
from oddsharvester.utils.constants import (
    DEFAULT_REQUEST_DELAY_S,
    GOTO_TIMEOUT_LONG_MS,
    GOTO_TIMEOUT_MS,
    MAX_CONSECUTIVE_PAGE_FAILURES,
    MAX_PAGINATION_PAGES,
    ODDSPORTAL_BASE_URL,
    PAGE_COLLECTION_DELAY_MAX_MS,
    PAGE_COLLECTION_DELAY_MIN_MS,
)


def _url_path_key(url: str) -> str:
    """Normalized path of a URL for redirect comparison (trailing-slash safe)."""
    return urlsplit(url).path.rstrip("/")


def _load_resume_links(path: str) -> set[str]:
    """Path-keys of match links already captured in a ``--resume-from`` archive (a
    JSON array of fixture records, each with a ``match_link``). A missing or
    unreadable file yields the empty set, so a first pass resumes nothing and
    scrapes everything. Used to skip already-archived fixtures on capture-once
    targets."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    out: set[str] = set()
    for rec in data:
        if isinstance(rec, dict):
            link = rec.get("match_link")
            if isinstance(link, str) and link.strip():
                out.add(_url_path_key(link))
    return out


@dataclass
class LinkCollectionResult:
    """Result of collecting match links from pages."""

    links: list[str] = field(default_factory=list)
    successful_pages: int = 0
    failed_pages: list[int] = field(default_factory=list)

    @property
    def total_pages(self) -> int:
        return self.successful_pages + len(self.failed_pages)


class OddsPortalScraper(BaseScraper):
    """
    Main class that manages the scraping workflow from OddsPortal.
    """

    async def start_playwright(
        self,
        headless: bool = True,
        browser_user_agent: str | None = None,
        browser_locale_timezone: str | None = None,
        browser_timezone_id: str | None = None,
        proxy: dict[str, str] | None = None,
    ):
        """
        Initializes Playwright using PlaywrightManager.

        Args:
            headless (bool): Whether to run Playwright in headless mode.
            proxy (Optional[Dict[str, str]]): Proxy configuration if needed.
        """
        await self.playwright_manager.initialize(
            headless=headless,
            user_agent=browser_user_agent,
            locale=browser_locale_timezone,
            timezone_id=browser_timezone_id,
            proxy=proxy,
        )

    async def stop_playwright(self):
        """Stops Playwright and cleans up resources."""
        await self.playwright_manager.cleanup()

    async def scrape_historic(
        self,
        sport: str,
        league: str,
        season: str,
        markets: list[str] | None = None,
        scrape_odds_history: bool = False,
        target_bookmaker: str | None = None,
        max_pages: int | None = None,
        bookies_filter: BookiesFilter = BookiesFilter.ALL,
        period: Enum | None = None,
        request_delay: float = DEFAULT_REQUEST_DELAY_S,
        concurrent_scraping_task: int = 3,
        incremental_path: str | None = None,
        resume_from: str | None = None,
    ) -> ScrapeResult:
        """
        Scrapes historical odds data.

        Args:
            sport (str): The sport to scrape.
            league (str): The league to scrape.
            season (str): The season to scrape.
            markets (Optional[List[str]]): List of markets.
            scrape_odds_history (bool): Whether to scrape and attach odds history.
            target_bookmaker (str): If set, only scrape odds for this bookmaker.
            max_pages (Optional[int]): Maximum number of pages to scrape (default is None for all pages).

        Returns:
            ScrapeResult: Contains successful results, failed URLs, and statistics.
        """
        current_page = self.playwright_manager.page
        if not current_page:
            raise RuntimeError("Playwright has not been initialized. Call `start_playwright()` first.")

        url_candidates = URLBuilder.get_historic_matches_url_candidates(
            sport=sport, league=league, season=season, base_url=self.base_url
        )
        self.logger.info(f"Starting historic scraping for {sport} - {league} - {season}")
        self.logger.info(f"Candidate base URLs: {url_candidates}")
        self.logger.info(f"Max pages parameter: {max_pages}")

        # Probe the candidates and navigate to the first one OddsPortal serves
        self.logger.info("Step 1: Resolving the results URL...")
        base_url = await self._resolve_historic_results_url(page=current_page, candidates=url_candidates)
        await self._prepare_page_for_scraping(page=current_page)

        # Collect match links. Prefer the render-free encrypted-feed path when
        # enabled (kills the SPA render race; ~100x faster for the listing); on
        # ANY failure to read the feed, fall back to the browser DOM path so a
        # rotated key / changed feed shape degrades instead of breaking.
        self.logger.info("Step 2: Collecting match links from all pages...")
        link_result = None
        if self.use_api_listing:
            try:
                link_result = await self._collect_match_links_via_api(
                    base_url=base_url, max_pages=max_pages, request_delay=request_delay
                )
                self.logger.info(f"API listing collected {len(link_result.links)} match links (render-free).")
            except Exception as e:
                self.logger.warning(f"API listing failed ({e}); falling back to the browser path.")
                link_result = None
        if link_result is None:
            link_result = await self._collect_match_links(base_url=base_url, max_pages=max_pages)

        if link_result.failed_pages:
            self.logger.warning(f"Failed to collect links from pages: {link_result.failed_pages}")

        # Resume cursor (capture-once targets): drop links the ``resume_from`` archive
        # already holds, so each pass works the REMAINING fixtures instead of
        # re-scraping the same prefix every time (and timing out at the same place,
        # never reaching the tail). It is never set for in-place-refresh targets (a
        # running tournament), which must re-scrape to turn pre-match into closing odds.
        skipped_resume = 0
        if resume_from:
            already = _load_resume_links(resume_from)
            if already:
                discovered = len(link_result.links)
                link_result.links = [u for u in link_result.links if _url_path_key(u) not in already]
                skipped_resume = discovered - len(link_result.links)
                self.logger.info(
                    f"Resume: skipping {skipped_resume}/{discovered} already-archived "
                    f"links (resume_from={resume_from})."
                )
                # Discovery found links but the archive already holds every one of them:
                # nothing new this pass. Return a FLAGGED no-op (total_urls=0,
                # skipped_resume>0) so the caller distinguishes "caught up" from a
                # genuine empty/failed scrape (discovered==0).
                if discovered > 0 and not link_result.links:
                    self.logger.info("Resume: all discovered links already archived; nothing to do.")
                    return ScrapeResult(stats=ScrapeStats(skipped_resume=skipped_resume))

        # Extract odds from all collected links
        self.logger.info("Step 3: Extracting odds from collected match links...")
        self.logger.info(f"Total unique matches to process: {len(link_result.links)}")

        result = await self.extract_match_odds(
            sport=sport,
            match_links=link_result.links,
            markets=markets,
            scrape_odds_history=scrape_odds_history,
            target_bookmaker=target_bookmaker,
            concurrent_scraping_task=concurrent_scraping_task,
            preview_submarkets_only=self.preview_submarkets_only,
            bookies_filter=bookies_filter,
            period=period,
            request_delay=request_delay,
            incremental_path=incremental_path,
        )
        result.stats.skipped_resume = skipped_resume
        return result

    async def scrape_upcoming(
        self,
        sport: str,
        date: str,
        league: str | None = None,
        markets: list[str] | None = None,
        scrape_odds_history: bool = False,
        target_bookmaker: str | None = None,
        bookies_filter: BookiesFilter = BookiesFilter.ALL,
        period: Enum | None = None,
        request_delay: float = DEFAULT_REQUEST_DELAY_S,
        concurrent_scraping_task: int = 3,
        include_started: bool = False,
    ) -> ScrapeResult:
        """
        Scrapes upcoming match odds.

        Args:
            sport (str): The sport to scrape.
            date (str): The date to scrape.
            league (Optional[str]): The league to scrape.
            markets (Optional[List[str]]): List of markets.
            scrape_odds_history (bool): Whether to scrape and attach odds history.
            target_bookmaker (str): If set, only scrape odds for this bookmaker.
            include_started (bool): If True, also return matches that have
                already started or finished. Default False keeps the listing
                page's true "upcoming" semantics (GitHub issue #58).

        Returns:
            ScrapeResult: Contains successful results, failed URLs, and statistics.
        """
        current_page = self.playwright_manager.page
        if not current_page:
            raise RuntimeError("Playwright has not been initialized. Call `start_playwright()` first.")

        url = URLBuilder.get_upcoming_matches_url(sport=sport, date=date, league=league, base_url=self.base_url)
        self.logger.info(f"Fetching upcoming odds from {url}")

        await current_page.goto(url, timeout=GOTO_TIMEOUT_MS, wait_until="domcontentloaded")
        await self._prepare_page_for_scraping(page=current_page)

        # Explicitly wait for the SPA to render rows before scrolling/extracting
        await self.wait_for_match_content(page=current_page)

        # Scroll to load all matches due to lazy loading
        self.logger.info("Scrolling page to load all upcoming matches...")
        await self.scroller.scroll_until_loaded(
            page=current_page,
            timeout=30,
            scroll_pause_time=2,
            max_scroll_attempts=3,
            content_check_selector=OddsPortalSelectors.EVENT_ROW_CSS,
        )

        # League page shows all upcoming dates; when a specific date is requested,
        # post-filter links by the date-header rendered above each row group.
        date_filter = None
        if league and date:
            try:
                date_filter = datetime.strptime(date, "%Y%m%d").date()
                self.logger.info(f"Applying date filter for league page: {date_filter.isoformat()}")
            except ValueError:
                self.logger.warning(f"Could not parse date '{date}' for filtering; returning all league matches.")

        match_links = await self.extract_match_links(
            page=current_page,
            date_filter=date_filter,
            skip_started=not include_started,
        )

        if not match_links:
            self.logger.warning("No match links found for upcoming matches.")
            return ScrapeResult()

        return await self.extract_match_odds(
            sport=sport,
            match_links=match_links,
            markets=markets,
            scrape_odds_history=scrape_odds_history,
            target_bookmaker=target_bookmaker,
            concurrent_scraping_task=concurrent_scraping_task,
            preview_submarkets_only=self.preview_submarkets_only,
            bookies_filter=bookies_filter,
            period=period,
            request_delay=request_delay,
        )

    async def scrape_matches(
        self,
        match_links: list[str],
        sport: str,
        markets: list[str] | None = None,
        scrape_odds_history: bool = False,
        target_bookmaker: str | None = None,
        bookies_filter: BookiesFilter = BookiesFilter.ALL,
        period: Enum | None = None,
        request_delay: float = DEFAULT_REQUEST_DELAY_S,
        concurrent_scraping_task: int = 3,
    ) -> ScrapeResult:
        """
        Scrapes match odds from a list of specific match URLs.

        Args:
            match_links (List[str]): List of URLs of matches to scrape.
            sport (str): The sport to scrape.
            markets (List[str] | None): List of betting markets to scrape. Defaults to None.
            scrape_odds_history (bool): Whether to scrape and attach odds history.
            target_bookmaker (str): If set, only scrape odds for this bookmaker.

        Returns:
            ScrapeResult: Contains successful results, failed URLs, and statistics.
        """
        current_page = self.playwright_manager.page
        if not current_page:
            raise RuntimeError("Playwright has not been initialized. Call `start_playwright()` first.")

        await current_page.goto(ODDSPORTAL_BASE_URL, timeout=GOTO_TIMEOUT_LONG_MS, wait_until="domcontentloaded")
        await self._prepare_page_for_scraping(page=current_page)
        return await self.extract_match_odds(
            sport=sport,
            match_links=match_links,
            markets=markets,
            scrape_odds_history=scrape_odds_history,
            target_bookmaker=target_bookmaker,
            concurrent_scraping_task=concurrent_scraping_task,
            preview_submarkets_only=self.preview_submarkets_only,
            bookies_filter=bookies_filter,
            period=period,
            request_delay=request_delay,
        )

    async def _prepare_page_for_scraping(self, page: Page):
        """
        Prepares the Playwright page for scraping by setting odds format and dismissing banners.

        Args:
            page: Playwright page instance.
        """
        await self.set_odds_format(page=page)
        await self.cookie_dismisser.dismiss(page=page)

    async def _resolve_historic_results_url(self, page: Page, candidates: list[str]) -> str:
        """
        Probe candidate results URLs in order; return the first one OddsPortal serves.

        OddsPortal answers a missing season archive with a 404 or a redirect
        to the bare league URL, so trust the *response* — not the calendar —
        to decide between the suffixed archive URL and the bare URL (see
        URLBuilder.get_historic_matches_url_candidates). The page is left on
        the resolved URL.

        Args:
            page: Playwright page instance used for probing.
            candidates (List[str]): Candidate URLs, most specific first.

        Returns:
            str: The first candidate that responds without a 404 or redirect.

        Raises:
            ValueError: When no candidate is served (wrong league slug or a
                season OddsPortal never archived).
        """
        last_failure: str | None = None

        for candidate in candidates:
            self.logger.info(f"Probing results URL: {candidate}")
            response = await page.goto(candidate, timeout=GOTO_TIMEOUT_MS, wait_until="domcontentloaded")

            status = response.status if response else None
            final_url = response.url if response else None

            if status is not None and status >= 400:
                last_failure = f"HTTP {status} for {candidate}"
                self.logger.warning(f"Results URL probe failed: {last_failure}")
                continue

            if final_url and _url_path_key(final_url) != _url_path_key(candidate):
                last_failure = f"{candidate} redirected to {final_url}"
                self.logger.warning(f"Results URL probe failed: {last_failure}")
                continue

            self.logger.info(f"Resolved results URL: {candidate}")
            return candidate

        raise ValueError(f"No results URL is served by OddsPortal (tried {candidates}; last failure: {last_failure})")

    async def _collect_match_links(self, base_url: str, max_pages: int | None) -> LinkCollectionResult:
        """
        Collects match links by walking ``#/page/N`` fragments sequentially.

        The pagination widget is rendered client-side and is flaky ("Found 0
        pagination links" on pages that paginate), so its DOM is not trusted
        at all: pages are visited in order until a page contributes 0 new
        links. ``max_pages`` (or the MAX_PAGINATION_PAGES safety cap) bounds
        the walk; repeated consecutive failures stop it early.

        Args:
            base_url (str): The resolved URL of the historic results page.
            max_pages (Optional[int]): Hard cap on pages to visit.

        Returns:
            LinkCollectionResult: Contains links found and tracking of successful/failed pages.
        """
        hard_cap = max_pages if max_pages else MAX_PAGINATION_PAGES
        self.logger.info(f"Collecting match links page-by-page (hard cap: {hard_cap} pages)")

        result = LinkCollectionResult()
        seen: set[str] = set()
        consecutive_failures = 0

        for page_number in range(1, hard_cap + 1):
            self.logger.info(f"Processing page {page_number} (cap: {hard_cap})")

            try:
                links = await self._collect_links_from_page(base_url=base_url, page_number=page_number)
            except Exception as e:
                result.failed_pages.append(page_number)
                consecutive_failures += 1
                self.logger.error(f"Error processing page {page_number}: {e}")
                if consecutive_failures >= MAX_CONSECUTIVE_PAGE_FAILURES:
                    self.logger.warning(
                        f"{consecutive_failures} consecutive page failures — stopping at page {page_number}."
                    )
                    break
                continue

            consecutive_failures = 0
            new_links = [link for link in links if link not in seen]
            seen.update(new_links)
            result.links.extend(new_links)
            result.successful_pages += 1
            self.logger.info(
                f"Page {page_number}: {len(links)} links, {len(new_links)} new (running total: {len(result.links)})"
            )

            if not new_links:
                self.logger.info(f"Page {page_number} added 0 new links — last results page reached.")
                break
        else:
            self.logger.warning(f"Stopped at the hard cap of {hard_cap} pages; later pages (if any) were not visited.")

        self.logger.info("Collection Summary:")
        self.logger.info(f"   - Successful pages: {result.successful_pages}")
        self.logger.info(f"   - Failed pages: {len(result.failed_pages)}")
        self.logger.info(f"   - Unique links: {len(result.links)}")

        if result.failed_pages:
            self.logger.warning(f"Failed to collect links from pages: {result.failed_pages}")

        return result

    async def _collect_match_links_via_api(
        self, base_url: str, max_pages: int | None, request_delay: float
    ) -> LinkCollectionResult:
        """Render-free match-link collection via the encrypted AJAX feed
        (``core.listing_api``). Returns the same ``LinkCollectionResult`` the
        browser path produces; raises if the listing can't start (caller falls
        back to the browser). No Playwright — plain urllib, so it can't hit the
        SPA render race."""
        api_result = await listing_api.collect_links_via_api(
            base_url=base_url,
            fetch_text=listing_api.urllib_fetch_text,
            fetch_bytes=listing_api.urllib_fetch_bytes,
            max_pages=max_pages,
            request_delay=request_delay,
        )
        # The feed yields ROOT-RELATIVE match paths (e.g. "/football/h2h/a/b/#id").
        # The per-match scraper navigates each with Page.goto, which rejects a bare
        # path as an "invalid URL" — so make them ABSOLUTE the same way the browser
        # link path does ("{base_url or ODDSPORTAL_BASE_URL}{href}"). Without this,
        # every API-listed match failed navigation (observed live 2026-06-21:
        # "Cannot navigate to invalid URL", 50/50 permanent).
        origin = self.base_url or ODDSPORTAL_BASE_URL
        links = [link if link.startswith("http") else f"{origin}{link}" for link in api_result.links]
        return LinkCollectionResult(
            links=links,
            successful_pages=api_result.successful_pages,
            failed_pages=list(api_result.failed_pages or []),
        )

    async def _collect_links_from_page(self, base_url: str, page_number: int) -> list[str]:
        """
        Open one results page in a fresh tab and extract its match links.

        Navigates to ``{base_url}#/page/N``, waits explicitly for the SPA to
        render listing content (event rows or match-shaped anchors), scrolls
        until the row count stabilizes, then extracts links. The tab is always
        closed. Exceptions propagate to the caller for failure accounting.
        """
        tab = await self.playwright_manager.context.new_page()
        try:
            page_url = f"{base_url}#/page/{page_number}"
            self.logger.info(f"Navigating to: {page_url}")
            await tab.goto(page_url, timeout=GOTO_TIMEOUT_MS, wait_until="domcontentloaded")
            delay = random.randint(PAGE_COLLECTION_DELAY_MIN_MS, PAGE_COLLECTION_DELAY_MAX_MS)  # noqa: S311
            self.logger.debug(f"Waiting {delay}ms before processing...")
            await tab.wait_for_timeout(delay)

            # Explicit wait: rows render well after domcontentloaded; the timed
            # delay alone raced the render (0 links one run, 50 the next).
            await self.wait_for_match_content(page=tab)

            self.logger.info(f"Scrolling page {page_number} to load all matches...")
            scroll_success = await self.scroller.scroll_until_loaded(
                page=tab,
                timeout=30,
                scroll_pause_time=2,
                max_scroll_attempts=3,
                content_check_selector=OddsPortalSelectors.EVENT_ROW_CSS,
            )

            if scroll_success:
                self.logger.debug(f"Successfully scrolled page {page_number}")
            else:
                self.logger.warning(f"Scrolling may not have completed for page {page_number}")

            self.logger.info(f"Extracting match links from page {page_number}...")
            return await self.extract_match_links(page=tab)

        finally:
            await tab.close()
            self.logger.debug(f"Closed tab for page {page_number}")
