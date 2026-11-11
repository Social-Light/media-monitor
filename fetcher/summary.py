"""
fetcher/summary.py
──────────────────
Build the summary stored on platform OnlineArticle / CompetitorArticle rows.

The parser stores the page's <meta name="description"> as the summary. Many
sites leave it empty, repeat the headline, or use one site-wide blurb ("The
latest political news stories in Ghana…"), so about one platform row in ten
carried no real summary and reports (and the AI outlook) only saw the headline.

build_summary() keeps a meta description that is real, otherwise writes one
from the body: the lead paragraph(s), skipping datelines, bylines, captions and
a repeated headline. It then appends up to two body sentences that name an
upcoming date (e.g. "…the annual general meeting on 18 November 2026…"), since
those are what clients need to plan around and they rarely sit in the lead.

Pure functions, never raise.
"""
import re
from datetime import date, timedelta

LEAD_MIN = 280          # keep adding lead sentences until at least this long
LEAD_PARA_MIN = 160    # ...but stop at a paragraph end once this long
LEAD_MAX = 600          # never let the lead run past this
SENTENCE_MAX = 320      # a "sentence" longer than this is OCR/run-on noise
MAX_DATED = 2           # upcoming-date sentences appended after the lead
FORWARD_DAYS = 200      # how far ahead an upcoming date may be

_MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july',
           'august', 'september', 'october', 'november', 'december']
_MON = {m: i + 1 for i, m in enumerate(_MONTHS)}
_MON.update({m[:3]: i + 1 for i, m in enumerate(_MONTHS)})
_MON['sept'] = 9
# Month tokens are capitalised (so the verb "may" never counts as May).
_MTOK = r'(?-i:(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec))\.?'
_DAY_FIRST = re.compile(r'\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?' + _MTOK + r'(?:,?\s+(\d{4}))?\b', re.I)
_MONTH_FIRST = re.compile(r'\b' + _MTOK + r'\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?', re.I)

_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]{2,}")
_STOP = set('the and for with that this from are was were has have had will its his her their they '
            'our you your not but all can more than into about after over also which who when what '
            'news latest stories story read online daily today said says'.split())
_BOILER = re.compile(
    r'(minutes? read|^photo\b|^image|^file photo|^share\b|^follow us|'
    r'^subscribe|^advertisement|^click here|^related:|^featured$|^\(?source:|all rights reserved|'
    r'^\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}$|^[A-Za-z]{3,9}\s*-?\s*\d{1,2}\s*,?-?\s*\d{4}$)', re.I)
_BYLINE = re.compile(r'^(by|written by|reporter:?)\s+\S', re.I)
# Photo captions: "(1st from L)", "(left)", "(M)", "(Pic: …)".
_CAPTION = re.compile(r'\((?:\d+(?:st|nd|rd|th)\s+from\b|(?:L|R|M|C|left|right|middle|cent(?:er|re))\s*[),]|(?:pic(?:ture)?|photo)\s*:)', re.I)
_SENT_SPLIT = re.compile(r'(?<=[.!?])["”’)]?\s+(?=["“‘(]?[A-Z0-9])')


def _norm(s):
    return re.sub(r'\s+', ' ', (s or '').replace('\x00', '')).strip()


_MOJIBAKE = re.compile('[âÃÂ][\x80-\xbf\u0152\u0153\u0160\u0161\u0178\u017d\u017e\u0192\u02c6\u02dc\u2013-\u203a\u20ac\u2122]|â\\s')
_ENDS_CLEAN = re.compile(r'[.!?…"”’)\]]\s*$')


def fix_mojibake(text):
    """Repair UTF-8 that was decoded as cp1252 ("donât" -> "don’t")."""
    if not text or not _MOJIBAKE.search(text):
        return text
    for enc in ('cp1252', 'latin-1'):
        try:
            fixed = text.encode(enc).decode('utf-8')
            if not _MOJIBAKE.search(fixed):
                return fixed
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    return text


def _content_words(s):
    return {w.lower().strip("'’-") for w in _WORD.findall(s or '')} - _STOP


def meta_is_weak(meta, title, body=''):
    """True when the meta description is not a usable summary of this article."""
    m, t = _norm(meta), _norm(title)
    if len(m) < 60:
        return True
    ml, tl = m.lower().rstrip(' .'), t.lower().rstrip(' .')
    if tl and (ml == tl or ml in tl or (tl in ml and len(ml) < len(tl) + 40)):
        return True
    words = _content_words(m)
    if body and len(body) > 300 and words:
        # A site-wide blurb shares almost nothing with the article itself.
        overlap = len(words & _content_words(body[:4000] + ' ' + t)) / len(words)
        if overlap < 0.3:
            return True
        # A description cut off mid-sentence ("…following their impressive"):
        # the body's own lead says the same thing in full.
        if not _ENDS_CLEAN.search(m) and lead_from_body(body, title):
            return True
    return False


def _paragraphs(body, title):
    tl = _norm(title).lower()
    for raw in re.split(r'\n\s*\n|\n', body or ''):
        p = _norm(raw)
        if not p:
            continue
        low = p.lower()
        if tl and (low == tl or low.startswith(tl) and len(p) < len(tl) + 20):
            continue
        if _BOILER.search(p) or (_BYLINE.match(p) and len(p) < 80):
            continue
        words = p.split()
        # Captions, kickers and datelines: short and without a full stop.
        if len(words) < 8 or (len(p) < 100 and not re.search(r'[.!?]["”’]?$', p)):
            continue
        yield p


def _sentences(text):
    return [s.strip() for s in _SENT_SPLIT.split(text) if s.strip()]


def lead_from_body(body, title=''):
    """The article's opening, cut at a sentence boundary, '' if none found."""
    out = ''
    for para in _paragraphs(body, title):
        for s in _sentences(para):
            if _CAPTION.search(s) or _MOJIBAKE.search(s):
                continue
            if len(s) > SENTENCE_MAX and not out:
                s = s[:SENTENCE_MAX].rsplit(' ', 1)[0] + '…'
            if out and len(out) + 1 + len(s) > LEAD_MAX:
                return out
            out = f'{out} {s}'.strip()
            if len(out) >= LEAD_MIN:
                return out
        if len(out) >= LEAD_PARA_MIN:
            return out  # a full opening paragraph beats padding from the next one
    return out


def _resolve(day, mon_tok, year_tok, ref):
    try:
        month = _MON[mon_tok.lower().rstrip('.')]
        day = int(day)
        if year_tok:
            return date(int(year_tok), month, day)
        d = date(ref.year, month, day)
        return d if d >= ref - timedelta(days=7) else date(ref.year + 1, month, day)
    except (KeyError, ValueError, TypeError):
        return None


def upcoming_dates(text, ref):
    """Dates in `text` that fall after `ref` and within FORWARD_DAYS."""
    found = []
    for m in _DAY_FIRST.finditer(text):
        found.append(_resolve(m.group(1), m.group(2), m.group(3), ref))
    for m in _MONTH_FIRST.finditer(text):
        found.append(_resolve(m.group(2), m.group(1), m.group(3), ref))
    return [d for d in found if d and ref < d <= ref + timedelta(days=FORWARD_DAYS)]


def dated_sentences(body, title, ref, skip=''):
    """Up to MAX_DATED body sentences naming an upcoming date, in body order."""
    if not ref:
        return []
    out, seen = [], _norm(skip)
    for para in _paragraphs(body, title):
        for s in _sentences(para):
            if len(s) > SENTENCE_MAX or s in seen or _MOJIBAKE.search(s) \
                    or not upcoming_dates(s, ref):
                continue
            words = _content_words(s)
            if words and len(words & _content_words(seen + ' ' + ' '.join(out))) / len(words) > 0.7:
                continue  # restates the lead or a sentence already taken
            out.append(s)
            if len(out) >= MAX_DATED:
                return out
    return out


def build_summary(title, meta, body, published=None):
    """
    The summary to store for an article. `published` is the article's date
    (date or datetime); it anchors which dates count as "upcoming".
    """
    try:
        meta = fix_mojibake(_norm(meta))
        body = fix_mojibake((body or '').replace('\x00', ''))
        ref = published.date() if hasattr(published, 'date') and callable(published.date) else published
        base = meta if not meta_is_weak(meta, title, body) else (lead_from_body(body, title) or meta)
        extra = dated_sentences(body, title, ref, skip=base) if ref else []
        extra = [s for s in extra if s[:60] not in base]
        return ' '.join([base] + extra).strip()
    except Exception:
        return _norm(meta)
