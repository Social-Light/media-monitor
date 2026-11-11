"""
platform_sync/models.py
─────────────────────────
Mirror of the media-monitoring **platform** models the crawler reads/writes
(the platform itself lives in the `socialmonitor` project / `monitor` app).

These are an exact copy of the relevant fields from monitor/models.py so that,
in production, `managed = False` models line up byte-for-byte with the real
`monitor_*` tables in the shared PostgreSQL database. `db_table` is pinned to the
`monitor_*` names regardless of this app's label.

Managed flag:
  - PLATFORM_INTEGRATED = False (dev/test) → managed = True
        migrations create local `monitor_*` tables in the crawler's own DB so
        tests and local runs work normally.
  - PLATFORM_INTEGRATED = True (production) → managed = False
        the platform owns its tables; Django never migrates them. Routing to the
        separate `platform` database is handled by platform_sync.routers.

Organization, Keyword, Competitor, OnlineArticle, CompetitorArticle and
SocialMediaPost are mirrored — the crawler reads orgs/keywords/competitors and
writes coverage: OnlineArticle/CompetitorArticle for news, SocialMediaPost for
social-media mentions (the platform's 'Social Media Posts').
"""
import re
import uuid

from django.conf import settings
from django.db import models

# True in dev/test (build + migrate locally), False in production (platform-owned).
PLATFORM_MANAGED = not getattr(settings, "PLATFORM_INTEGRATED", False)


SENTIMENT_CHOICES = [
    ("positive", "Positive"),
    ("neutral", "Neutral"),
    ("negative", "Negative"),
    ("mixed", "Mixed"),
]

# Mirror of the platform's PLATFORM_CHOICES (monitor/models.py). The STORED value
# is what the crawler must write — note X is stored as "Twitter".
PLATFORM_CHOICES = [
    ("Facebook", "Facebook"),
    ("Twitter", "X"),
    ("Instagram", "Instagram"),
    ("LinkedIn", "LinkedIn"),
    ("YouTube", "YouTube"),
    ("TikTok", "TikTok"),
    ("Facebook Group", "Facebook Group"),
    ("Other", "Other"),
]

COVERAGE_CHOICES = [
    ("Earned", "Earned"),
    ("Incidental", "Incidental"),
    ("Advocated", "Advocated"),
    ("Not Set", "Not Set"),
]

INDUSTRY_CHOICES = [
    ("Banking & Financial Services", "Banking & Financial Services"),
    ("Mining & Metals", "Mining & Metals"),
    ("Telecommunications", "Telecommunications"),
    ("Retail", "Retail"),
    ("Education & Research", "Education & Research"),
    ("Healthcare", "Healthcare"),
    ("Government", "Government"),
    ("Energy", "Energy"),
    ("Technology", "Technology"),
    ("Other", "Other"),
]

KEYWORD_CATEGORY_CHOICES = [
    ("brand", "Brand Keywords"),
    ("personnel", "Personnel"),
    ("campaign", "Campaigns"),
]


class Organization(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    email = models.EmailField(blank=True)
    industry = models.CharField(max_length=100, choices=INDUSTRY_CHOICES, blank=True)
    country = models.CharField(max_length=100, default="Botswana")
    status = models.CharField(
        max_length=20,
        choices=[("active", "Active"), ("inactive", "Inactive")],
        default="active",
    )
    address = models.CharField(max_length=300, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    website = models.URLField(blank=True, max_length=500)
    facebook_url = models.URLField(blank=True, max_length=500)
    linkedin_url = models.URLField(blank=True, max_length=500)
    x_handle = models.CharField(max_length=100, blank=True)
    logo = models.FileField(upload_to="logos/", blank=True, null=True)
    gradient_color1 = models.CharField(max_length=7, default="#1d4ed8")
    gradient_color2 = models.CharField(max_length=7, default="#0f172a")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_organization"
        ordering = ["name"]


class Keyword(models.Model):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="keywords"
    )
    keyword = models.CharField(max_length=200)
    category = models.CharField(max_length=100, default="brand")
    is_acronym = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.keyword

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_keyword"
        ordering = ["category", "keyword"]
        unique_together = ["organization", "keyword", "category"]


class Competitor(models.Model):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="competitors"
    )
    name = models.CharField(max_length=200)
    aliases = models.TextField(
        blank=True,
        default="",
        help_text="Comma-separated alternative names/keywords used to match coverage",
    )
    website = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    def match_terms(self):
        """All terms that should match this competitor in coverage: the name plus
        any comma/newline-separated aliases. De-duplicated (case-insensitive),
        empties dropped, original casing preserved."""
        terms = [self.name] + re.split(r"[,\n]", self.aliases or "")
        seen, out = set(), []
        for t in terms:
            t = t.strip()
            if t and t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
        return out

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_competitor"
        ordering = ["name"]


class CompetitorArticle(models.Model):
    """Online coverage *about* a competitor. Distinct from OnlineArticle, which is
    the organisation's own coverage."""

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="competitor_articles"
    )
    competitor = models.ForeignKey(
        Competitor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="articles",
    )
    company_name = models.CharField(max_length=200)
    headline = models.TextField()
    url = models.URLField(blank=True, max_length=2000)
    summary = models.TextField(blank=True)
    source = models.CharField(max_length=200, blank=True)
    date_published = models.DateField(null=True, blank=True)
    country = models.CharField(max_length=100, blank=True)
    matched_keywords = models.CharField(max_length=300, blank=True)
    sentiment_score = models.FloatField(default=0)
    sentiment = models.CharField(max_length=20, choices=SENTIMENT_CHOICES, default="neutral")
    # Same drift class as is_archived below: platform migration 0020
    # (2026-08-29, "Contextual per-mention sentiment analysis via Groq") added
    # this NOT NULL column to every article/mention model but this mirror was
    # never updated — every bridge insert was failing with a not-null
    # violation, silently, until this was added back.
    sentiment_rationale = models.TextField(blank=True, default="")
    reach = models.IntegerField(default=0)
    cpm = models.FloatField(default=0)
    ave = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    rank = models.FloatField(default=0)
    coverage_type = models.CharField(max_length=50, blank=True, default="Not Set")
    created_at = models.DateTimeField(auto_now_add=True)
    # Platform added this NOT NULL column after this mirror model was written
    # (managed=False, so Django never auto-detected the drift) — every bridge
    # insert was failing with a not-null violation until this was added back.
    is_archived = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.company_name}: {self.headline[:50]}"

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_competitorarticle"
        ordering = ["-date_published", "-created_at"]


class OnlineArticle(models.Model):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="online_articles"
    )
    source = models.CharField(max_length=200)
    source_logo = models.URLField(blank=True)
    headline = models.TextField()
    summary = models.TextField(blank=True)
    url = models.URLField(blank=True, max_length=2000)
    date_published = models.DateField()
    country = models.CharField(max_length=100, blank=True)
    sentiment = models.CharField(max_length=20, choices=SENTIMENT_CHOICES, default="neutral")
    # Same drift class as is_archived below: platform migration 0020
    # (2026-08-29, "Contextual per-mention sentiment analysis via Groq") added
    # this NOT NULL column to every article/mention model but this mirror was
    # never updated — every bridge insert was failing with a not-null
    # violation, silently, until this was added back.
    sentiment_rationale = models.TextField(blank=True, default="")
    ave = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    coverage = models.CharField(
        max_length=50, choices=COVERAGE_CHOICES, blank=True, default="Not Set"
    )
    reach = models.IntegerField(default=0)
    relevancy = models.FloatField(default=0)
    # Same drift class as sentiment_rationale/is_archived above: platform
    # migration 2026-09-18 ("Relevancy AI disambiguation pass" — monitor/
    # relevancy_ai.py) added these two NOT NULL/no-default columns to every
    # article/mention model but this mirror was never updated. Confirmed
    # live 2026-09-18 — every online-article bridge insert was failing with
    # a not-null violation on relevancy_ai_rationale, silently swallowed by
    # the calling ingest code's try/except, since that migration shipped.
    relevancy_ai_relevant = models.BooleanField(null=True, blank=True, default=None)
    relevancy_ai_rationale = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    # Platform added this NOT NULL column after this mirror model was written
    # (managed=False, so Django never auto-detected the drift) — every bridge
    # insert was failing with a not-null violation until this was added back.
    is_archived = models.BooleanField(default=False)

    def __str__(self):
        return self.headline[:60]

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_onlinearticle"
        ordering = ["-date_published", "-created_at"]


class SocialMediaPost(models.Model):
    """A social-media mention (Facebook / X / Instagram / LinkedIn …). Distinct
    from OnlineArticle: the platform dashboard lists these under 'Social Media
    Posts', so crawler-captured social mentions must be written here, not as
    OnlineArticle rows."""

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="social_posts"
    )
    platform = models.CharField(max_length=50, choices=PLATFORM_CHOICES, default="Facebook")
    page_name = models.TextField(blank=True)
    headline = models.TextField()
    summary = models.TextField(blank=True)
    url = models.URLField(blank=True, max_length=2000)
    date_published = models.DateField()
    # Same drift class as sentiment_rationale below: platform migration 0022
    # (2026-09-01, added alongside the AI date-correction pass — monitor/
    # date_ai.py on the platform side) added this NOT NULL column but this
    # mirror wasn't updated proactively for it — added here at the same time
    # as the platform migration, this time, instead of after a silent
    # not-null violation like the sentiment_rationale/is_archived ones below.
    date_correction_note = models.TextField(blank=True, default="")
    country = models.CharField(max_length=100, blank=True)
    sentiment = models.CharField(max_length=20, choices=SENTIMENT_CHOICES, default="neutral")
    # Same drift class as is_archived below: platform migration 0020
    # (2026-08-29, "Contextual per-mention sentiment analysis via Groq") added
    # this NOT NULL column to every article/mention model but this mirror was
    # never updated — every bridge insert was failing with a not-null
    # violation, silently, until this was added back.
    sentiment_rationale = models.TextField(blank=True, default="")
    ave = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    rank = models.FloatField(default=0)
    reach = models.IntegerField(default=0)
    relevancy = models.FloatField(default=0)
    # Same drift class as sentiment_rationale/is_archived above: platform
    # migration 2026-09-18 ("Relevancy AI disambiguation pass" — monitor/
    # relevancy_ai.py) added these two NOT NULL/no-default columns to every
    # article/mention model but this mirror was never updated. Confirmed
    # live 2026-09-18 — every social-post bridge insert was failing with a
    # not-null violation on relevancy_ai_rationale, silently swallowed by
    # fetcher/social_ingest.py's try/except, since that migration shipped.
    relevancy_ai_relevant = models.BooleanField(null=True, blank=True, default=None)
    relevancy_ai_rationale = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    # Same drift this mirror's siblings (CompetitorArticle, OnlineArticle)
    # already got fixed for: the platform added this NOT NULL column after
    # this model was written (managed=False, so Django never auto-detected
    # it). Confirmed live tonight — every social-post bridge insert was
    # failing with a not-null violation, silently, since the calling code
    # (fetcher/social_ingest.py) wraps the bridge call in a try/except that
    # only logs. This omission predates tonight's Facebook/Tavily work; it
    # affected every existing Apify-sourced social post (LinkedIn/X/
    # Instagram/Facebook) too, not just the new path.
    is_archived = models.BooleanField(default=False)

    def __str__(self):
        return self.headline[:60]

    class Meta:
        managed = PLATFORM_MANAGED
        db_table = "monitor_socialmediapost"
        ordering = ["-date_published", "-created_at"]
