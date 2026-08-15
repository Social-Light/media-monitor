"""
fetcher/print_cover.py
─────────────────────────
Turns a discovered "epaper" stub post into a PrintArticle on the platform:

  process_cover(discovered_url)
      1. extract_og_image        — fetch the stub post, pull its og:image URL
      2. download_image          — fetch the cover PNG itself
      3. call_extractor          — OCR it via article-extractor's headless API
      4. push_print_cover_to_platform — bridge the result into PrintArticle

Design notes (mirrors fetcher/services.py's fetch_page/parse_page):
  - DiscoveredURL.status moves FETCHING -> PARSED on success, FAILED (with a
    stage-specific error_message) on any failure — the beat loop keeps running
    for other seeds/URLs regardless.
  - Each stage returns None on failure rather than raising — same contract as
    safe_get/safe_post (core/utils.py), which this module uses throughout and
    which already log + swallow connection/timeout/non-2xx errors uniformly.
    fetcher.tasks.process_print_cover's Celery retry exists for genuinely
    unexpected exceptions (bugs, DB errors), not routine fetch failures, same
    division of responsibility as the existing fetch_single_url task.
  - The org identity needed here (which platform Organization, which
    article-extractor Organisation) isn't inferrable from a cover image at
    discovery time the way push_to_platform infers it from article text — it's
    static per-seed config (SeedSource.meta), set once during onboarding. See
    the print-cover pipeline plan for the one-time provisioning step.
"""
import io
import logging

from bs4 import BeautifulSoup
from django.conf import settings
from PIL import Image

from core.models import URLStatusChoices
from core.utils import safe_get, safe_post, normalize_url

logger = logging.getLogger(__name__)


# ── Stage 1: og:image extraction ────────────────────────────────────────────

def extract_og_image(html: str, base_url: str) -> str | None:
    """Return the absolute URL of the page's og:image meta tag, or None."""
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("meta", attrs={"property": "og:image"})
    if not tag or not tag.get("content"):
        return None
    return normalize_url(tag["content"].strip(), base_url)


# ── Stage 2: image download ─────────────────────────────────────────────────

def download_image(image_url: str) -> tuple[bytes, str] | None:
    """
    Fetch the cover image itself. Returns (bytes, content_type) or None.

    Validates Content-Type starts with "image/" and enforces
    settings.PRINT_COVER_MAX_IMAGE_MB before returning — never forward
    unvalidated/oversized payloads to pytesseract/cv2 downstream.
    """
    max_bytes = settings.PRINT_COVER_MAX_IMAGE_MB * 1024 * 1024
    response = safe_get(image_url, stream=True)
    if response is None:
        logger.warning("Could not download print-cover image: %s", image_url)
        return None

    content_type = response.headers.get("Content-Type", "")
    if not content_type.startswith("image/"):
        logger.warning("Print-cover URL is not an image (Content-Type=%r): %s", content_type, image_url)
        return None

    content_length = response.headers.get("Content-Length")
    if content_length and int(content_length) > max_bytes:
        logger.warning("Print-cover image too large (%s bytes > %s cap): %s",
                        content_length, max_bytes, image_url)
        return None

    chunks, total = [], 0
    for chunk in response.iter_content(chunk_size=65536):
        total += len(chunk)
        if total > max_bytes:
            logger.warning("Print-cover image exceeded %s MB cap while streaming: %s",
                            settings.PRINT_COVER_MAX_IMAGE_MB, image_url)
            return None
        chunks.append(chunk)

    return b"".join(chunks), content_type


def crop_to_content(image_bytes: bytes, crop_box: tuple[float, float, float, float]) -> bytes:
    """
    Crop to a fractional bounding box (left, top, right, bottom — each 0.0-1.0
    of image width/height) and return re-encoded PNG bytes.

    Needed in practice: Weekend Post's cover PNG is a full 1920×1080 promotional
    graphic — a dark banner, decorative elements, and the actual newspaper-page
    mockup all in one image. Tesseract's default page-segmentation assumes one
    uniform text block and garbles badly across that many unrelated regions
    (verified: OCR of the full image caught only stray banner fragments and
    missed the headline entirely; cropping to just the newspaper-page region
    made "Inside BPC's Meter Tender" and the lead paragraph OCR cleanly).
    Outlet-specific — the crop box lives in SeedSource.meta["cover_crop_box"],
    tuned per outlet's own template, same as post_url_pattern.
    """
    with Image.open(io.BytesIO(image_bytes)) as img:
        w, h = img.size
        left, top, right, bottom = crop_box
        box = (int(w * left), int(h * top), int(w * right), int(h * bottom))
        cropped = img.crop(box)
        buf = io.BytesIO()
        cropped.save(buf, format="PNG")
        return buf.getvalue()


# ── Stage 3: OCR via article-extractor ──────────────────────────────────────

def call_extractor(image_bytes: bytes, filename: str, organisation_id: int,
                    extraction_type: str = "PR") -> dict | None:
    """
    POST the image to article-extractor's headless extraction endpoint.
    Returns the parsed JSON response on HTTP 200, None otherwise — safe_post
    already logs and swallows connection/timeout/non-2xx errors uniformly, same
    contract as the rest of this crawler; a bad/unreachable extractor fails
    this one seed's run without raising into the task.
    """
    url = settings.ARTICLE_EXTRACTOR_URL.rstrip("/") + "/api/extract-cover/"
    headers = {}
    if settings.ARTICLE_EXTRACTOR_SHARED_SECRET:
        headers["X-Extractor-Shared-Secret"] = settings.ARTICLE_EXTRACTOR_SHARED_SECRET

    response = safe_post(
        url,
        headers=headers,
        data={"organisation_id": organisation_id, "extraction_type": extraction_type},
        files={"image": (filename, image_bytes)},
    )
    if response is None:
        return None
    return response.json()


# ── Stage 4: bridge to the platform ─────────────────────────────────────────

def push_print_cover_to_platform(platform_org_id: str, stub_url: str, ocr_result: dict,
                                  image_bytes: bytes, image_filename: str,
                                  outlet_name: str = "Weekend Post") -> dict | None:
    """
    POST the OCR result + cover image to the platform's print-cover webhook.
    Returns the parsed JSON response on HTTP 200, None otherwise.
    """
    articles = (ocr_result or {}).get("articles") or []
    best = articles[0] if articles else {}

    headline = best.get("title") or f"{outlet_name} Front Page"
    url = settings.PLATFORM_BASE_URL.rstrip("/") + f"/api/{platform_org_id}/webhook/print-cover/"
    headers = {}
    if settings.PRINT_COVER_WEBHOOK_SECRET:
        headers["X-Webhook-Secret"] = settings.PRINT_COVER_WEBHOOK_SECRET

    data = {
        "headline": headline,
        "source": outlet_name,
        "section": best.get("section", "") or "Front Page",
        "author": best.get("author", "") or "",
        "url": stub_url,
        "summary": best.get("keywords_matched", "") or "",
    }
    if best.get("publication_date"):
        data["publication_date"] = best["publication_date"]

    response = safe_post(
        url,
        headers=headers,
        data=data,
        files={"image": (image_filename, image_bytes)},
    )
    if response is None:
        return None
    return response.json()


# ── Top-level orchestration ─────────────────────────────────────────────────

def process_cover(discovered_url) -> dict:
    """
    Run all four stages for one discovered stub-post URL, updating its status
    throughout. Returns a small result dict for task-result logging.
    """
    meta = discovered_url.seed.meta or {}
    platform_org_id = meta.get("platform_org_id")
    extractor_org_id = meta.get("extractor_organisation_id")

    def _fail(stage: str, detail: str = "") -> dict:
        message = f"{stage}" + (f": {detail}" if detail else "")
        discovered_url.status = URLStatusChoices.FAILED
        discovered_url.error_message = message[:500]
        discovered_url.save(update_fields=["status", "error_message"])
        logger.warning("print_cover.process_cover failed at %s for %s", stage, discovered_url.url)
        return {"ok": False, "stage": stage, "detail": detail}

    if not platform_org_id or not extractor_org_id:
        return _fail("config", "seed.meta missing platform_org_id/extractor_organisation_id")

    discovered_url.status = URLStatusChoices.FETCHING
    discovered_url.save(update_fields=["status"])

    response = safe_get(discovered_url.url)
    if response is None:
        return _fail("fetch_stub_post")

    image_url = extract_og_image(response.text, discovered_url.url)
    if not image_url:
        return _fail("extract_og_image", "no og:image meta tag found")

    downloaded = download_image(image_url)
    if downloaded is None:
        return _fail("download_image", image_url)
    image_bytes, _content_type = downloaded
    image_filename = image_url.rsplit("/", 1)[-1] or "cover.png"

    # The image pushed to the platform (push_print_cover_to_platform below) is
    # always the original, uncropped cover — the crop is purely an OCR-quality
    # aid, readers should see the full graphic.
    ocr_bytes = image_bytes
    crop_box = meta.get("cover_crop_box")
    if crop_box:
        try:
            ocr_bytes = crop_to_content(image_bytes, crop_box)
        except Exception as exc:
            logger.warning("cover_crop_box config failed for %s, OCRing full image: %s",
                            discovered_url.url, exc)

    ocr_result = call_extractor(ocr_bytes, image_filename, extractor_org_id)
    if ocr_result is None:
        return _fail("call_extractor")

    push_result = push_print_cover_to_platform(
        platform_org_id, discovered_url.url, ocr_result, image_bytes, image_filename,
        outlet_name=meta.get("outlet_name", "Weekend Post"),
    )
    if push_result is None:
        return _fail("push_print_cover_to_platform")

    discovered_url.status = URLStatusChoices.PARSED
    discovered_url.error_message = ""
    discovered_url.save(update_fields=["status", "error_message"])
    logger.info("print_cover.process_cover succeeded for %s -> %s", discovered_url.url, push_result)
    return {"ok": True, "result": push_result}
