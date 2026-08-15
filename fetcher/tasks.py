"""
fetcher/tasks.py
─────────────────
Celery tasks for the Fetcher layer.

Task hierarchy:
    fetch_pending_urls          ← Periodic beat task.
        │                         Scans for PENDING DiscoveredURLs (excluding
        │                         PRINT_COVER seeds — see process_pending_print_covers),
        │                         dispatches one fetch_single_url per URL.
        │
        └─ fetch_single_url     ← Fetches and parses one DiscoveredURL.
                                  Calls fetch_and_parse() from services.py.
                                  Retries up to 3× on unexpected exceptions.

    process_pending_print_covers ← Periodic beat task, same claim pattern as
        │                           fetch_pending_urls but scoped to PENDING
        │                           DiscoveredURLs from PRINT_COVER seeds.
        │
        └─ process_print_cover  ← OCRs one cover image via article-extractor
                                  and bridges the result into PrintArticle.
                                  Calls process_cover() from print_cover.py.
                                  Retries up to 3× on unexpected exceptions.

Schedule (set via Django admin → Periodic Tasks):
    Task name                              Suggested interval
    fetcher.fetch_pending_urls              Every 2 minutes
    fetcher.process_pending_print_covers    Every 2 minutes

Flow in context of the full pipeline:
    discovery.run_all_seeds
        └─ DiscoveredURL (status=PENDING)
               ├─ fetcher.fetch_pending_urls            ← ordinary web/RSS/etc seeds
               │      └─ fetch_single_url
               │             └─ FetchedPage + ParsedArticle (status=PARSED)
               └─ fetcher.process_pending_print_covers   ← PRINT_COVER seeds only
                      └─ process_print_cover
                             └─ PrintArticle on the platform (status=PARSED)

Two separate dispatchers exist for one reason: fetch_pending_urls has no
seed-type filter, and PRINT_COVER DiscoveredURLs are bare WordPress stub posts
with no real article content — if the generic dispatcher claimed them, they'd
race with process_pending_print_covers and get mis-parsed by newspaper3k /
pushed as junk OnlineArticle rows. See PRINT_COVER's exclude() below.
"""
import logging

from celery import shared_task
from django.db import transaction

from core.models import URLStatusChoices
from discovery.models import DiscoveredURL, SourceType
from fetcher.services import fetch_and_parse
from fetcher.print_cover import process_cover

logger = logging.getLogger(__name__)

# Maximum number of URLs to queue per beat tick.
# Keeps each beat tick fast — the worker pool handles the actual parallelism.
DEFAULT_BATCH_SIZE = 50


# ── Task 1 — single URL ───────────────────────────────────────────────────────

@shared_task(
    bind=True,
    name="fetcher.fetch_single_url",
    max_retries=3,
    default_retry_delay=30,    # seconds between retries
)
def fetch_single_url(self, discovered_url_id: int) -> dict:
    """
    Fetch and parse a single DiscoveredURL by primary key.

    Steps:
      1. Load the DiscoveredURL — bail if it no longer exists
      2. Call fetch_and_parse() which handles the HTTP request,
         stores FetchedPage, parses with newspaper3k, stores ParsedArticle
      3. Return a result dict for logging / task history

    Args:
        discovered_url_id: Primary key of the DiscoveredURL to process.

    Returns:
        Result dict: {id, url, status, title?, words?}
    """
    # ── Load ──────────────────────────────────────────────────────────────────
    try:
        du = DiscoveredURL.objects.get(pk=discovered_url_id)
    except DiscoveredURL.DoesNotExist:
        logger.warning("fetch_single_url: DiscoveredURL %d not found", discovered_url_id)
        return {"id": discovered_url_id, "status": "not_found"}

    logger.info("fetch_single_url START id=%d url=%s", du.pk, du.url)

    # ── Fetch + Parse ─────────────────────────────────────────────────────────
    try:
        result = fetch_and_parse(du)
    except Exception as exc:
        # Unexpected error — retry up to max_retries times before giving up
        logger.exception(
            "fetch_single_url: unexpected error for id=%d url=%s",
            du.pk, du.url,
        )
        raise self.retry(exc=exc)

    result["id"] = du.pk
    logger.info("fetch_single_url END id=%d status=%s", du.pk, result.get("status"))
    return result


# ── Task 2 — batch dispatcher ─────────────────────────────────────────────────

@shared_task(name="fetcher.fetch_pending_urls")
def fetch_pending_urls(batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """
    Periodic task that picks up PENDING DiscoveredURLs and dispatches
    a fetch_single_url task for each one.

    Only PENDING URLs are targeted — FETCHING, FETCHED, PARSED, FAILED,
    and SKIPPED are all intentionally ignored.

    Args:
        batch_size: Max number of URLs to dispatch per run. Defaults to 50.
                    Pass a smaller value in tests or on resource-limited hosts.

    Returns:
        {"dispatched": [id, ...], "total": N}
    """
    with transaction.atomic():
        pending_ids = list(
            DiscoveredURL.objects
            .select_for_update(skip_locked=True)
            .filter(status=URLStatusChoices.PENDING)
            # PRINT_COVER seeds are bare WordPress stub posts, not real
            # articles — process_pending_print_covers owns those exclusively.
            # Without this exclude, this generic dispatcher would race it and
            # run newspaper3k/push_to_platform on a stub page.
            .exclude(seed__source_type=SourceType.PRINT_COVER)
            .order_by("id")
            .values_list("pk", flat=True)[:batch_size]
        )
        # Claim (flip to FETCHING) inside the same transaction that selected
        # them. Without this, a queue slower than the 2-minute beat interval
        # left rows PENDING long enough for the next tick to re-select and
        # re-dispatch them — two fetch_single_url tasks racing on one
        # DiscoveredURL. Since FetchedPage.discovered_url is a OneToOneField,
        # the loser's create() raised IntegrityError, and its status write
        # afterwards clobbered the winner's PARSED status back to FAILED.
        DiscoveredURL.objects.filter(pk__in=pending_ids).update(
            status=URLStatusChoices.FETCHING
        )

    for pk in pending_ids:
        fetch_single_url.delay(pk)

    logger.info(
        "fetch_pending_urls: dispatched %d task(s) (batch_size=%d)",
        len(pending_ids), batch_size,
    )
    return {"dispatched": pending_ids, "total": len(pending_ids)}


# ── Task 3 — single print cover ───────────────────────────────────────────────

@shared_task(
    bind=True,
    name="fetcher.process_print_cover",
    max_retries=3,
    default_retry_delay=30,
)
def process_print_cover(self, discovered_url_id: int) -> dict:
    """
    OCR one PRINT_COVER DiscoveredURL and bridge the result into PrintArticle.

    Structurally identical to fetch_single_url: load-or-bail, call the plain
    orchestration function, retry on genuinely unexpected exceptions. Routine
    per-stage failures (fetch/OCR/webhook errors) are already handled inside
    process_cover() itself — it returns a result dict and marks the
    DiscoveredURL FAILED without raising, so this task's retry is reserved for
    bugs/DB errors, not "the site was briefly down" (see print_cover.py).
    """
    try:
        du = DiscoveredURL.objects.get(pk=discovered_url_id)
    except DiscoveredURL.DoesNotExist:
        logger.warning("process_print_cover: DiscoveredURL %d not found", discovered_url_id)
        return {"id": discovered_url_id, "status": "not_found"}

    logger.info("process_print_cover START id=%d url=%s", du.pk, du.url)

    try:
        result = process_cover(du)
    except Exception as exc:
        logger.exception(
            "process_print_cover: unexpected error for id=%d url=%s",
            du.pk, du.url,
        )
        raise self.retry(exc=exc)

    result["id"] = du.pk
    logger.info("process_print_cover END id=%d ok=%s", du.pk, result.get("ok"))
    return result


# ── Task 4 — batch dispatcher for print covers ──────────────────────────────

@shared_task(name="fetcher.process_pending_print_covers")
def process_pending_print_covers(batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """
    Periodic task that picks up PENDING DiscoveredURLs from PRINT_COVER seeds
    and dispatches a process_print_cover task for each one. Same claim pattern
    as fetch_pending_urls (select_for_update + immediate status flip, so a slow
    queue can't get double-dispatched by the next beat tick), scoped to
    PRINT_COVER seeds only — see fetch_pending_urls's exclude() for why these
    two dispatchers must not overlap.
    """
    with transaction.atomic():
        pending_ids = list(
            DiscoveredURL.objects
            .select_for_update(skip_locked=True)
            .filter(status=URLStatusChoices.PENDING, seed__source_type=SourceType.PRINT_COVER)
            .order_by("id")
            .values_list("pk", flat=True)[:batch_size]
        )
        DiscoveredURL.objects.filter(pk__in=pending_ids).update(
            status=URLStatusChoices.FETCHING
        )

    for pk in pending_ids:
        process_print_cover.delay(pk)

    logger.info(
        "process_pending_print_covers: dispatched %d task(s) (batch_size=%d)",
        len(pending_ids), batch_size,
    )
    return {"dispatched": pending_ids, "total": len(pending_ids)}