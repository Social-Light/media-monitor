"""
scripts/x_scraper_cookies_to_storage_state.py

Alternative to scripts/x_scraper_login_local.py: builds a Playwright
storage_state JSON (what discovery/services/x_scraper.py needs) from cookies
exported out of a browser where you're ALREADY logged into X — no automated
Chromium login window, no playwright/chromium install required at all.

Same principle as x_scraper_login_local.py: this never touches a username or
password, and doesn't script the login itself. It just repackages a session
you created yourself, by hand, in your everyday browser.

Same account-risk warning as ever: whichever account's cookies you feed this
is the account at ban risk once this session gets replayed by the automated
scraper (see discovery/services/x_scraper.py's module docstring and
DEPLOY.md's "X scraper session" section). Use a secondary/throwaway account,
not your personal or brand account, unless you're comfortable with that risk.

How to get the input file:
  1. Log into x.com normally in your regular browser, on the account you
     want to use.
  2. Install a cookie-export extension that can read httpOnly cookies (plain
     page JavaScript / DevTools' "Application" copy-value can't) — Cookie-
     Editor (Chrome/Firefox) is the standard choice.
  3. On x.com, open Cookie-Editor → Export → Export as JSON. Save it
     anywhere, e.g. x_cookies.json.

Usage:
  python x_scraper_cookies_to_storage_state.py x_cookies.json --out x_storage_state.json

Then copy the resulting file to the server's X_SCRAPER_STORAGE_STATE path
(see .env — currently /app/secrets/x_storage_state.json inside the
crawler_web container, which bind-mounts to media-monitor/secrets/ on the
host) and delete both the cookie export and the local storage_state copy —
treat both as credentials.

Limitations:
  Only cookies are captured — Cookie-Editor has no equivalent export for a
  page's localStorage. X's session is cookie-based (auth_token/ct0 etc.), so
  this is normally sufficient; x_scraper.py's own session-health check
  (`manage.py test_x_scraper`) is the way to confirm it actually worked. If
  it reports "logged_out" despite fresh cookies, that's a sign X's auth has
  started relying on localStorage state too, and the interactive
  x_scraper_login_local.py / manage.py x_scraper_login flow (a real browser,
  real login) is the fallback.
"""
import argparse
import json
import sys

_SAME_SITE_MAP = {
    "no_restriction": "None",
    "unspecified":     "Lax",
    "lax":             "Lax",
    "strict":          "Strict",
    "none":            "None",
}

# Cookie-Editor's export includes cookies for the exact site you exported
# from, but be defensive in case a broader export (e.g. "export all") is fed
# in by mistake — only carry over cookies that actually belong to X.
_ALLOWED_DOMAIN_SUFFIXES = (".x.com", "x.com", ".twitter.com", "twitter.com")


def _convert_cookie(raw: dict) -> dict | None:
    domain = (raw.get("domain") or "").lower()
    if not any(domain == suf or domain.endswith(suf) for suf in _ALLOWED_DOMAIN_SUFFIXES):
        return None

    name  = raw.get("name")
    value = raw.get("value")
    if not name or value is None:
        return None

    if raw.get("session"):
        expires = -1
    else:
        expiration = raw.get("expirationDate")
        expires = int(expiration) if expiration else -1

    same_site_raw = str(raw.get("sameSite") or "").lower()

    return {
        "name":     name,
        "value":    value,
        "domain":   raw.get("domain", ""),
        "path":     raw.get("path", "/") or "/",
        "expires":  expires,
        "httpOnly": bool(raw.get("httpOnly", False)),
        "secure":   bool(raw.get("secure", True)),
        "sameSite": _SAME_SITE_MAP.get(same_site_raw, "Lax"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cookies_json", help="Path to the cookie export (Cookie-Editor 'Export as JSON').")
    parser.add_argument("--out", default="x_storage_state.json",
                         help="Where to write the Playwright storage_state JSON (default: x_storage_state.json).")
    args = parser.parse_args()

    with open(args.cookies_json) as f:
        raw_cookies = json.load(f)

    if not isinstance(raw_cookies, list):
        sys.exit(
            "Expected a JSON array of cookie objects (Cookie-Editor's 'Export as JSON' format) — "
            f"got a {type(raw_cookies).__name__} instead."
        )

    cookies = [c for c in (_convert_cookie(r) for r in raw_cookies) if c]
    if not cookies:
        sys.exit(
            "No x.com/twitter.com cookies found in that export. Make sure you exported from "
            "x.com (not another site) and that you're logged in there."
        )

    essential_present = any(c["name"] in ("auth_token", "ct0") for c in cookies)
    if not essential_present:
        print(
            "Warning: neither 'auth_token' nor 'ct0' cookie found — this export may not include "
            "httpOnly cookies (plain DevTools copy can't read them; Cookie-Editor can). The "
            "resulting session will likely fail. Continuing anyway.",
            file=sys.stderr,
        )

    storage_state = {"cookies": cookies, "origins": []}
    with open(args.out, "w") as f:
        json.dump(storage_state, f, indent=2)

    print(f"Wrote {len(cookies)} X cookie(s) to {args.out}")
    print("Treat this file as a credential: copy it to the server's X_SCRAPER_STORAGE_STATE path, "
          "then delete both this file and your cookie export — don't leave either sitting around.")


if __name__ == "__main__":
    main()
