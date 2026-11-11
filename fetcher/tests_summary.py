"""Tests for fetcher/summary.py (summaries stored on platform news rows)."""
from datetime import date, datetime

from django.test import SimpleTestCase

from fetcher.summary import build_summary, fix_mojibake, lead_from_body, meta_is_weak

TITLE = 'FNB Botswana directors earned P6.7 million'
BODY = (
    "21 Oct 2026\n\n"
    "FNB Botswana directors earned P6.7 million\n\n"
    "By Staff Writer\n\n"
    "Board members at the AGM (1st from L) and guests.\n\n"
    "FNB Botswana paid P6.73 million to its independent non-executive directors in the year "
    "ended June 2026, up from P5.86 million. The total rose by about 14.7% year on year. "
    "Board fees and retainers were raised from January 2026.\n\n"
    "Balisi Bonyongo: P1,008,508\n\n"
    "Bonyongo joined the board in November 2021 and chairs the audit committee.\n\n"
    "The proposed 4.8% increase is scheduled for consideration at the annual general meeting "
    "on 18 November 2026 and is not yet approved.\n"
)


class SummaryTests(SimpleTestCase):
    def test_weak_meta_detection(self):
        self.assertTrue(meta_is_weak('', TITLE))
        self.assertTrue(meta_is_weak(TITLE, TITLE))
        self.assertTrue(meta_is_weak('The latest political news stories in Ghana published by the '
                                     'Daily Graphic newspaper group.', TITLE, BODY))
        self.assertTrue(meta_is_weak('FNB Botswana paid P6.73 million to its independent '
                                     'non-executive directors in the year ended', TITLE, BODY))
        self.assertFalse(meta_is_weak('FNB Botswana paid P6.73 million to its non-executive '
                                      'directors, up from P5.86 million a year earlier.', TITLE, BODY))

    def test_lead_skips_dateline_title_byline_and_caption(self):
        lead = lead_from_body(BODY, TITLE)
        self.assertTrue(lead.startswith('FNB Botswana paid P6.73 million'), lead)
        self.assertNotIn('Staff Writer', lead)
        self.assertNotIn('1st from L', lead)
        self.assertLessEqual(len(lead), 600)

    def test_summary_appends_upcoming_date_but_not_past_ones(self):
        s = build_summary(TITLE, TITLE, BODY, date(2026, 10, 30))
        self.assertIn('annual general meeting on 18 November 2026', s)
        self.assertNotIn('November 2021', s)
        # Same article read after the AGM: the date is no longer upcoming.
        self.assertNotIn('18 November', build_summary(TITLE, TITLE, BODY, date(2026, 12, 1)))

    def test_good_meta_is_kept(self):
        meta = 'FNB Botswana paid P6.73 million to its non-executive directors, up from P5.86 million.'
        s = build_summary(TITLE, meta, BODY, datetime(2026, 10, 30, 9, 0))
        self.assertTrue(s.startswith(meta))

    def test_no_body_falls_back_to_meta(self):
        self.assertEqual(build_summary(TITLE, 'Short', '', None), 'Short')

    def test_may_the_verb_is_not_a_date(self):
        body = ('The regulator said prices may 5 times rise if supply stays tight in the region '
                'over the coming months, according to officials.')
        self.assertEqual(build_summary('Fuel', '', body, date(2026, 4, 1)), body)

    def test_mojibake_is_repaired(self):
        self.assertEqual(fix_mojibake('Godongwanaâ\u0080\u0099s levy'), 'Godongwana’s levy')
        self.assertEqual(fix_mojibake('already fine’s'), 'already fine’s')
