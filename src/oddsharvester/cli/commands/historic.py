"""CLI command for scraping historical matches."""

import asyncio
import logging
import sys

import click

from oddsharvester.cli.options import common_options
from oddsharvester.cli.validators import validate_max_pages, validate_season
from oddsharvester.core.scraper_app import run_scraper
from oddsharvester.storage.storage_manager import store_data
from oddsharvester.utils.sport_market_constants import Sport

logger = logging.getLogger(__name__)


@click.command("historic")
@common_options
@click.option(
    "--season",
    required=True,
    callback=validate_season,
    help="Season to scrape (YYYY, YYYY-YYYY, or 'current').",
)
@click.option(
    "--max-pages",
    type=int,
    callback=validate_max_pages,
    help="Maximum number of pages to scrape.",
)
@click.option(
    "--resume-from",
    "resume_from",
    type=str,
    default=None,
    help="Path to a previously-scraped JSON archive; already-captured match links "
    "are skipped this pass (capture-once targets). Omit for in-place-refresh "
    "targets that must re-scrape every pass (e.g. a running tournament).",
)
@click.pass_context
def historic(ctx, **kwargs):
    """Scrape historical odds for a league/season."""
    sport = kwargs["sport"]
    storage = kwargs["storage"]
    storage_format = kwargs["storage_format"]
    bookies_filter = kwargs.get("bookies_filter")
    season = kwargs.get("season")
    sport_value = sport.value if isinstance(sport, Sport) else sport

    # Crash-safe incremental output: persist each fixture to --output AS it is
    # scraped, so a timeout/crash mid-pass keeps its partial progress instead of
    # losing the whole pass (the final store_data only fires after every match
    # returns). Only for local JSON output (the checkpoint writes a JSON array);
    # other storage/format combos fall back to the END-only write unchanged.
    storage_str = storage.value if storage else "local"
    format_str = storage_format.value if storage_format else "json"
    incremental_path = (
        kwargs.get("file_path")
        if storage_str == "local" and format_str == "json" and kwargs.get("file_path")
        else None
    )

    try:
        scraped_data = asyncio.run(
            run_scraper(
                command="scrape_historic",
                match_links=kwargs.get("match_links"),
                sport=sport_value,
                date=None,
                leagues=kwargs.get("leagues"),
                season=season,
                markets=kwargs.get("markets"),
                max_pages=kwargs.get("max_pages"),
                proxy_url=kwargs.get("proxy_url"),
                proxy_user=kwargs.get("proxy_user"),
                proxy_pass=kwargs.get("proxy_pass"),
                browser_user_agent=kwargs.get("browser_user_agent"),
                browser_locale_timezone=kwargs.get("browser_locale_timezone"),
                browser_timezone_id=kwargs.get("browser_timezone_id"),
                base_url=kwargs.get("base_url"),
                target_bookmaker=kwargs.get("target_bookmaker"),
                scrape_odds_history=kwargs.get("scrape_odds_history", False),
                headless=kwargs.get("headless", False),
                preview_submarkets_only=kwargs.get("preview_submarkets_only", False),
                bookies_filter=bookies_filter.value if bookies_filter else "all",
                period=kwargs.get("period"),
                request_delay=kwargs.get("request_delay", 1.0),
                concurrency_tasks=kwargs.get("concurrency_tasks", 3),
                use_api_listing=kwargs.get("use_api_listing"),
                incremental_path=incremental_path,
                resume_from=kwargs.get("resume_from"),
            )
        )

        if scraped_data and scraped_data.success:
            store_data(
                storage_type=storage.value if storage else "local",
                data=scraped_data.success,
                storage_format=storage_format.value if storage_format else "json",
                file_path=kwargs.get("file_path"),
                append=kwargs.get("append", False),
            )
            click.echo(
                f"Successfully scraped {scraped_data.stats.successful} matches "
                f"({scraped_data.stats.failed} failed, {scraped_data.stats.success_rate:.1f}% success rate)."
            )
            if scraped_data.failed:
                breakdown = scraped_data.get_error_breakdown()
                reasons = ", ".join(f"{error_type}={len(urls)}" for error_type, urls in sorted(breakdown.items()))
                click.echo(f"Failure reasons: {reasons}", err=True)
                click.echo(f"Failed URLs: {[f.url for f in scraped_data.failed]}", err=True)
        elif scraped_data and scraped_data.stats.skipped_resume > 0 and scraped_data.stats.total_urls == 0:
            # Clean resume no-op: every discovered link was already archived. Write
            # an empty array to --output (a completed-with-nothing-new run) and exit
            # 0 so the caller reads "caught up", NOT a failure.
            if incremental_path:
                store_data(
                    storage_type=storage.value if storage else "local",
                    data=[],
                    storage_format=storage_format.value if storage_format else "json",
                    file_path=kwargs.get("file_path"),
                    append=False,
                )
            click.echo(
                f"Nothing new to scrape: all {scraped_data.stats.skipped_resume} "
                "discovered links already archived (resume)."
            )
        else:
            logger.error("Scraper did not return valid data.")
            sys.exit(1)

    except Exception as e:
        logger.error(f"Error during scraping: {e}", exc_info=True)
        sys.exit(1)
