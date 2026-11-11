"""
discovery/management/commands/test_apify.py

Manually exercise the Apify social-discovery adapter: run a live keyword search
against one platform and print the normalised posts. Optionally ingest them
(create ParsedArticles + run the platform bridge) the same way a SOCIAL seed
would during a scheduled crawl.

Usage:
  python manage.py test_apify --platform x --terms "Debswana" --terms "diamonds"
  python manage.py test_apify --platform facebook --terms "Botswana mining" --max 20
  python manage.py test_apify --platform x --terms "Debswana" --seed 3 --ingest
  python manage.py test_apify --platform x --terms "Debswana" --token apify_api_xxx
  python manage.py test_apify --platform x --terms "Debswana" --token apify_api_xxx --task myuser/x-mentions-task

Requires a token for the platform: --token, else the platform's entry in
settings CRAWLER["APIFY_TOKENS"] (APIFY_API_TOKEN_X / _FACEBOOK / _INSTAGRAM /
_LINKEDIN), else the shared APIFY_API_TOKEN — see fetch_mentions()'s docstring.
Without one, fetch_mentions returns an empty list (and this command says so)
rather than erroring. --token is handy for smoke-testing a new Apify account's
token before adding it to .env.

--task runs a saved Apify Task instead of the platform's bare Actor (see
fetch_mentions()'s docstring and apify.py's _run_task()) — handy for
smoke-testing a Task's console-configured input (proxy, cookies, etc.) before
adding it to .env as APIFY_TASK_X / _FACEBOOK / _INSTAGRAM / _LINKEDIN.
"""
from django.core.management.base import BaseCommand, CommandError

from discovery.models import SeedSource, SourceType
from discovery.services.apify import fetch_mentions
from fetcher.social_ingest import ingest_social_post


class Command(BaseCommand):
    help = "Run an Apify social search for keywords and optionally ingest the posts."

    def add_arguments(self, parser):
        parser.add_argument(
            "--platform", default="x",
            help="x | facebook | instagram | linkedin (default: x).",
        )
        parser.add_argument(
            "--terms", dest="terms", action="append", metavar="TERM",
            help="Keyword to search for. Repeatable. Required.",
        )
        parser.add_argument(
            "--max", type=int, default=10, help="Max posts to fetch (default: 10).",
        )
        parser.add_argument(
            "--ingest", action="store_true",
            help="Also ingest the posts (create ParsedArticles + run the bridge).",
        )
        parser.add_argument(
            "--seed", type=int, default=None,
            help="SeedSource id to attribute ingested posts to. Required with --ingest.",
        )
        parser.add_argument(
            "--token", default=None,
            help="Apify API token to use for this run, overriding APIFY_TOKENS/"
                 "APIFY_API_TOKEN — handy for smoke-testing a new account's token.",
        )
        parser.add_argument(
            "--task", dest="task_id", default=None,
            help="Apify Task id/name to run instead of the platform's bare Actor, "
                 "overriding APIFY_TASKS — handy for smoke-testing a saved Task's "
                 "config before adding it to .env.",
        )

    def handle(self, *args, **options):
        # Social posts routinely contain emoji; the Windows console is cp1252 and
        # would crash on them. Degrade unprintable characters instead of dying.
        import sys
        try:
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

        platform = options["platform"]
        terms = options["terms"]
        if not terms:
            raise CommandError("At least one --terms value is required.")

        self.stdout.write(f"Searching {platform} for {terms} (max {options['max']})...")
        posts = fetch_mentions(platform, terms, max_items=options["max"],
                               token=options["token"], task_id=options["task_id"])

        if not posts:
            self.stdout.write(self.style.WARNING(
                "No posts returned. Check the token (--token, APIFY_TOKENS, or "
                "APIFY_API_TOKEN), the task/actor for this platform (--task, "
                "APIFY_TASKS, or APIFY_ACTORS), and that the search terms have "
                "recent activity."
            ))
            return

        self.stdout.write(self.style.SUCCESS(f"\n{len(posts)} post(s):\n"))
        for p in posts:
            who = p.get("author") or p.get("author_handle") or "?"
            self.stdout.write(f"  - [{who}] {p.get('title', '')[:80]}")
            self.stdout.write(f"    {p.get('url', '')}")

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

        self.stdout.write(f"\nIngesting {len(posts)} post(s) under seed '{seed.name}'...")
        new = skipped = 0
        for p in posts:
            article = ingest_social_post(seed, p)
            if article is None:
                skipped += 1
            else:
                new += 1

        self.stdout.write(self.style.SUCCESS(
            f"\nDone. Ingested {new} new, skipped {skipped} (already seen / no URL)."
        ))
