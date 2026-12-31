"""Matches whose posting closed after its description was saved are dropped before the AI review."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
from test_scraper import LONG_JD, _RoutedResponse, _RoutedSession

from job_search_pipeline import open_check
from job_search_pipeline import pipeline as run_pipeline
from job_search_pipeline.core.descriptions import EXPIRED, OK
from job_search_pipeline.evaluate import evaluate_job_traced
from job_search_pipeline.open_check import drop_closed

NOW = datetime(2026, 12, 31, 20, tzinfo=UTC)
URL = "https://boards.greenhouse.io/acme/jobs/123"
BOARD = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
INDEED = "https://www.indeed.com/viewjob?jk=1"
OPEN = {f"{BOARD}/123": _RoutedResponse(payload={"content": LONG_JD})}
CLOSED = {BOARD: _RoutedResponse(payload={"jobs": [{"id": 7}]})}


def saved(url=URL, **extra):
    return {"url": url, "company": "Acme", "title": "Senior Frontend Engineer", "description_full": "x" * 300,
            "description_ai": "x" * 300, "jd_status": OK, **extra}


def match(url=URL, **extra):
    return {"url": url, "company": "Acme", "title": "Senior Frontend Engineer", "score": 80, "dup_keys": [], **extra}


class DropClosedTests(unittest.TestCase):
    def check(self, routes, matches=None, rows=None):
        """(URLs of the matches left, the saved rows by URL, the URLs requested) after a check."""
        self.results = {"top_matches": matches or [match()], "dropped_by_rule": []}
        session = _RoutedSession(routes)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "enriched.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(rows if rows is not None else [saved()], f)
            self.printed = io.StringIO()
            with contextlib.redirect_stdout(self.printed), contextlib.redirect_stderr(io.StringIO()):
                drop_closed(self.results, path, session=session, now=NOW)
            with open(path, encoding="utf-8") as f:
                after = {row["url"]: row for row in json.load(f)}
        return [j["url"] for j in self.results["top_matches"]], after, session.requested

    def test_a_closed_match_is_dropped_and_stage_3_drops_it_from_then_on(self):
        left, after, _ = self.check(CLOSED)
        self.assertEqual(left, [])
        self.assertEqual(evaluate_job_traced(after[URL])[1]["rejected_by"], "expired")
        [drop] = self.results["dropped_by_rule"]
        self.assertEqual((drop["rule"], drop["count"]), ("expired", 1))
        self.assertIn("Acme - Senior Frontend Engineer", self.printed.getvalue())

    def test_an_open_match_stays_and_is_not_asked_about_again_the_same_day(self):
        left, after, _ = self.check(OPEN)
        self.assertEqual((left, after[URL]["jd_status"], self.printed.getvalue()), ([URL], OK, ""))
        self.assertEqual(self.check(CLOSED, rows=[after[URL]])[2], [])

    def test_it_is_asked_about_again_the_next_day(self):
        for checked in ((NOW - timedelta(days=1)).isoformat(), "not a date", None):
            with self.subTest(checked=checked):
                self.assertEqual(self.check(CLOSED, rows=[saved(jd_checked=checked)])[0], [])

    def test_an_unclear_answer_never_drops_a_match(self):
        for reply in (_RoutedResponse(429), _RoutedResponse(500), _RoutedResponse(error=TimeoutError())):
            with self.subTest(reply=reply):
                left, after, _ = self.check({f"{BOARD}/123": reply, URL: reply})
                self.assertEqual((left, after[URL]["jd_status"]), ([URL], OK))
                self.assertNotIn("jd_checked", after[URL])  # so the next run asks again

    def test_a_bug_in_one_lookup_does_not_cost_the_match(self):
        with patch.object(open_check, "fetch_jd", side_effect=KeyError("x")), self.assertLogs(open_check.log):
            self.assertEqual(self.check({})[0], [URL])

    def test_a_job_board_link_is_not_asked_about(self):
        left, _, requested = self.check({}, [match(INDEED)], [saved(INDEED)])
        self.assertEqual((left, requested), ([INDEED], []))

    def test_the_job_boards_copy_of_a_closed_role_does_not_come_back_as_a_match(self):
        other = "https://www.indeed.com/viewjob?jk=2"
        reissued = "https://boards.greenhouse.io/acme/jobs/456"
        _, after, _ = self.check(CLOSED, rows=[saved(), saved(INDEED), saved(other, title="Data Engineer"), saved(reissued)])
        self.assertEqual({url for url, row in after.items() if row["jd_status"] == EXPIRED}, {URL, INDEED})

    def test_only_the_closed_ones_of_several_matches_go(self):
        second = "https://boards.greenhouse.io/acme/jobs/7"
        routes = {**CLOSED, f"{BOARD}/7": _RoutedResponse(payload={"content": LONG_JD})}
        left, _, _ = self.check(routes, [match(), match(second, title="UI Engineer")], [saved(), saved(second)])
        self.assertEqual(left, [second])

    def test_a_missing_file_of_saved_postings_does_not_stop_the_check(self):
        self.assertEqual(self.check(CLOSED, rows=[])[0], [])


class WiringTests(unittest.TestCase):
    def test_a_run_checks_before_the_review_and_a_rescore_does_not_use_the_network(self):
        for flags, checked in (([], True), (["--skip-scrape"], False)):
            with self.subTest(flags=flags), contextlib.redirect_stdout(io.StringIO()), \
                    patch.object(run_pipeline, "evaluate_jobs", return_value={"top_matches": [match()]}), \
                    patch.object(run_pipeline, "annotate_employer_locations", return_value=0), \
                    patch.object(run_pipeline, "ai_review") as review, \
                    patch.object(run_pipeline, "drop_closed", side_effect=lambda *a: review.assert_not_called()) as check:
                run_pipeline.evaluate_and_review(run_pipeline.parse_args(["--skip-fetch", *flags]))
                self.assertEqual(check.called, checked)
                review.assert_called_once()


if __name__ == "__main__":
    unittest.main()
