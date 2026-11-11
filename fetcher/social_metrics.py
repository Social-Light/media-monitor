"""
fetcher/social_metrics.py — mirror of social-light-platform monitor/social_metrics.py; keep both in sync.

Rough AVE (Advertising Value Equivalency) estimation for social media posts,
for the same reason monitor/online_metrics.py exists for OnlineArticle: the
crawler bridge's own AVE formula (media-monitor's fetcher/bridge.py's
`_social_ave`, AVE = reach * AVE_RATE) is correct, but `reach` is the post's
author/page follower count — and for most social captures that number is
simply never available (search-provider-sourced posts, small/individual
accounts an Apify actor didn't return a follower count for, etc). Missing
reach silently becomes reach=0, so ave=0 — not wrong maths, just no input to
work with. As of 2026-09-23 this was 106 of 124 SocialMediaPost rows for
L'Oréal South Africa alone (Instagram/Facebook 100%, LinkedIn/Twitter partial).

This estimates a stand-in reach when the real follower count is missing, then
applies the SAME formula the bridge already uses (reach * AVE_RATE, ZAR-
converted for South African orgs) — so a backfilled value sits on the same
scale as a real one, it just isn't measured, it's estimated. Rough by design:
this is a fallback for absent data, not a scrape.

Two tiers, same shape as online_metrics.py's KNOWN/DEFAULT split:

  KNOWN_SOCIAL_REACH — a handful of large, recognisable accounts that turn up
    repeatedly in coverage (the org's own official pages, and major media/
    business outlets whose posts about the org get captured) matched by a
    fragment of their URL or handle. Figures are real follower/like counts
    looked up at the time they were added (see each entry's comment), not
    invented — extend this table as more recurring accounts are identified.

  DEFAULT_SOCIAL_REACH — conservative, order-of-magnitude fallback per
    platform for everything else: individual users, small/UGC accounts,
    unlisted pages. These are NOT measured — they're a rough floor so an
    unmeasurable post scores *something* representative of its platform
    rather than nothing. Revise if a platform's typical captured-account size
    turns out to be systematically bigger or smaller than assumed here.
"""
from urllib.parse import urlparse

from fetcher.online_metrics import BWP_TO_ZAR

AVE_RATE = 0.35  # mirrors media-monitor settings CRAWLER["AVE_RATE"] / fetcher/bridge.py's _social_ave

# Facebook PAGE SLUG (the path segment right after facebook.com/, lowercase)
# -> verified follower/like count. Matched exactly against that one path
# segment, never as a loose substring — a page slug like "lorealgroupe" also
# turns up as a hashtag/keyword inside unrelated people's LinkedIn or
# Facebook post-URL slugs (e.g. .../posts/amandine-crest_lorealgroupe-culture-...),
# and a naive "fragment in url" search would misattribute that individual's
# post to the L'Oréal Groupe page itself. Exact-segment matching avoids that.
KNOWN_FACEBOOK_PAGE_REACH = {
    'lorealgroupe':          2_830_000,  # looked up 2026-09-23
    'lorealsouthafrica':     2_800_000,  # looked up 2026-09-23
    # Regional L'Oréal pages seen in coverage — not individually verified;
    # rough order-of-magnitude estimate for a major-market regional FB page.
    'lorealphilippines':       500_000,
    'lorealmiddleeast':        400_000,
    'lorealegypt':             300_000,
    'lorealparissouthafrica':  400_000,
    'lorealprofessionnelsa':   100_000,
    # Major business/trade media FB pages that recur in this org's coverage —
    # rough order-of-magnitude estimates from general knowledge of each
    # outlet's scale, not individually verified follower counts.
    'bloombergbusiness':     5_000_000,
    'cnbcinternational':      3_000_000,
    'wwd':                    1_500_000,
    'businessoffashion':        700_000,
    'bfmbusiness':              800_000,
    'insead':                   400_000,
}

# Facebook numeric page id -> reach, for old-style facebook.com/pages/<name>/<id>
# URLs where the slug itself doesn't carry the page name.
KNOWN_FACEBOOK_ID_REACH = {
    '759547667539194': 2_800_000,  # L'Oréal South Africa Pty. Ltd. — same page as lorealsouthafrica above
}

# External (non-facebook.com) domain -> verified/rough reach, matched against
# the URL's own hostname (exact host or a subdomain of it), never a substring
# of the whole URL — same false-positive concern as the Facebook slugs above.
KNOWN_DOMAIN_REACH = {
    'wwd.com':      1_000_000,  # rough
    'fortune.com':  6_000_000,  # rough
    'sanofi.com':     300_000,  # rough
}

# Conservative rough floor per platform for anything not in KNOWN_SOCIAL_REACH
# (the large majority — individual/UGC/small-business accounts).
DEFAULT_SOCIAL_REACH = {
    'Facebook':       2000,
    'Facebook Group': 1500,
    'Instagram':      3000,
    'LinkedIn':        800,
    'Twitter':        2500,
    'X':              2500,
    'YouTube':        2000,
    'TikTok':         3000,
    'Other':          1500,
}
DEFAULT_REACH_FALLBACK = 1500  # unknown/blank platform value


def estimate_social_reach(url: str, platform: str = '') -> int:
    """
    Rough stand-in reach for a social post with no real follower count.

    Matches `url` against a known Facebook page slug, a known Facebook page
    id (old-style /pages/<name>/<id> URLs), or a known external domain —
    each an exact match against the relevant URL component, never a loose
    substring search of the whole URL (see KNOWN_FACEBOOK_PAGE_REACH's
    docstring comment for why that matters). Falls back to
    DEFAULT_SOCIAL_REACH[platform], then DEFAULT_REACH_FALLBACK if the
    platform itself isn't recognised.
    """
    raw = (url or '').strip().lower()
    default = DEFAULT_SOCIAL_REACH.get((platform or '').strip(), DEFAULT_REACH_FALLBACK)
    if not raw:
        return default

    parsed = urlparse(raw if '://' in raw else '//' + raw)
    host = parsed.netloc[4:] if parsed.netloc.startswith('www.') else parsed.netloc
    segments = [s for s in parsed.path.split('/') if s]

    if host in ('facebook.com', 'm.facebook.com'):
        if segments:
            if segments[0] == 'pages' and len(segments) >= 3 and segments[2] in KNOWN_FACEBOOK_ID_REACH:
                return KNOWN_FACEBOOK_ID_REACH[segments[2]]
            if segments[0] in KNOWN_FACEBOOK_PAGE_REACH:
                return KNOWN_FACEBOOK_PAGE_REACH[segments[0]]
        return default

    for domain, reach in KNOWN_DOMAIN_REACH.items():
        if host == domain or host.endswith('.' + domain):
            return reach

    return default


def calculate_social_ave(url: str, platform: str = '', org_country: str = '', reach: int = 0) -> tuple[int, float]:
    """
    Rough (reach, ave) pair for a social post.

    Args:
        url:         the post's permalink — checked against known accounts.
        platform:    'Facebook' | 'Instagram' | 'LinkedIn' | 'Twitter' | ... —
                     drives the DEFAULT_SOCIAL_REACH fallback.
        org_country: the covered organisation's Organization.country — ZAR
                     conversion for "South Africa", same as the bridge's
                     _social_ave and online_metrics.calculate_online_ave.
        reach:       the post's existing reach, if any. Used as-is (real data
                     always wins) when it's already non-zero; only estimated
                     when reach is 0/unknown.

    Returns:
        (reach, ave) — reach is either the input reach unchanged, or the
        estimate from estimate_social_reach(); ave = reach * AVE_RATE,
        rounded to 2 decimal places, ZAR-adjusted for South African orgs.
        Never raises.
    """
    resolved_reach = reach if reach else estimate_social_reach(url, platform)
    rate = AVE_RATE * BWP_TO_ZAR if (org_country or '').strip() == 'South Africa' else AVE_RATE
    return resolved_reach, round(resolved_reach * rate, 2)
