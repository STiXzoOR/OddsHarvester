from datetime import UTC, datetime
import re
from urllib.parse import urlsplit, urlunsplit

from oddsharvester.utils.constants import ODDSPORTAL_BASE_URL
from oddsharvester.utils.league_aliases import get_league_slug_for_season
from oddsharvester.utils.sport_league_constants import SPORTS_LEAGUES_URLS_MAPPING
from oddsharvester.utils.sport_market_constants import Sport


def rebase_url(url: str, base_url: str | None) -> str:
    """
    Swap the scheme and host of ``url`` with those of ``base_url``.

    Path, query, and fragment are preserved exactly. When ``base_url`` is None
    or empty, ``url`` is returned unchanged (the default oddsportal.com path).
    Idempotent. ``base_url`` is expected to be host-only (validated upstream).
    """
    if not base_url:
        return url

    base = urlsplit(base_url)
    parts = urlsplit(url)
    return urlunsplit((base.scheme, base.netloc, parts.path, parts.query, parts.fragment))


class URLBuilder:
    """
    A utility class for constructing URLs used in scraping data from OddsPortal.
    """

    @staticmethod
    def get_historic_matches_url_candidates(
        sport: str, league: str, season: str | None = None, base_url: str | None = None
    ) -> list[str]:
        """
        Constructs the ordered candidate URLs for a league season's results page.

        OddsPortal serves the in-progress season at the bare league URL (no
        year suffix) and archives finished seasons under a suffixed URL. The
        cutover moment is not knowable from the calendar (the old
        `end_year == current_year` heuristic broke the moment a season
        finished: the bare URL went empty before the suffixed archive
        existed). Instead the suffixed archive URL is listed FIRST and the
        bare URL is appended as a fallback — but only when the requested
        season could still be the currently-served one (season end year >=
        current calendar year); falling back for an older season would
        silently scrape the wrong season's data. Callers probe candidates in
        order (see OddsPortalScraper._resolve_historic_results_url) and use
        the first one OddsPortal actually serves.

        Args:
            sport (str): The sport for which the URL is required (e.g., "football", "tennis", "baseball").
            league (str): The league for which the URL is required (e.g., "premier-league", "mlb").
            season (Optional[str]): The season for which the URL is required. Accepts either:
                - a single year (e.g., "2024")
                - a range in 'YYYY-YYYY' format (e.g., "2023-2024")
                - the literal string "current" (case-insensitive), None, or empty string for the current season
            base_url (Optional[str]): When provided, rebases the returned URLs onto this scheme+host.

        Returns:
            list[str]: Candidate URLs, most specific first.

        Raises:
            ValueError: If the season is provided but does not follow the expected format(s).
        """
        if isinstance(season, str) and season.lower() == "current":
            season = None

        league_url = URLBuilder.get_league_url(sport, league).rstrip("/")

        # Resolve league alias for this season (handles sponsor name changes)
        alias_slug = get_league_slug_for_season(Sport(sport), league, season)
        if alias_slug:
            league_url = league_url.rsplit("/", 1)[0] + "/" + alias_slug

        bare = rebase_url(f"{league_url}/results/", base_url)

        # Treat missing season as current
        if not season:
            return [bare]

        current_year = datetime.now(UTC).year

        if re.match(r"^\d{4}$", season):
            suffixed = rebase_url(f"{league_url}-{season}/results/", base_url)
            return [suffixed, bare] if int(season) >= current_year else [suffixed]

        if re.match(r"^\d{4}-\d{4}$", season):
            start_year, end_year = map(int, season.split("-"))
            if end_year != start_year + 1:
                raise ValueError(
                    f"Invalid season range: {season}. The second year must be exactly one year after the first."
                )

            # Special handling for baseball leagues (single-year suffix)
            if sport.lower() == "baseball":
                suffixed = rebase_url(f"{league_url}-{start_year}/results/", base_url)
            else:
                suffixed = rebase_url(f"{league_url}-{season}/results/", base_url)

            return [suffixed, bare] if end_year >= current_year else [suffixed]

        raise ValueError(f"Invalid season format: {season}. Expected format: 'YYYY' or 'YYYY-YYYY'")

    @staticmethod
    def get_historic_matches_url(
        sport: str, league: str, season: str | None = None, base_url: str | None = None
    ) -> str:
        """
        Best-guess single results URL for a league season (first probe candidate).

        Prefer `get_historic_matches_url_candidates` + runtime probing when a
        live page is available; this single-URL form exists for callers that
        can't probe (scripts, logging).
        """
        return URLBuilder.get_historic_matches_url_candidates(sport, league, season, base_url)[0]

    @staticmethod
    def get_upcoming_matches_url(sport: str, date: str, league: str | None = None, base_url: str | None = None) -> str:
        """
        Constructs the URL for upcoming matches for a specific sport and date.
        If a league is provided, includes the league in the URL.

        Args:
            sport (str): The sport for which the URL is required (e.g., "football", "tennis").
            date (str): The date for which the matches are required in 'YYYY-MM-DD' format (e.g., "2025-01-15").
            league (Optional[str]): The league for which matches are required (e.g., "premier-league").
            base_url (Optional[str]): When provided, rebases the returned URL onto this scheme+host.

        Returns:
            str: The constructed URL for upcoming matches.
        """
        if league:
            return URLBuilder.get_league_url(sport, league, base_url=base_url)
        return rebase_url(f"{ODDSPORTAL_BASE_URL}/matches/{sport}/{date}/", base_url)

    @staticmethod
    def get_league_url(sport: str, league: str, base_url: str | None = None) -> str:
        """
        Retrieves the URL associated with a specific league for a given sport.

        Args:
            sport (str): The sport name (e.g., "football", "tennis").
            league (str): The league name (e.g., "premier-league", "atp-tour").
            base_url (Optional[str]): When provided, rebases the returned URL onto this scheme+host.

        Returns:
            str: The URL associated with the league.

        Raises:
            ValueError: If the league is not found for the specified sport.
        """
        sport_enum = Sport(sport)

        if sport_enum not in SPORTS_LEAGUES_URLS_MAPPING:
            raise ValueError(
                f"Unsupported sport '{sport}'. Available: {', '.join(k.value for k in SPORTS_LEAGUES_URLS_MAPPING)}"
            )

        leagues = SPORTS_LEAGUES_URLS_MAPPING[sport_enum]

        if league not in leagues:
            raise ValueError(f"Invalid league '{league}' for sport '{sport}'. Available: {', '.join(leagues.keys())}")

        return rebase_url(leagues[league], base_url)
