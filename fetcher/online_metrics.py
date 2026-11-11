"""
fetcher/online_metrics.py
────────────────────────────
A VENDORED COPY of the platform's `monitor/online_metrics.py` (socialmonitor),
kept identical for the same reason fetcher/relevancy.py is — the crawler and
the platform are separate codebases sharing a database, not a Python
environment, so this can't just be imported across repos. If the platform's
AVE formula or KNOWN_ONLINE_REACH table changes, update this file to match.

Automatic AVE (Advertising Value Equivalency) estimation for online coverage.

Before this, every OnlineArticle/CompetitorArticle created by the crawler
bridge (media-monitor's fetcher/bridge.py) defaulted to ave=0 — nothing ever
computed it automatically. The only place `ave` was ever set was a human
typing a number into the edit form or a CSV upload (see monitor/views.py's
`ave=float(data.get('ave', 0) or 0)` handlers). article-extractor's print
pipeline and the crawler's own social-post bridge (fetcher/bridge.py's
`_social_ave`) already auto-compute AVE for their channels; online coverage
was the one gap.

Formula mirrors article-extractor's print AVE calc for consistency across
channels (extractor.py's `calculate_ave`):

    AVE = base_rate × (reach / 1000) × sentiment_multiplier

Online coverage has no print "page position", so there's no page_multiplier
term here — everything else matches, including the sentiment weights, so an
org comparing print vs. online AVE isn't comparing two unrelated scales.

Reach figures below are real, verified monthly-traffic numbers for outlets
this platform already has in its media-source directory (from a media-source
export) — not invented. Any outlet not listed falls back to the same
conservative default article-extractor already uses for an unmatched print
publisher (reach=5000), so an unknown site doesn't silently score 0 nor get
an inflated number pulled from nowhere. Extend KNOWN_ONLINE_REACH as real
traffic data for more outlets becomes available.
"""
from urllib.parse import urlparse

# domain -> verified monthly reach (unique visitors / readership estimate).
KNOWN_ONLINE_REACH = {
    'businessweekly.co.bw':        161000,
    'guardiansun.co.bw':           362000,
    'mmegi.bw':                    833000,
    'sundaystandard.info':         684000,
    'thegazette.news':             381600,
    'thepatriot.co.bw':            351600,
    'thevoicebw.com':             1300000,
    'weekendpost.co.bw':           446000,
    'iol.co.za':                10850000,
    'moneyweb.co.za':            2504000,
    'techcentral.co.za':          750370,
    'mybroadband.co.za':       10000000,
    'businessinsider.com':     67940000,
    'africa.businessinsider.com': 2955000,
    'voanews.com':               2526000,
    'eastleighvoice.co.ke':       234785,
    # 2026-10-08: copied from the MediaSource directory for every directory outlet
    # that has appeared in coverage, so media-monitor's vendored copy (which can't
    # query the directory) values them too. The platform still checks the live
    # directory for anything added later.
    'msn.com': 511600000,
    'reuters.com': 101500000,
    'researchgate.net': 100000000,
    'bloomberg.com': 40300000,
    'enca.com': 37330000,
    'sabcnews.com': 28900000,
    'news24.com': 15850000,
    'citizen.co.za': 7428000,
    'dailymaverick.co.za': 7202000,
    'timeslive.co.za': 4700000,
    'snl24.com': 3310000,
    'businesslive.co.za': 2400000,
    'worldathletics.org': 2216000,
    'sundayworld.co.za': 1683000,
    'mg.co.za': 979426,
    'ifc.org': 892000,
    'africa.com': 710000,
    'english.news.cn': 686125,
    'wsws.org': 677212,
    'herald.co.zw': 649000,
    'pressreader.com': 622800,
    'techpoint.africa': 465141,
    'allafrica.com': 431872,
    'bizcommunity.com': 429852,
    'newzimbabwe.com': 427036,
    'theafricareport.com': 362772,
    'flotrack.org': 348590,
    'opportunitiesforafricans.com': 268500,
    'itweb.co.za': 262420,
    'fnbbotswana.co.bw': 260600,
    'forbesafrica.com': 232400,
    'fintechfutures.com': 225709,
    'clubofmozambique.com': 194741,
    'btc.bw': 194200,
    'absa.co.bw': 179991,
    'athletics.africa': 173000,
    'miningweekly.com': 164872,
    'miningmx.com': 159762,
    'cnbcafrica.com': 154782,
    'rsm.global': 147900,
    'botswanaunplugged.com': 142000,
    'euromoney.com': 121234,
    'techafricanews.com': 117443,
    'sports247.ng': 113736,
    'telecompaper.com': 105533,
    'sc.com': 77500,
    'howwemadeitinafrica.com': 66900,
    'energycapitalpower.com': 65433,
    'thecondia.com': 64905,
    'ub.bw': 61347,
    'botswana.accessbankplc.com': 58100,
    'knysnaplettherald.com': 55052,
    'itweb.africa': 49708,
    'itnewsafrica.com': 47466,
    'polity.org.za': 42613,
    'letshego.com': 41100,
    'cfi.co': 38391,
    'globalbankingandfinance.com': 37100,
    'dabafinance.com': 28929,
    'africanfinancials.com': 19000,
    'africanminingmarket.com': 15390,
    '263chat.com': 10405,
    'african-markets.com': 6000,
    'africaoutlookmag.com': 5500,
    'bse.co.bw': 5488,
    'dailynews.gov.bw': 4277,
    'idexonline.com': 3700,
    'marketscreener.com': 2300,
    'bwtechzone.com': 2211,
}

# 2026-10-08: outlets the crawler/Mediahost cover heavily that had no entry anywhere
# and were all falling back to DEFAULT_REACH (93% of Sept 2026 online rows, e.g.
# MyJoyOnline at reach 5,000 → BWP 1,250/article). Monthly visits from Similarweb
# (or the publisher's own readership figure where noted), looked up 2026-10-08.
# Rough, third-party estimates, so round numbers; refresh when better data exists.
RESEARCHED_ONLINE_REACH = {
    'myjoyonline.com':      2700000,
    'citinewsroom.com':     1200000,
    'pulse.com.gh':         1600000,
    'graphic.com.gh':        620000,
    'yen.com.gh':            617000,
    'gbcghanaonline.com':    200000,   # ~6.7K unique visitors/day
    'adomonline.com':         30000,
    'ghanaiantimes.com.gh':   28000,
    'ewn.co.za':            1510000,
    'briefly.co.za':        1300000,
    'sowetanlive.co.za':    1500000,   # publisher: "more than 1.5 million readers each month"
    'sowetan.co.za':        1500000,
}

DEFAULT_REACH = 5000    # unmatched-outlet fallback — same figure article-extractor uses for an unknown print publisher

# A global site's whole monthly audience (NYT 665M, MSN 511M in the media-source
# directory) does not see one article about a Botswana client; uncapped, one MSN
# syndication would be worth more than a year of local coverage. Cap at roughly the
# largest regional outlets (News24/IOL ~11-16M).
MAX_ARTICLE_REACH = 15000000

BASE_RATE = 250.0       # flat rate-card placeholder, matching article-extractor's unknown-publisher base_rate,
                         # denominated in Botswana Pula (this platform's home currency).
                         # Only reach is verified per-outlet below; a differentiated real ad-rate card isn't
                         # available, so the rate stays uniform and reach (real where known) drives the AVE
                         # difference between a major outlet and an unknown one.

# South African clients (Organization.country == "South Africa", e.g. L'Oréal South
# Africa, Economic Freedom Fighters) want AVE reported in Rand, not Pula — a BWP
# rate card handed to a ZAR client is the wrong currency, not just the wrong number.
# No differentiated ZAR rate card exists either, so BASE_RATE is carried across at
# the BWP->ZAR spot rate (~1.19 as of 2026-09-18; revisit if it drifts materially).
BWP_TO_ZAR = 1.19
ZAR_BASE_RATE = round(BASE_RATE * BWP_TO_ZAR, 2)

# Same weights article-extractor's print AVE uses, so a positive/negative story
# is valued consistently whether it ran in print or online.
SENTIMENT_MULTIPLIER = {'positive': 1.2, 'neutral': 1.0, 'negative': 0.8, 'mixed': 1.0}


_SECOND_LEVEL = {'co', 'com', 'org', 'gov', 'ac', 'net', 'edu'}


def _domain(source_or_url: str) -> str:
    """Bare host from a domain, source name, or full URL. '' if nothing parseable
    or if it is an outlet *name* ("mmegi online") rather than a host."""
    raw = (source_or_url or '').strip().lower()
    if not raw:
        return ''
    netloc = urlparse(raw).netloc or urlparse('//' + raw).netloc
    netloc = netloc.split(':')[0]
    if '.' not in netloc or ' ' in netloc:
        return ''
    return netloc[4:] if netloc.startswith('www.') else netloc


def _host_candidates(host: str):
    """host, then its parent domains (sundaytimes.timeslive.co.za → timeslive.co.za),
    never down to a bare public suffix like co.za."""
    parts = host.split('.')
    while len(parts) >= 2:
        if len(parts) == 2 and parts[0] in _SECOND_LEVEL:
            break
        yield '.'.join(parts)
        parts = parts[1:]


def _resolve_host(source: str, url: str = '') -> str:
    """Prefer the article URL's host (Mediahost/CSV rows often carry an outlet
    name like "the patriot on sunday" as source), then the source."""
    return _domain(url) or _domain(source)


def _directory_reach() -> dict:
    """The platform also consults its MediaSource directory here; the crawler has
    no mirror of that table, so it returns nothing. The platform's
    `manage.py refresh_online_metrics --days N --apply` upgrades crawler rows
    for directory-only outlets afterwards."""
    return {}


def lookup_online_reach(source: str, url: str = '', use_directory: bool = True) -> int:
    """Known monthly reach for the outlet, or 0 if nothing is known about it.
    Order: verified table, researched table, MediaSource directory, each tried for
    the host and then its parent domains. Capped at MAX_ARTICLE_REACH."""
    host = _resolve_host(source, url)
    if not host:
        return 0
    directory = _directory_reach() if use_directory else {}
    for cand in _host_candidates(host):
        for table in (KNOWN_ONLINE_REACH, RESEARCHED_ONLINE_REACH, directory):
            if table.get(cand):
                return min(int(table[cand]), MAX_ARTICLE_REACH)
    return 0


def estimate_online_reach(source: str, url: str = '') -> int:
    """lookup_online_reach() with the DEFAULT_REACH fallback — never 0."""
    return lookup_online_reach(source, url) or DEFAULT_REACH


def calculate_online_ave(source_or_url: str, sentiment: str = 'neutral', org_country: str = '',
                         reach: int = 0, url: str = '') -> float:
    """
    Estimate AVE for one piece of online coverage:
    base_rate × (reach / 1000) × sentiment_multiplier.

    Args:
        source_or_url: the article's source/domain/URL — only the host is used.
        sentiment:      'positive' | 'neutral' | 'negative' | 'mixed' (case-insensitive).
        org_country:    the covered organisation's Organization.country — determines the
                         rate card's currency (ZAR for "South Africa", BWP otherwise).
        reach:          the row's reach if already known; otherwise estimated.
        url:            the article URL, preferred over source_or_url for the host.

    Never raises — unrecognised input falls back to DEFAULT_REACH and neutral
    sentiment, same fail-open posture as the rest of the bridge.
    """
    reach = min(int(reach or 0), MAX_ARTICLE_REACH) or estimate_online_reach(source_or_url, url)
    mult = SENTIMENT_MULTIPLIER.get((sentiment or 'neutral').strip().lower(), 1.0)
    base_rate = ZAR_BASE_RATE if (org_country or '').strip() == 'South Africa' else BASE_RATE
    return round(base_rate * (reach / 1000) * mult, 2)
