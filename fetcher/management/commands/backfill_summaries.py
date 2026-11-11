"""
Rebuild weak summaries on existing platform OnlineArticle / CompetitorArticle
rows from the crawler's stored article body (see fetcher/summary.py).

A row is rebuilt when its summary is weak (empty, the headline, a site-wide
blurb) or is still exactly the crawler's original meta description (so no one
has edited it on the platform); edited summaries are never touched. Placeholder
headlines ("DailyNews") are replaced by the parsed title.

Every changed value is written to a JSON backup first.

    python manage.py backfill_summaries --dry-run
    python manage.py backfill_summaries --backup /app/summary_backup.json
"""
import json
from collections import Counter

from django.core.management.base import BaseCommand
from django.db.models import Q

from fetcher.models import ParsedArticle
from fetcher.summary import build_summary, fix_mojibake, meta_is_weak
from platform_sync.models import CompetitorArticle, OnlineArticle

PLACEHOLDER_HEADLINES = {'dailynews'}
CHUNK = 400


class Command(BaseCommand):
    help = "Rebuild weak summaries on platform news rows from crawler article bodies."

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--backup', default='summary_backup.json')
        parser.add_argument('--org', help='Organisation name (default: all organisations)')
        parser.add_argument('--show', type=int, default=0, help='Print N sample changes')

    def handle(self, *args, **opts):
        stats, backup, samples = Counter(), [], []
        for model in (OnlineArticle, CompetitorArticle):
            qs = model.objects.only('id', 'url', 'headline', 'summary', 'date_published')
            if opts['org']:
                qs = qs.filter(organization__name=opts['org'])
            rows = list(qs)
            stats[f'{model.__name__} rows'] = len(rows)
            for i in range(0, len(rows), CHUNK):
                self._chunk(model, rows[i:i + CHUNK], opts, stats, backup, samples)

        for k, v in sorted(stats.items()):
            self.stdout.write(f'{k}: {v}')
        for s in samples[:opts['show']]:
            self.stdout.write(f"\n## {s['headline'][:90]}\n  OLD: {s['old'][:160]!r}\n  NEW: {s['new']}")

    def _chunk(self, model, rows, opts, stats, backup, samples):
        urls = {r.url for r in rows if r.url}
        bodies = {}
        for pa in (ParsedArticle.objects
                   .filter(Q(fetched_page__discovered_url__url__in=urls) | Q(canonical_url__in=urls))
                   .select_related('fetched_page__discovered_url')
                   .only('title', 'summary', 'body_text', 'canonical_url',
                         'fetched_page__discovered_url__url')):
            if len(pa.body_text or '') < 200:
                continue
            for u in (pa.fetched_page.discovered_url.url, pa.canonical_url):
                if u in urls and (u not in bodies or len(pa.body_text) > len(bodies[u].body_text)):
                    bodies[u] = pa

        changed = []
        for row in rows:
            pa = bodies.get(row.url)
            if not pa:
                if meta_is_weak(row.summary, row.headline):
                    stats[f'{model.__name__} weak, no crawler body'] += 1
                continue
            fields = {}
            headline = row.headline
            title = (pa.title or '').strip()
            if headline.strip().lower() in PLACEHOLDER_HEADLINES and title \
                    and title.lower() not in PLACEHOLDER_HEADLINES:
                fields['headline'] = headline = title[:500]
            if fix_mojibake(headline) != headline:
                fields['headline'] = headline = fix_mojibake(headline)

            old = row.summary or ''
            untouched = old.strip() == (pa.summary or '').strip()
            if meta_is_weak(old, headline) or untouched:
                new = build_summary(headline, pa.summary, pa.body_text, row.date_published)
                if new and new != old and (not meta_is_weak(new, headline) or not old.strip()):
                    fields['summary'] = new

            if not fields:
                continue
            stats[f"{model.__name__} {'+'.join(sorted(fields))} rebuilt"] += 1
            backup.append({'model': model.__name__, 'id': str(row.id),
                           'headline': row.headline, 'summary': old})
            samples.append({'headline': headline, 'old': old, 'new': fields.get('summary', old)})
            for k, v in fields.items():
                setattr(row, k, v)
            changed.append((row, list(fields)))

        if opts['dry_run'] or not changed:
            return
        with open(opts['backup'], 'w') as fh:
            json.dump(backup, fh, ensure_ascii=False)
        for row, fields in changed:
            row.save(update_fields=fields)
