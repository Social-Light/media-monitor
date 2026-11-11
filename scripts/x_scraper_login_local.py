"""
scripts/x_scraper_login_local.py

Standalone version of `manage.py x_scraper_login` for running on a machine
that does NOT have the media-monitor Django project installed — e.g. your
own laptop, over a VNC-less SSH session into the server. Depends on nothing
but Playwright.

Why this exists separately from the management command: the Django command
needs the whole project (Django, Postgres/Redis clients, NLTK, spaCy, every
requirements.txt dependency) importable just to run one browser-login flow —
completely unnecessary weight for a one-off session capture, and often not
even installable cleanly on Windows. This script does the exact same thing
with a single pip install.

Usage (on your own machine, with a real display):
  pip install playwright
  playwright install chromium
  python x_scraper_login_local.py
  # or: python x_scraper_login_local.py --out my_session.json

Then copy the resulting JSON file to the server at the path configured in
X_SCRAPER_STORAGE_STATE (see .env) — e.g. via `scp`, or by dragging it into
VS Code's Explorer sidebar if you're connected to the server over Remote-SSH.

Never touches a username or password — a visible browser opens, you log in
by hand (including any verification challenge), and this only harvests the
resulting session cookies once you confirm you're logged in.
"""
import argparse

from playwright.sync_api import sync_playwright

LOGIN_URL = "https://x.com/login"
DEFAULT_OUT = "x_storage_state.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=DEFAULT_OUT,
                         help=f"Where to save the storage_state JSON (default: {DEFAULT_OUT}).")
    parser.add_argument("--nav-timeout", type=int, default=30000,
                         help="Milliseconds to wait for the login page to load (default: 30000).")
    args = parser.parse_args()

    print(f"Opening a browser window at {LOGIN_URL} ...")
    print("Log in there by hand (including any verification step), then come back here.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.goto(LOGIN_URL, timeout=args.nav_timeout)

            input("\nPress Enter once you're logged in and looking at your X timeline... ")

            context.storage_state(path=args.out)
        finally:
            browser.close()

    print(f"\nSession saved to {args.out}")
    print("Treat this file as a credential. Copy it to the server's X_SCRAPER_STORAGE_STATE "
          "path, then delete your local copy — don't leave it sitting on your laptop.")


if __name__ == "__main__":
    main()
