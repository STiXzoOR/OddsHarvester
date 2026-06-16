from datetime import date
import json
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from playwright.async_api import Browser, BrowserContext, Page
import pytest

from oddsharvester.core.odds_portal_market_extractor import OddsPortalMarketExtractor
from oddsharvester.core.odds_portal_scraper import LinkCollectionResult, OddsPortalScraper
from oddsharvester.core.playwright_manager import PlaywrightManager
from oddsharvester.core.scrape_result import ScrapeResult, ScrapeStats
from oddsharvester.utils.constants import GOTO_TIMEOUT_LONG_MS, MAX_PAGINATION_PAGES


@pytest.fixture
def setup_scraper_mocks():
    """Setup common mocks for the OddsPortalScraper tests."""
    # Create mocks for dependencies
    playwright_manager_mock = MagicMock(spec=PlaywrightManager)
    market_extractor_mock = MagicMock(spec=OddsPortalMarketExtractor)

    # Setup page and context mocks
    page_mock = AsyncMock(spec=Page)
    context_mock = AsyncMock(spec=BrowserContext)
    browser_mock = AsyncMock(spec=Browser)

    # Configure playwright manager mock
    playwright_manager_mock.initialize = AsyncMock()
    playwright_manager_mock.cleanup = AsyncMock()
    playwright_manager_mock.page = page_mock
    playwright_manager_mock.context = context_mock
    playwright_manager_mock.browser = browser_mock

    cookie_dismisser_mock = AsyncMock()

    # Create scraper instance with mocks
    scraper = OddsPortalScraper(
        playwright_manager=playwright_manager_mock,
        market_extractor=market_extractor_mock,
        scroller=AsyncMock(),
        cookie_dismisser=cookie_dismisser_mock,
        selection_manager=AsyncMock(),
    )

    return {
        "scraper": scraper,
        "playwright_manager_mock": playwright_manager_mock,
        "market_extractor_mock": market_extractor_mock,
        "cookie_dismisser_mock": cookie_dismisser_mock,
        "page_mock": page_mock,
        "context_mock": context_mock,
        "browser_mock": browser_mock,
    }


@pytest.mark.asyncio
async def test_start_playwright(setup_scraper_mocks):
    """Test initializing Playwright with various options."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]

    # Test with default parameters
    await scraper.start_playwright()
    mocks["playwright_manager_mock"].initialize.assert_called_once_with(
        headless=True, user_agent=None, locale=None, timezone_id=None, proxy=None
    )

    # Reset the mock and test with custom parameters
    mocks["playwright_manager_mock"].initialize.reset_mock()

    custom_user_agent = "Mozilla/5.0 CustomAgent"
    custom_locale = "en-US"
    custom_timezone = "Europe/London"
    proxy_config = {"server": "http://proxy.example.com:8080"}

    await scraper.start_playwright(
        headless=False,
        browser_user_agent=custom_user_agent,
        browser_locale_timezone=custom_locale,
        browser_timezone_id=custom_timezone,
        proxy=proxy_config,
    )

    mocks["playwright_manager_mock"].initialize.assert_called_once_with(
        headless=False,
        user_agent=custom_user_agent,
        locale=custom_locale,
        timezone_id=custom_timezone,
        proxy=proxy_config,
    )


@pytest.mark.asyncio
async def test_stop_playwright(setup_scraper_mocks):
    """Test stopping Playwright."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]

    await scraper.stop_playwright()
    mocks["playwright_manager_mock"].cleanup.assert_called_once()


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_historic(url_builder_mock, setup_scraper_mocks):
    """Test scraping historic odds data."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    page_mock = mocks["page_mock"]

    # Mock the URLBuilder candidates (suffixed archive first, bare fallback)
    candidates = [
        "https://oddsportal.com/football/england/premier-league-2023/results/",
        "https://oddsportal.com/football/england/premier-league/results/",
    ]
    url_builder_mock.get_historic_matches_url_candidates.return_value = candidates

    # Mock the probe and _collect_match_links methods
    scraper._resolve_historic_results_url = AsyncMock(return_value=candidates[0])
    link_result = LinkCollectionResult(
        links=["https://oddsportal.com/match1", "https://oddsportal.com/match2"],
        successful_pages=2,
        failed_pages=[],
    )
    scraper._collect_match_links = AsyncMock(return_value=link_result)

    # Mock extract_match_odds to return ScrapeResult
    mock_scrape_result = ScrapeResult(
        success=[{"match": "data1"}, {"match": "data2"}],
        failed=[],
        partial=[],
        stats=ScrapeStats(total_urls=2, successful=2, failed=0, partial=0),
    )
    scraper.extract_match_odds = AsyncMock(return_value=mock_scrape_result)
    scraper._prepare_page_for_scraping = AsyncMock()

    # Call the method under test
    result = await scraper.scrape_historic(
        sport="football",
        league="premier-league",
        season="2023",
        markets=["1x2"],
        scrape_odds_history=True,
        target_bookmaker="bet365",
        max_pages=2,
    )

    # Verify the interactions
    url_builder_mock.get_historic_matches_url_candidates.assert_called_once_with(
        sport="football", league="premier-league", season="2023", base_url=None
    )
    scraper._resolve_historic_results_url.assert_called_once_with(page=page_mock, candidates=candidates)
    scraper._prepare_page_for_scraping.assert_called_once_with(page=page_mock)
    scraper._collect_match_links.assert_called_once_with(base_url=candidates[0], max_pages=2)
    scraper.extract_match_odds.assert_called_once_with(
        sport="football",
        match_links=["https://oddsportal.com/match1", "https://oddsportal.com/match2"],
        markets=["1x2"],
        scrape_odds_history=True,
        target_bookmaker="bet365",
        concurrent_scraping_task=ANY,
        preview_submarkets_only=False,
        bookies_filter=ANY,
        period=ANY,
        request_delay=ANY,
        incremental_path=None,
    )

    # Verify the result is a ScrapeResult
    assert isinstance(result, ScrapeResult)
    assert len(result.success) == 2
    assert result.stats.successful == 2


def test_load_resume_links(tmp_path):
    """Resume archive -> set of path-keyed match links (trailing-slash safe);
    missing/non-list file -> empty set so a first pass resumes nothing."""
    from oddsharvester.core.odds_portal_scraper import _load_resume_links

    arc = tmp_path / "archive.json"
    arc.write_text(
        json.dumps(
            [
                {"match_link": "https://oddsportal.com/match1/"},  # trailing slash
                {"match_link": "https://oddsportal.com/match2"},
                {"no_link": True},  # ignored
            ]
        )
    )
    assert _load_resume_links(str(arc)) == {"/match1", "/match2"}
    assert _load_resume_links(str(tmp_path / "absent.json")) == set()
    bad = tmp_path / "bad.json"
    bad.write_text("{}")  # non-list -> empty
    assert _load_resume_links(str(bad)) == set()


def _resume_scraper(setup_scraper_mocks, url_builder_mock, links):
    """A scrape_historic harness primed with `links` discovered, extract mocked."""
    scraper = setup_scraper_mocks["scraper"]
    candidates = ["https://oddsportal.com/football/x/results/"]
    url_builder_mock.get_historic_matches_url_candidates.return_value = candidates
    scraper._resolve_historic_results_url = AsyncMock(return_value=candidates[0])
    scraper._collect_match_links = AsyncMock(
        return_value=LinkCollectionResult(links=list(links), successful_pages=1, failed_pages=[])
    )
    scraper._prepare_page_for_scraping = AsyncMock()
    return scraper


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_historic_resume_skips_archived_links(url_builder_mock, setup_scraper_mocks, tmp_path):
    """resume_from drops links the archive already holds; only the rest are scraped,
    and the count of skipped links is surfaced on the result."""
    links = ["https://oddsportal.com/match1", "https://oddsportal.com/match2"]
    scraper = _resume_scraper(setup_scraper_mocks, url_builder_mock, links)
    scraper.extract_match_odds = AsyncMock(
        return_value=ScrapeResult(success=[{"match": "2"}], stats=ScrapeStats(total_urls=1, successful=1))
    )
    arc = tmp_path / "archive.json"
    arc.write_text(json.dumps([{"match_link": "https://oddsportal.com/match1"}]))

    result = await scraper.scrape_historic(sport="football", league="x", season="2024", resume_from=str(arc))

    assert scraper.extract_match_odds.call_args.kwargs["match_links"] == ["https://oddsportal.com/match2"]
    assert result.stats.skipped_resume == 1


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_historic_resume_all_archived_is_noop(url_builder_mock, setup_scraper_mocks, tmp_path):
    """Every discovered link already archived -> scrape_historic short-circuits:
    extract is never called and the result is a FLAGGED no-op (skipped_resume>0,
    total_urls==0), distinct from a genuine empty scrape."""
    links = ["https://oddsportal.com/match1", "https://oddsportal.com/match2"]
    scraper = _resume_scraper(setup_scraper_mocks, url_builder_mock, links)
    scraper.extract_match_odds = AsyncMock()
    arc = tmp_path / "archive.json"
    arc.write_text(json.dumps([{"match_link": link} for link in links]))

    result = await scraper.scrape_historic(sport="football", league="x", season="2024", resume_from=str(arc))

    scraper.extract_match_odds.assert_not_called()
    assert result.stats.total_urls == 0
    assert result.stats.skipped_resume == 2
    assert result.success == []


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_upcoming(url_builder_mock, setup_scraper_mocks):
    """Test scraping upcoming matches odds data."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    page_mock = mocks["page_mock"]

    # Mock the URLBuilder
    url_builder_mock.get_upcoming_matches_url.return_value = (
        "https://oddsportal.com/football/england/premier-league/matches/20230601"
    )

    # Mock methods
    scraper._prepare_page_for_scraping = AsyncMock()
    scraper.extract_match_links = AsyncMock(
        return_value=["https://oddsportal.com/match1", "https://oddsportal.com/match2"]
    )

    # Mock extract_match_odds to return ScrapeResult
    mock_scrape_result = ScrapeResult(
        success=[{"match": "data1"}, {"match": "data2"}],
        failed=[],
        partial=[],
        stats=ScrapeStats(total_urls=2, successful=2, failed=0, partial=0),
    )
    scraper.extract_match_odds = AsyncMock(return_value=mock_scrape_result)

    # Call the method under test
    result = await scraper.scrape_upcoming(
        sport="football",
        date="20260601",
        league="premier-league",
        markets=["1x2", "over_under"],
        scrape_odds_history=False,
    )

    # Verify the interactions
    url_builder_mock.get_upcoming_matches_url.assert_called_once_with(
        sport="football", date="20260601", league="premier-league", base_url=None
    )
    page_mock.goto.assert_called_once()
    scraper._prepare_page_for_scraping.assert_called_once_with(page=page_mock)
    scraper.extract_match_links.assert_called_once()
    _, extract_kwargs = scraper.extract_match_links.call_args
    assert extract_kwargs["page"] is page_mock
    assert extract_kwargs["date_filter"] == date(2026, 6, 1)
    scraper.extract_match_odds.assert_called_once_with(
        sport="football",
        match_links=["https://oddsportal.com/match1", "https://oddsportal.com/match2"],
        markets=["1x2", "over_under"],
        scrape_odds_history=False,
        target_bookmaker=None,
        concurrent_scraping_task=ANY,
        preview_submarkets_only=False,
        bookies_filter=ANY,
        period=ANY,
        request_delay=ANY,
    )

    # Verify the result is a ScrapeResult
    assert isinstance(result, ScrapeResult)
    assert len(result.success) == 2
    assert result.stats.successful == 2


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.ODDSPORTAL_BASE_URL", "https://oddsportal.com")
async def test_scrape_matches(setup_scraper_mocks):
    """Test scraping specific match links."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    page_mock = mocks["page_mock"]

    # Mock methods
    scraper._prepare_page_for_scraping = AsyncMock()

    # Mock extract_match_odds to return ScrapeResult
    mock_scrape_result = ScrapeResult(
        success=[{"match": "data1"}, {"match": "data2"}],
        failed=[],
        partial=[],
        stats=ScrapeStats(total_urls=2, successful=2, failed=0, partial=0),
    )
    scraper.extract_match_odds = AsyncMock(return_value=mock_scrape_result)

    match_links = ["https://oddsportal.com/match1", "https://oddsportal.com/match2"]

    # Call the method under test
    result = await scraper.scrape_matches(
        match_links=match_links, sport="tennis", markets=["1x2"], scrape_odds_history=True, target_bookmaker="bwin"
    )

    # Verify the interactions
    page_mock.goto.assert_called_once_with(
        "https://oddsportal.com", timeout=GOTO_TIMEOUT_LONG_MS, wait_until="domcontentloaded"
    )
    scraper._prepare_page_for_scraping.assert_called_once_with(page=page_mock)
    scraper.extract_match_odds.assert_called_once_with(
        sport="tennis",
        match_links=match_links,
        markets=["1x2"],
        scrape_odds_history=True,
        target_bookmaker="bwin",
        concurrent_scraping_task=3,
        preview_submarkets_only=False,
        bookies_filter=ANY,
        period=ANY,
        request_delay=ANY,
    )

    # Verify the result is a ScrapeResult
    assert isinstance(result, ScrapeResult)
    assert len(result.success) == 2
    assert result.stats.successful == 2


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_upcoming_forwards_concurrent_scraping_task(url_builder_mock, setup_scraper_mocks):
    """scrape_upcoming must forward concurrent_scraping_task to extract_match_odds (issue #64)."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]

    url_builder_mock.get_upcoming_matches_url.return_value = "https://oddsportal.com/football/matches/20260601"
    scraper._prepare_page_for_scraping = AsyncMock()
    scraper.extract_match_links = AsyncMock(return_value=["https://oddsportal.com/m1"])
    scraper.extract_match_odds = AsyncMock(return_value=ScrapeResult())

    await scraper.scrape_upcoming(sport="football", date="20260601", concurrent_scraping_task=10)

    assert scraper.extract_match_odds.call_args.kwargs.get("concurrent_scraping_task") == 10


@pytest.mark.asyncio
@patch("oddsharvester.core.odds_portal_scraper.URLBuilder")
async def test_scrape_historic_forwards_concurrent_scraping_task(url_builder_mock, setup_scraper_mocks):
    """scrape_historic must forward concurrent_scraping_task to extract_match_odds (issue #64)."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]

    url = "https://oddsportal.com/football/england/premier-league-2024/results/"
    url_builder_mock.get_historic_matches_url_candidates.return_value = [url]
    scraper._resolve_historic_results_url = AsyncMock(return_value=url)
    scraper._prepare_page_for_scraping = AsyncMock()
    scraper._collect_match_links = AsyncMock(
        return_value=LinkCollectionResult(links=["https://oddsportal.com/m1"], successful_pages=1, failed_pages=[])
    )
    scraper.extract_match_odds = AsyncMock(return_value=ScrapeResult())

    await scraper.scrape_historic(sport="football", league="premier-league", season="2024", concurrent_scraping_task=7)

    assert scraper.extract_match_odds.call_args.kwargs.get("concurrent_scraping_task") == 7


@pytest.mark.asyncio
async def test_prepare_page_for_scraping(setup_scraper_mocks):
    """Test preparing the page for scraping."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    page_mock = mocks["page_mock"]

    # Mock methods
    scraper.set_odds_format = AsyncMock()

    # Call the method under test
    await scraper._prepare_page_for_scraping(page=page_mock)

    # Verify the interactions
    scraper.set_odds_format.assert_called_once_with(page=page_mock)
    mocks["cookie_dismisser_mock"].dismiss.assert_called_once_with(page=page_mock)


def _setup_collection_tab(mocks):
    """Create a mock tab wired into the context for _collect_match_links tests."""
    tab_mock = AsyncMock(spec=Page)
    tab_mock.goto = AsyncMock()
    tab_mock.wait_for_timeout = AsyncMock()
    tab_mock.close = AsyncMock()
    mocks["context_mock"].new_page.return_value = tab_mock
    scraper = mocks["scraper"]
    scraper.wait_for_match_content = AsyncMock(return_value=True)
    return tab_mock


@pytest.mark.asyncio
async def test_collect_match_links_stops_when_page_adds_no_new_links(setup_scraper_mocks):
    """The walk doesn't trust the pagination widget: it visits #/page/N in
    order and stops on the first page that contributes 0 new links (an
    out-of-range fragment re-renders the last page, so everything dedupes)."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    scraper.extract_match_links = AsyncMock(
        side_effect=[
            ["https://oddsportal.com/match1", "https://oddsportal.com/match2"],
            ["https://oddsportal.com/match2", "https://oddsportal.com/match3"],
            ["https://oddsportal.com/match2", "https://oddsportal.com/match3"],  # nothing new -> stop
        ]
    )

    result = await scraper._collect_match_links(
        base_url="https://oddsportal.com/football/england/premier-league-2023/results/", max_pages=None
    )

    assert isinstance(result, LinkCollectionResult)
    assert result.links == [
        "https://oddsportal.com/match1",
        "https://oddsportal.com/match2",
        "https://oddsportal.com/match3",
    ]
    assert result.successful_pages == 3
    assert result.failed_pages == []
    # Pages visited in order via #/page/N fragments, then the walk stopped
    goto_urls = [call.args[0] for call in tab_mock.goto.call_args_list]
    assert goto_urls == [
        "https://oddsportal.com/football/england/premier-league-2023/results/#/page/1",
        "https://oddsportal.com/football/england/premier-league-2023/results/#/page/2",
        "https://oddsportal.com/football/england/premier-league-2023/results/#/page/3",
    ]
    assert tab_mock.close.call_count == 3


@pytest.mark.asyncio
async def test_collect_match_links_empty_first_page_stops_immediately(setup_scraper_mocks):
    """An empty page 1 (wrong/empty season URL) ends the walk with 0 links."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    scraper.extract_match_links = AsyncMock(return_value=[])

    result = await scraper._collect_match_links(base_url="https://oddsportal.com/x/y/results/", max_pages=None)

    assert result.links == []
    assert result.successful_pages == 1
    assert tab_mock.goto.call_count == 1


@pytest.mark.asyncio
async def test_collect_match_links_max_pages_is_a_hard_cap(setup_scraper_mocks):
    """--max-pages caps the walk even while every page keeps adding new links."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    counter = {"n": 0}

    async def unique_links_every_page(page):
        counter["n"] += 1
        return [f"https://oddsportal.com/match{counter['n']}"]

    scraper.extract_match_links = AsyncMock(side_effect=unique_links_every_page)

    result = await scraper._collect_match_links(base_url="https://oddsportal.com/x/y/results/", max_pages=3)

    assert tab_mock.goto.call_count == 3
    assert result.successful_pages == 3
    assert len(result.links) == 3


@pytest.mark.asyncio
async def test_collect_match_links_default_cap_is_safety_constant(setup_scraper_mocks):
    """Without --max-pages, MAX_PAGINATION_PAGES bounds a never-ending walk."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    counter = {"n": 0}

    async def unique_links_every_page(page):
        counter["n"] += 1
        return [f"https://oddsportal.com/match{counter['n']}"]

    scraper.extract_match_links = AsyncMock(side_effect=unique_links_every_page)

    result = await scraper._collect_match_links(base_url="https://oddsportal.com/x/y/results/", max_pages=None)

    assert tab_mock.goto.call_count == MAX_PAGINATION_PAGES
    assert len(result.links) == MAX_PAGINATION_PAGES


@pytest.mark.asyncio
async def test_collect_match_links_single_failed_page_does_not_stop_walk(setup_scraper_mocks):
    """One failed page is recorded and skipped; the walk continues (a
    transient failure must not truncate the season)."""
    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    scraper.extract_match_links = AsyncMock(
        side_effect=[
            ["https://oddsportal.com/match1"],
            Exception("Page error"),
            ["https://oddsportal.com/match2"],
            ["https://oddsportal.com/match2"],  # nothing new -> stop
        ]
    )

    result = await scraper._collect_match_links(base_url="https://oddsportal.com/x/y/results/", max_pages=None)

    assert result.links == ["https://oddsportal.com/match1", "https://oddsportal.com/match2"]
    assert result.successful_pages == 3
    assert result.failed_pages == [2]
    assert tab_mock.close.call_count == 4  # Should still close tabs even after error


@pytest.mark.asyncio
async def test_collect_match_links_stops_after_consecutive_failures(setup_scraper_mocks):
    """Consecutive page failures (site down / blocked) stop the walk early
    instead of marching to the hard cap."""
    from oddsharvester.utils.constants import MAX_CONSECUTIVE_PAGE_FAILURES

    mocks = setup_scraper_mocks
    scraper = mocks["scraper"]
    tab_mock = _setup_collection_tab(mocks)

    scraper.extract_match_links = AsyncMock(side_effect=Exception("Page error"))

    result = await scraper._collect_match_links(base_url="https://oddsportal.com/x/y/results/", max_pages=None)

    assert result.links == []
    assert result.successful_pages == 0
    assert result.failed_pages == list(range(1, MAX_CONSECUTIVE_PAGE_FAILURES + 1))
    assert tab_mock.goto.call_count == MAX_CONSECUTIVE_PAGE_FAILURES


# -- _resolve_historic_results_url (plans/006 P5) ------------------------------


class _FakeResponse:
    """Minimal stand-in for a Playwright Response (status + final URL)."""

    def __init__(self, status: int, url: str):
        self.status = status
        self.url = url


class TestResolveHistoricResultsUrl:
    SUFFIXED = "https://www.oddsportal.com/football/cyprus/cyprus-league-2025-2026/results/"
    BARE = "https://www.oddsportal.com/football/cyprus/cyprus-league/results/"

    @pytest.fixture
    def scraper(self, setup_scraper_mocks):
        return setup_scraper_mocks["scraper"]

    @pytest.fixture
    def page_mock(self, setup_scraper_mocks):
        return setup_scraper_mocks["page_mock"]

    @pytest.mark.asyncio
    async def test_first_candidate_served_is_used(self, scraper, page_mock):
        """An archived season: the suffixed URL answers 200 and wins."""
        page_mock.goto = AsyncMock(return_value=_FakeResponse(200, self.SUFFIXED))

        resolved = await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED, self.BARE])

        assert resolved == self.SUFFIXED
        assert page_mock.goto.call_count == 1

    @pytest.mark.asyncio
    async def test_404_falls_back_to_next_candidate(self, scraper, page_mock):
        """An in-progress season: the archive 404s, the bare URL serves it."""
        page_mock.goto = AsyncMock(
            side_effect=[_FakeResponse(404, self.SUFFIXED), _FakeResponse(200, self.BARE)],
        )

        resolved = await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED, self.BARE])

        assert resolved == self.BARE
        assert page_mock.goto.call_count == 2

    @pytest.mark.asyncio
    async def test_redirect_to_bare_falls_back(self, scraper, page_mock):
        """OddsPortal sometimes redirects a missing archive to the bare URL
        instead of 404ing — the redirect is treated as 'archive missing'."""
        page_mock.goto = AsyncMock(
            side_effect=[
                _FakeResponse(200, self.BARE),  # requested SUFFIXED, landed on BARE
                _FakeResponse(200, self.BARE),
            ],
        )

        resolved = await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED, self.BARE])

        assert resolved == self.BARE
        assert page_mock.goto.call_count == 2

    @pytest.mark.asyncio
    async def test_trailing_slash_difference_is_not_a_redirect(self, scraper, page_mock):
        page_mock.goto = AsyncMock(return_value=_FakeResponse(200, self.SUFFIXED.rstrip("/")))

        resolved = await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED])

        assert resolved == self.SUFFIXED

    @pytest.mark.asyncio
    async def test_all_candidates_failing_raises(self, scraper, page_mock):
        page_mock.goto = AsyncMock(
            side_effect=[_FakeResponse(404, self.SUFFIXED), _FakeResponse(404, self.BARE)],
        )

        with pytest.raises(ValueError, match="No results URL is served"):
            await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED, self.BARE])

    @pytest.mark.asyncio
    async def test_none_response_is_accepted(self, scraper, page_mock):
        """Defensive: goto may return None (e.g. same-document navigation);
        treat it as served rather than guessing."""
        page_mock.goto = AsyncMock(return_value=None)

        resolved = await scraper._resolve_historic_results_url(page=page_mock, candidates=[self.SUFFIXED])

        assert resolved == self.SUFFIXED
