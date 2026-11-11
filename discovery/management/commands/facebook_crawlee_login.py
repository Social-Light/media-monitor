"""
discovery/management/commands/facebook_crawlee_login.py

Capture a logged-in Facebook session for
discovery/services/crawlee_facebook_group.py (the Crawlee-based Facebook
Group scraper prototype).

Same philosophy as x_scraper_login.py / linkedin_crawlee_login.py, and for
the same reason: scripting Facebook's own login form is exactly the part
most likely to trip its bot detection, and a checkpoint/2FA challenge can't
be answered by code anyway. This command never sees a username or password.
Instead:

  1. Opens a real, VISIBLE Chromium window at https://www.facebook.com/login.
  2. You log in normally, by hand — solve whatever checkpoint Facebook asks
     for, same as any other browser.
  3. Back in the terminal, press Enter once you're looking at your Facebook
     feed (logged in).
  4. This command saves the resulting Playwright storage_state (cookies) to
     --out (defaults to settings CRAWLER["FACEBOOK_CRAWLEE_STORAGE_STATE"]).

The saved file IS the session — treat it like a password. Keep it outside
the repo, never commit it, and expect to redo this whenever the session
expires, you get logged out elsewhere, or the account gets checkpointed.

Facebook is the most aggressive of the platforms this codebase automates
against at flagging automated sessions — see discovery/services/
crawlee_facebook_group.py's module docstring's ToS note before using this at
all. Use a disposable/non-primary account you are prepared to lose, not one
anyone depends on. Whoever runs this should also already be a member of any
private Group you intend to point the scraper at — this command only
captures the login, it does not join groups for you.

Must run somewhere with a display (or an X server / Xvfb) — this cannot run
truly headless, the whole point is a human driving the browser:

    docker exec -it crawler_web python manage.py facebook_crawlee_login

(Needs X forwarding, VNC, or similar to actually see the window — see
DEPLOY.md's "X scraper session" section for the container setup this needs;
the same setup applies here.)

Usage:
  python manage.py facebook_crawlee_login
  python manage.py facebook_crawlee_login --out /path/to/facebook_storage_state.json
"""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from playwright.sync_api import sync_playwright

LOGIN_URL = "https://www.facebook.com/login"


class Command(BaseCommand):
    help = "Interactively capture a logged-in Facebook session for the Crawlee Group scraper prototype."

    def add_arguments(self, parser):
        parser.add_argument(
            "--out", dest="out", default=None,
            help="Where to save the storage_state JSON. Defaults to settings "
                 "CRAWLER['FACEBOOK_CRAWLEE_STORAGE_STATE'] (must be set if omitted).",
        )
        parser.add_argument(
            "--nav-timeout", type=int, default=30000,
            help="Milliseconds to wait for the login page to load (default: 30000).",
        )

    def handle(self, *args, **options):
        out_path = options["out"] or settings.CRAWLER.get("FACEBOOK_CRAWLEE_STORAGE_STATE", "")
        if not out_path:
            raise CommandError(
                "No output path — pass --out or set FACEBOOK_CRAWLEE_STORAGE_STATE "
                "in the environment."
            )

        self.stdout.write(f"Opening a browser window at {LOGIN_URL} ...")
        self.stdout.write("Log in there by hand (including any checkpoint), "
                           "then come back here.")
        self.stdout.write(self.style.WARNING(
            "Reminder: Facebook is the most aggressive platform this project automates "
            "against at detecting automated sessions — use a disposable account."
        ))

        # --no-sandbox: required to launch Chromium as root in this project's
        # containers (verified — launch fails with a zygote/sandbox error
        # without it). headless=False here regardless, since a human needs
        # to see and drive this window.
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=False, args=["--no-sandbox"])
            try:
                context = browser.new_context()
                page = context.new_page()
                page.goto(LOGIN_URL, timeout=options["nav_timeout"])

                input("\nPress Enter once you're logged in and looking at your Facebook feed... ")

                context.storage_state(path=out_path)
            finally:
                browser.close()

        self.stdout.write(self.style.SUCCESS(f"\nSession saved to {out_path}"))
        self.stdout.write(
            "Treat this file as a credential: keep it outside the repo, never commit it. "
            "Verify it with: python manage.py test_facebook_crawlee "
            "--group-url \"https://facebook.com/groups/<id>\" --max 5"
        )
