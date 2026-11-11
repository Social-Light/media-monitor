"""
discovery/management/commands/test_facebook_crawlee.py

Manually exercise the Crawlee-based Facebook Group scraper prototype
(discovery/services/crawlee_facebook_group.py): fetch a live group's posts
(and optionally comments), and print them. Optionally ingest them (create
ParsedArticles + run the platform bridge) the same way a SOCIAL seed with
meta.provider="crawlee", meta.platform="facebook_group" would during a
scheduled crawl.

Usage:
  python manage.py test_facebook_crawlee --group-url "https://facebook.com/groups/123"
  python manage.py test_facebook_crawlee --group-url "..." --max 10 --comments
  python manage.py test_facebook_crawlee --group-url "..." --seed 3 --ingest

Requires a captured login session — see `manage.py facebook_crawlee_login` —
and either FACEBOOK_CRAWLEE_STORAGE_STATE in the environment or
--storage-state here. Without a valid session, both fetch functions return
an empty list (and this command says so) rather than erroring.
"""
from django.core.management.base import BaseCommand, CommandError

from discovery.models import SeedSource, SourceType
from discovery.services.crawlee_facebook_group import fetch_group_comments, fetch_group_posts
from fetcher.social_ingest import ingest_social_post


class Command(BaseCommand):
    help = "Run a Crawlee-based Facebook Group fetch and optionally ingest the results."

    def add_arguments(self, parser):
        parser.add_argument(
            "--group-url", dest="group_url", required=True,
            help="Facebook Group feed URL, e.g. https://facebook.com/groups/<id>.",
        )
        parser.add_argument(
            "--max", type=int, default=10, help="Max posts to fetch (default: 10).",
        )
        parser.add_argument(
            "--comments", action="store_true",
            help="Also fetch member comments under each post found.",
        )
        parser.add_argument(
            "--storage-state", dest="storage_state", default=None,
            help="Path to a Playwright storage_state JSON file. Defaults to "
                 "settings CRAWLER['FACEBOOK_CRAWLEE_STORAGE_STATE'].",
        )
        parser.add_argument(
            "--ingest", action="store_true",
            help="Also ingest the results (create ParsedArticles + run the bridge).",
        )
        parser.add_argument(
            "--seed", type=int, default=None,
            help="SeedSource id to attribute ingested posts to. Required with --ingest.",
        )

    def handle(self, *args, **options):
        import sys
        try:
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

        group_url = options["group_url"]
        storage_state = options["storage_state"]

        self.stdout.write(f"Fetching posts from {group_url} (Crawlee, max {options['max']})...")
        posts = fetch_group_posts(group_url, max_items=options["max"], storage_state=storage_state)

        if not posts:
            self.stdout.write(self.style.WARNING(
                "No posts returned. Check that a session has been captured "
                "(`manage.py facebook_crawlee_login`), the storage_state path is "
                "correct, that the account is a member of this group, and — see "
                "crawlee_facebook_group.py's docstring — that the DOM selectors "
                "still match Facebook's current markup."
            ))
            return

        self.stdout.write(self.style.SUCCESS(f"\n{len(posts)} post(s):\n"))
        for p in posts:
            self.stdout.write(f"  - [{p.get('author') or '?'}] {p.get('title', '')[:80]}")
            self.stdout.write(f"    {p.get('url', '')}")

        results = list(posts)

        if options["comments"]:
            post_urls = [p["url"] for p in posts if p.get("url")]
            self.stdout.write(f"\nFetching comments under {len(post_urls)} post(s)...")
            comments = fetch_group_comments(post_urls, storage_state=storage_state)
            self.stdout.write(self.style.SUCCESS(f"{len(comments)} comment(s):\n"))
            for c in comments:
                self.stdout.write(f"  - [{c.get('author') or '?'}] {c.get('title', '')[:80]}")
            results += comments

        if not options["ingest"]:
            self.stdout.write("\n(Use --ingest --seed <id> to materialise these as ParsedArticles.)")
            return

        seed_id = options["seed"]
        if seed_id is None:
            raise CommandError("--ingest requires --seed <SeedSource id>.")
        try:
            seed = SeedSource.objects.get(pk=seed_id)
        except SeedSource.DoesNotExist:
            raise CommandError(f"SeedSource {seed_id} does not exist.")
        if seed.source_type != SourceType.SOCIAL:
            self.stdout.write(self.style.WARNING(
                f"Seed {seed_id} is '{seed.source_type}', not 'social' — ingesting anyway."
            ))

        self.stdout.write(f"\nIngesting {len(results)} item(s) under seed '{seed.name}'...")
        new = skipped = 0
        for item in results:
            article = ingest_social_post(seed, item)
            if article is None:
                skipped += 1
            else:
                new += 1

        self.stdout.write(self.style.SUCCESS(
            f"\nDone. Ingested {new} new, skipped {skipped} (already seen / no URL)."
        ))
