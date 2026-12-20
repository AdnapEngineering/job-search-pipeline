"""Canonical URLs: the same posting must normalize to one key across sources, runs and the blocklist."""
import contextlib
import io
import subprocess
import sys
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.core.env import ROOT_DIR
from job_search_pipeline.core.urls import (
    is_aggregator_url,
    normalize_url,
    normalize_url_list,
)


class NormalizeUrlTests(unittest.TestCase):
    def test_spellings_of_one_posting_share_a_key(self):
        key = "https://jobs.lever.co/acme/abc-123?a=1&b=2"
        for url in ("HTTPS://Jobs.Lever.co:443/acme/abc-123/?b=2&a=1",
                    "https://jobs.lever.co/acme/abc-123?a=1&b=2#apply",
                    "  https://jobs.lever.co/acme/abc-123/?utm_source=linkedin&a=1&b=2&gclid=xyz  "):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), key)

    def test_tracking_params_go_and_real_ones_stay(self):
        self.assertEqual(normalize_url("https://example.com/jobs/1?ref=hn&trk=abc&TrackingId=9&id=5"),
                         "https://example.com/jobs/1?id=5")

    def test_a_tracking_param_from_the_config_matches_in_any_case(self):
        code = ("from job_search_pipeline.core.config import CFG; "
                "CFG['url_normalization']['extra_tracking_params'] = ['utmCustom']; "
                "from job_search_pipeline.core.urls import normalize_url; "
                "print(normalize_url('https://example.com/jobs/1?utmCustom=x&id=5'))")
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT_DIR, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), "https://example.com/jobs/1?id=5")

    def test_gh_jid_is_dropped_only_when_the_path_already_names_the_job(self):
        self.assertEqual(normalize_url("https://boards.greenhouse.io/acme/jobs/4753567005?gh_jid=4753567005&gh_src=li"),
                         "https://boards.greenhouse.io/acme/jobs/4753567005")
        # On a company career site the gh_jid is the only thing that identifies the posting
        self.assertEqual(normalize_url("https://careers.acme.com/jobs?gh_jid=123"),
                         "https://careers.acme.com/jobs?gh_jid=123")
        self.assertNotEqual(normalize_url("https://careers.acme.com/jobs?gh_jid=123"),
                            normalize_url("https://careers.acme.com/jobs?gh_jid=456"))

    def test_default_ports_and_root_path(self):
        self.assertEqual(normalize_url("http://example.com:80"), "http://example.com/")
        self.assertEqual(normalize_url("https://example.com:8443/x/"), "https://example.com:8443/x")

    def test_empty_and_non_string_inputs(self):
        self.assertEqual(normalize_url(""), "")
        self.assertEqual(normalize_url(None), "")

    def test_list_is_canonical_sorted_and_deduplicated(self):
        self.assertEqual(normalize_url_list(["https://b.com/2", "https://a.com/1/", "https://a.com/1?utm_source=x", ""]),
                         ["https://a.com/1", "https://b.com/2"])


class AggregatorTests(unittest.TestCase):
    def test_aggregators_versus_company_ats(self):
        self.assertTrue(is_aggregator_url("https://www.linkedin.com/jobs/view/1"))
        self.assertTrue(is_aggregator_url("https://www.glassdoor.com/job-listing/j?jl=1010329103280"))
        self.assertFalse(is_aggregator_url("https://jobs.lever.co/acme/1"))
        self.assertFalse(is_aggregator_url(None))


class MalformedUrlTests(unittest.TestCase):
    def test_a_url_urlparse_refuses_is_empty_and_dropped_in_stage_1(self):
        from job_search_pipeline.core.urls import is_web_url, parse_url
        from job_search_pipeline.sources import filter as ff
        self.assertEqual(parse_url("https://[bad/x").netloc, "")
        self.assertEqual([is_web_url(u) for u in ("https://[bad/x", "", None, "https://a.test/1")],
                         [False, False, False, True])
        for url in ("javascript://a.test/%0aalert(1)", "file://host/etc/passwd", "ftp://a.test/1", "//a.test/1"):
            with self.subTest(url=url):
                self.assertFalse(is_web_url(url))
        self.assertTrue(is_web_url("HTTP://a.test/1"))
        now = datetime.now(UTC).isoformat()
        rows = [{"url": u, "company": "Acme", "title": f"Engineer {n}", "first_seen": now}
                for n, u in enumerate(("https://[bad/x", "javascript://a.test/%0aalert(1)", "https://a.test/1"))]
        with patch.object(ff, "load_json", return_value=[]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual([j["url"] for j in ff.merge_with_existing(rows, {}, set())], ["https://a.test/1"])


class MergeTests(unittest.TestCase):
    def merge(self, saved, index=None):
        from job_search_pipeline.sources import filter as ff
        now = datetime.now(UTC).isoformat()
        saved = [{"company": "Acme", "title": "Frontend Engineer", "first_seen": now, **j} for j in saved]
        with patch.object(ff, "load_json", return_value=saved), patch.object(ff, "MIN_SALARY", 100000.0), \
                contextlib.redirect_stdout(io.StringIO()):
            return [j["url"] for j in ff.merge_with_existing([], index or {}, set())]

    def test_a_saved_row_repointed_at_another_saved_posting_is_merged_with_it(self):
        from job_search_pipeline.core.blocklist import role_key
        ats = "https://jobs.lever.co/acme/1"
        index = {role_key("Acme", "Frontend Engineer"): {"url": ats, "posted": "2026-01-01"}}
        self.assertEqual(self.merge([{"url": ats}, {"url": "https://www.indeed.com/viewjob?jk=1"}], index), [ats])

    def test_a_raised_pay_floor_applies_to_saved_rows_too(self):
        rows = [{"url": "https://a.test/low", "salary": {"min": 70000, "max": 90000}},
                {"url": "https://a.test/ok", "salary": {"min": 90000, "max": 120000}}, {"url": "https://a.test/none"}]
        self.assertEqual(self.merge(rows), ["https://a.test/ok", "https://a.test/none"])


if __name__ == "__main__":
    unittest.main()
