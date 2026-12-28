"""Stage 1: LinkedIn/Indeed remote evidence and stack detection, and surviving a feed outage."""
import asyncio
import contextlib
import gzip
import importlib
import io
import json
import logging
import os
import re
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import aiohttp
import pandas as pd
from jobspy.linkedin import LinkedIn


def jobspy_log(site):
    """The logger the installed jobspy really writes a site's errors to (its scraper module's `log`)."""
    return importlib.import_module(f"jobspy.{site.replace('_', '')}").log.name

import job_search_pipeline.pipeline as run_pipeline
import job_search_pipeline.sources.filter as ff
import job_search_pipeline.sources.linkedin_indeed as fi
from job_search_pipeline.core.config import ROOT_DIR

# jobspy's loggers also print to the real stderr, so a blocked site in a test would look like an error in this run
for _site in fi.JOBSPY_SITES:
    logging.getLogger(jobspy_log(_site)).handlers.clear()


class FetchOutputTests(unittest.TestCase):
    """What Stage 1 prints about its sources."""

    def test_jobspy_summary_counts_unique_urls_across_sites(self):
        def scrape(site, *args):
            jobs = [{"url": "https://example.com/shared"}, {"url": f"https://example.com/{site}"}]
            return jobs, {"raw": 2, "kept": 2, "onsite_dropped": 0, "cached_details": 0,
                          "rate_limited": 0, "failed_queries": 0}

        output = io.StringIO()
        with patch.object(fi, "searched_sites", return_value=["indeed", "glassdoor"]), \
                patch.object(fi, "load_json", return_value={}), patch.object(fi, "_scrape_site", side_effect=scrape), \
                contextlib.redirect_stdout(output):
            jobs = fi.fetch_indeed_jobs(terms=["Engineer"])
        self.assertEqual(len(jobs), 3)
        self.assertIn("JobSpy: 3 unique postings after URL deduplication.", output.getvalue())

    def test_board_header_names_only_the_enabled_boards(self):
        import job_search_pipeline.sources.job_boards as jb
        boards = [("jobicy", "Jobicy", list), ("hn", "HN Who's Hiring", list)]
        output = io.StringIO()
        with patch.object(jb, "enabled_boards", return_value=boards), contextlib.redirect_stdout(output):
            ff.fetch_boards({})
        self.assertIn("Fetching public job boards (Jobicy, HN Who's Hiring)...", output.getvalue())
        self.assertNotIn("Remote OK", output.getvalue())

    def test_empty_hn_says_why(self):
        import job_search_pipeline.sources.job_boards as jb
        old = (datetime.now(UTC) - timedelta(days=20)).isoformat()
        thread = {"title": "Ask HN: Who is hiring? (November 2026)", "objectID": "9",
                  "created_at": (datetime.now(UTC) - timedelta(days=20)).isoformat()}

        def fake_get_json(url, timeout=30):
            if url == jb.HN_SEARCH_URL:
                return {"hits": [thread]}
            return {"children": [{"id": 1, "created_at": old, "text": "Acme | Engineer | Remote<p>React"}]}

        output = io.StringIO()
        with patch.object(jb, "get_json", fake_get_json), patch.object(jb, "HN_THREAD_MAX_AGE_DAYS", 40), \
                patch.object(jb, "enabled_boards", return_value=[("hn", "HN Who's Hiring", jb.fetch_hn_whos_hiring)]), \
                contextlib.redirect_stdout(output):
            jb.fetch_board_jobs()
        self.assertIn(f"HN Who's Hiring: 0 postings passed filters (no comments in this month's thread from the "
                      f"last {jb.LOOKBACK_DAYS} days)", output.getvalue())

    def test_cooldown_prints_local_time_and_a_relative_path(self):
        until = datetime(2026, 12, 1, 6, 48, tzinfo=UTC)
        err = io.StringIO()
        with patch.object(fi, "THROTTLE_STATE_PATH", f"{ROOT_DIR}/data/throttle_state.json"), \
                contextlib.redirect_stderr(err):
            fi._cooling_stats("linkedin", until, ["Engineer"])
        self.assertIn(f"until {until.astimezone():%b %d %H:%M} (delete data/throttle_state.json", err.getvalue())
        self.assertNotIn("UTC", err.getvalue())


class RemoteEvidenceTests(unittest.TestCase):
    def test_negated_or_conditional_office_wording_no_longer_drops_a_remote_job(self):
        cases = [
            "This is a fully remote role. We do not offer visa sponsorship or relocation assistance at this time.",
            "Remote - US. Employees located near an office are expected to work from that office three days per week.",
            "Candidates in Chicago will work hybrid 2 days per week. Candidates elsewhere in the U.S. will work remotely.",
            "100% remote. In-office perks are available if you visit our hub.",
        ]
        for desc in cases:
            with self.subTest(desc=desc[:50]):
                self.assertEqual(fi.remote_evidence("Austin, TX", desc), "unverified")
                self.assertTrue(fi.is_valid_jobspy_location("Austin, TX", desc))

    def test_flat_onsite_requirement_still_drops(self):
        cases = [
            "This role is 100% onsite in Hawthorne, CA. Remote work is common elsewhere in the company.",
            "This role requires you to be onsite. Remote and/or hybrid work will not be considered.",
            "Candidates must relocate to Austin. We are remote-friendly on Fridays.",
        ]
        for desc in cases:
            with self.subTest(desc=desc[:50]):
                self.assertEqual(fi.remote_evidence("Austin, TX", desc), "onsite")
                self.assertFalse(fi.is_valid_jobspy_location("Austin, TX", desc))

    def test_clean_remote_unverified_and_no_evidence(self):
        self.assertEqual(fi.remote_evidence("Austin, TX", "This is a fully remote position."), "remote")
        self.assertEqual(fi.remote_evidence("Austin, TX", "Some remote collaboration with other teams."), "unverified")
        self.assertEqual(fi.remote_evidence("Austin, TX", "Join our Austin team."), "none")
        # An office hint with no remote wording at all is still not kept
        self.assertFalse(fi.is_valid_jobspy_location("Austin, TX", "Hybrid work schedule in our Austin office."))

    def test_local_metro_is_kept_whatever_the_jd_says(self):
        self.assertTrue(fi.is_valid_jobspy_location("Denver, CO", "This role is 100% onsite."))

    def test_onsite_drops_are_counted(self):
        counts = {}
        row = {"job_url": "https://www.linkedin.com/jobs/view/1", "title": "Frontend Engineer", "company": "Acme",
               "location": "Austin, TX", "is_remote": True, "site": "linkedin",
               "description": "React and TypeScript. This role is 100% onsite in Austin."}
        self.assertIsNone(fi._row_to_job(row, counts))
        self.assertEqual(counts, {"onsite_dropped": 1, "dropped": {"location": 1}})


class StackDetectionTests(unittest.TestCase):
    def test_stack_holds_whole_terms_only(self):
        desc = ("Build UIs in JavaScript and ReactJS on PostgreSQL, respecting privacy laws. "
                "We ship a SaaS product with a design system.")
        score, matched = fi.score_job("Frontend Engineer", desc)
        self.assertGreater(score, 0)  # substrings still count toward the loose keep/drop gate
        self.assertIn("Javascript", matched)
        self.assertIn("Design system", matched)
        for inflated in ("Java", "Sql", "Aws", "React"):
            self.assertNotIn(inflated, matched)

    def test_a_skill_counts_however_the_posting_joins_its_words(self):
        with patch.object(fi, "_CORE_STRENGTHS", ["root cause analysis"]), patch.object(fi, "_FOCUS_AREAS", []), \
                patch.object(fi, "_CORE_STRENGTH_RES", {"root cause analysis": fi.term_regex("root cause analysis")}):
            score, matched = fi.score_job("Engineer", "Lead root-cause analysis of field failures.")
        self.assertGreater(score, 0)
        self.assertEqual(matched, ["Root cause analysis"])

    def test_real_mentions_are_detected(self):
        _, matched = fi.score_job("Engineer", "Java, SQL and AWS, plus React.js and Node.")
        self.assertLessEqual({"Java", "Sql", "Aws", "React", "Node"}, set(matched))


class ExclusionGateTests(unittest.TestCase):
    def test_aliases_and_optional_mentions_do_not_drop_a_posting(self):
        desc = "We build with React and TypeScript. Ruby on Rails or similar (Express) is a plus." * 3
        self.assertGreater(fi.score_job("Frontend Engineer", desc)[0], 0)

    def test_two_required_excluded_skills_still_drop_it(self):
        desc = "Requirements: production experience with Rust and with Golang services. React."
        self.assertEqual(fi.score_job("Frontend Engineer", desc), (0, []))


class LinkedInRateLimitTests(unittest.TestCase):
    def test_a_429_stops_the_remaining_linkedin_queries(self):
        calls = []

        def fake_scrape(**kwargs):
            calls.append(kwargs["search_term"])
            if len(calls) == 2:
                logging.getLogger(jobspy_log("linkedin")).error("response status code 429 (blocked: use a proxy)")
            return pd.DataFrame()

        terms = ["A", "B", "C", "D"]
        searches = [("linkedin", "United States", " remote", 10), ("linkedin", "Portland, OR", "", 10)]
        with patch.object(fi, "scrape_jobs", fake_scrape), patch.object(fi, "SEARCHES", searches), \
                patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), \
                patch.object(fi, "_install_linkedin_details_cache", lambda *a, **k: (lambda: 0)), \
                contextlib.redirect_stderr(io.StringIO()):
            _, stats = fi._scrape_site("linkedin", 72, terms)
        self.assertEqual(calls, ["A remote", "B remote"])
        self.assertEqual((stats["rate_limited"], stats["skipped_queries"]), (1, 6))

    def test_a_glassdoor_block_stops_its_remaining_queries(self):
        calls = []

        def fake_scrape(**kwargs):
            calls.append(kwargs["search_term"])
            logging.getLogger(jobspy_log("glassdoor")).error("response status code 403 (blocked: use a proxy)")
            return pd.DataFrame()

        with patch.object(fi, "scrape_jobs", fake_scrape), \
                patch.object(fi, "SEARCHES", [("glassdoor", "United States", " remote", 10)]), \
                patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), contextlib.redirect_stderr(io.StringIO()):
            _, stats = fi._scrape_site("glassdoor", 72, ["A", "B", "C"])
        self.assertEqual(calls, ["A remote"])
        self.assertEqual((stats["rate_limited"], stats["skipped_queries"]), (1, 2))


    def test_the_job_page_cap_leaves_the_remaining_queries_without_a_block(self):
        calls = []

        def install(counter=None, budget=None):
            budget.used = budget.limit  # the first query spends the whole cap
            return lambda: 0

        def fake_scrape(**kwargs):
            calls.append(kwargs["search_term"])
            return pd.DataFrame()

        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/throttle.json"
            stats = {}
            with patch.object(fi, "scrape_jobs", fake_scrape), \
                    patch.object(fi, "SEARCHES", [("linkedin", "United States", " remote", 10)]), \
                    patch.object(fi, "THROTTLE_STATE_PATH", path), patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), \
                    patch.object(fi, "LI_MAX_DETAIL_FETCHES", 15), \
                    patch.object(fi, "_install_linkedin_details_cache", install), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                fi.fetch_indeed_jobs(stats=stats, terms=["A", "B", "C"])
            saved = fi.load_json(path, default=None)
        self.assertEqual(calls, ["A remote"])
        li = stats["linkedin"]
        self.assertEqual((li["rate_limited"], li["skipped_queries"], li["detail_cap_reached"]), (0, 2, True))
        self.assertNotIn("cooldown_until", li)
        self.assertIsNone(saved, "reaching the cap must not start a cooldown")
        with patch.object(run_pipeline, "load_json", lambda path: stats):
            health = run_pipeline.source_health()
        self.assertIn("LinkedIn 0 (job-page cap reached, 2 queries left for the next run)", health["line"])
        self.assertFalse(any("rate-limited" in w for w in health["warnings"]), health["warnings"])


class BlockCooldownTests(unittest.TestCase):
    NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)

    def test_each_block_in_a_row_doubles_the_wait_up_to_the_cap(self):
        state, hours = {}, []
        for _ in range(4):
            until = fi.record_block_outcome("linkedin", True, state, now=self.NOW)
            hours.append((until - self.NOW).total_seconds() / 3600)
        base = fi.BLOCK_COOLDOWN_HOURS
        self.assertEqual(hours, [base, base * 2, base * 4, base * 4])
        self.assertEqual(fi.cooldown_until("linkedin", state, now=self.NOW), until)
        self.assertIsNone(fi.cooldown_until("linkedin", state, now=until + timedelta(seconds=1)))

    def test_a_clean_run_clears_the_strikes(self):
        state = {}
        fi.record_block_outcome("linkedin", True, state, now=self.NOW)
        self.assertIsNone(fi.record_block_outcome("linkedin", False, state, now=self.NOW))
        self.assertEqual(state, {})
        self.assertIsNone(fi.cooldown_until("linkedin", {"linkedin": {"until": "garbage"}}, now=self.NOW))

    def run_fetch(self, state, blocked_sites=()):
        calls = []

        def fake_scrape(**kwargs):
            site = kwargs["site_name"][0]
            calls.append(site)
            if site in blocked_sites:
                logging.getLogger(jobspy_log(site)).error("response status code 429 (blocked: use a proxy)")
            return pd.DataFrame()

        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/throttle.json"
            if state is not None:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(state, f)
            stats = {}
            searches = [("linkedin", "United States", " remote", 10), ("indeed", "Remote", "", 10)]
            with patch.object(fi, "scrape_jobs", fake_scrape), patch.object(fi, "SEARCHES", searches), \
                    patch.object(fi, "THROTTLE_STATE_PATH", path), patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), \
                    patch.object(fi, "_install_linkedin_details_cache", lambda *a, **k: (lambda: 0)), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                fi.fetch_indeed_jobs(stats=stats, terms=["A", "B"])
            saved = fi.load_json(path, default=None)
        return calls, stats, saved

    def test_a_block_starts_a_cooldown_that_is_saved_and_reported(self):
        calls, stats, saved = self.run_fetch(None, blocked_sites=("linkedin",))
        self.assertEqual(calls.count("linkedin"), 1)
        self.assertEqual(saved["linkedin"]["strikes"], 1)
        self.assertEqual(stats["linkedin"]["cooldown_until"], saved["linkedin"]["until"])
        with patch.object(run_pipeline, "load_json", lambda path: stats):
            warnings = run_pipeline.source_health()["warnings"]
        self.assertTrue(any(w.startswith("LinkedIn rate-limited: skipped 1 remaining queries; paused until")
                            for w in warnings), warnings)

    def test_a_cooling_site_is_not_queried_and_the_others_still_are(self):
        until = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
        state = {"linkedin": {"strikes": 1, "until": until}}
        calls, stats, saved = self.run_fetch(state)
        self.assertEqual(calls, ["indeed", "indeed"])
        self.assertEqual(stats["linkedin"], {"raw": 0, "kept": 0, "cooldown_until": until, "cooldown_queries": 2})
        self.assertEqual(saved, state)
        with patch.object(run_pipeline, "load_json", lambda path: stats):
            health = run_pipeline.source_health()
        self.assertIn("LinkedIn 0 (cooling down)", health["line"])
        self.assertTrue(any(w.startswith("LinkedIn cooling down after a block: skipped all 2 queries, next try after")
                            for w in health["warnings"]), health["warnings"])
        self.assertFalse(any(w.startswith("LinkedIn returned no rows") for w in health["warnings"]))

    def test_an_expired_cooldown_is_retried_and_cleared_when_clean(self):
        state = {"linkedin": {"strikes": 2, "until": "2026-01-01T00:00:00+00:00"}}
        calls, _, saved = self.run_fetch(state)
        self.assertEqual(calls.count("linkedin"), 2)
        self.assertEqual(saved, {})

    def test_a_proxied_run_ignores_the_direct_cooldown_and_keeps_its_own(self):
        direct = {"linkedin": {"strikes": 2, "until": (datetime.now(UTC) + timedelta(hours=5)).isoformat()}}
        with patch.object(fi, "PROXY", "http://127.0.0.1:8888"):
            calls, stats, saved = self.run_fetch(direct, blocked_sites=("linkedin",))
        self.assertEqual(calls.count("linkedin"), 1)
        self.assertEqual(saved["linkedin"], direct["linkedin"])
        self.assertEqual(saved["linkedin via proxy"]["strikes"], 1)
        self.assertEqual(stats["linkedin"]["cooldown_until"], saved["linkedin via proxy"]["until"])

    def test_the_proxy_goes_to_throttled_sites_only(self):
        seen = {}

        def fake_scrape(**kwargs):
            seen[kwargs["site_name"][0]] = kwargs.get("proxies")
            return pd.DataFrame()

        searches = [("linkedin", "United States", " remote", 10), ("indeed", "Remote", "", 10)]
        with patch.object(fi, "PROXY", "http://127.0.0.1:8888"), patch.object(fi, "scrape_jobs", fake_scrape), \
                patch.object(fi, "SEARCHES", searches), patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), \
                patch.object(fi, "_install_linkedin_details_cache", lambda *a, **k: (lambda: 0)):
            fi._scrape_site("linkedin", 72, ["A"])
            fi._scrape_site("indeed", 72, ["A"])
        self.assertEqual(seen, {"linkedin": ["http://127.0.0.1:8888"], "indeed": None})


class JobspySiteTests(unittest.TestCase):
    def test_sites_come_from_searches_and_unknown_ones_are_skipped(self):
        searches = [("indeed", "Remote", "", 10), ("glassdoor", "United States", " remote", 10),
                    ("zip_recruiter", "United States", "", 10), ("monster", "United States", "", 10),
                    ("indeed", "Portland, OR", "", 10)]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(fi.searched_sites(searches), ["indeed", "glassdoor", "zip_recruiter"])
        self.assertIn("monster", err.getvalue())
        self.assertNotIn("'zip_recruiter'", err.getvalue())

    def test_listed_sites_are_jobspy_boards_without_the_regional_ones(self):
        from jobspy.model import Site
        self.assertLessEqual(set(fi.JOBSPY_SITES), {site.value for site in Site})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(fi.searched_sites([(s, "Paris", "", 10) for s in ("bayt", "naukri", "bdjobs", "hellowork")]), [])
        self.assertIn("'hellowork'", err.getvalue())

    def test_loggers_include_the_one_jobspy_writes_to(self):
        for site in fi.JOBSPY_SITES:
            self.assertIn(jobspy_log(site), fi.jobspy_logger_names(site))

    def test_new_board_rows_get_a_readable_source_label(self):
        for site, label in (("zip_recruiter", "ZipRecruiter"), ("glassdoor", "Glassdoor"), ("google", "Google Jobs")):
            with self.subTest(site=site):
                row = {"site": site, "job_url": "https://example.com/job/1", "title": "Frontend Engineer",
                       "company": "Acme", "location": "Remote", "is_remote": True,
                       "description": "Fully remote in the US. Build React and TypeScript apps. " * 5}
                self.assertEqual(fi._row_to_job(pd.Series(row))["ats"], label)

    def test_a_posting_with_only_a_minimum_keeps_no_made_up_top(self):
        # "From $120,000" was saved as a 120-120k band, which the merge then dropped under a 150k floor
        row = {"site": "indeed", "job_url": "https://www.indeed.com/viewjob?jk=3", "title": "Frontend Engineer",
               "company": "Acme", "location": "Remote", "is_remote": True, "min_amount": 120000.0,
               "max_amount": float("nan"), "description": "Fully remote in the US. Build React and TypeScript apps."}
        with patch.object(ff, "MIN_SALARY", 150000.0), \
                patch.object(ff, "load_json", return_value=[]), contextlib.redirect_stdout(io.StringIO()):
            job = fi._row_to_job(pd.Series(row))
            self.assertEqual(job["salary"], {"min": 120000})
            self.assertEqual(ff.merge_with_existing([job], {}, set()), [job])

    def test_a_band_the_pay_taper_covers_is_kept(self):
        row = {"site": "indeed", "job_url": "https://www.indeed.com/viewjob?jk=4", "title": "Frontend Engineer",
               "company": "Acme", "location": "Remote", "is_remote": True, "min_amount": 100000.0, "max_amount": 118000.0,
               "description": "Fully remote in the US. Build React and TypeScript apps."}
        for taper_from, kept in ((0.0, False), (80000.0, True), (119000.0, False)):
            counts = {}
            with self.subTest(taper_from=taper_from), patch.object(ff, "MIN_SALARY", 120000.0), \
                    patch.object(ff, "PAY_FLOOR_TAPER_FROM", taper_from):
                self.assertEqual(bool(fi._row_to_job(pd.Series(row), counts)), kept)
                self.assertEqual(counts.get("dropped", {}), {} if kept else {"salary": 1})

    def test_a_missing_location_is_not_shown_as_nan(self):
        row = {"site": "glassdoor", "job_url": "https://www.glassdoor.com/job-listing/j?jl=2", "title": "Frontend Engineer",
               "company": "Acme", "location": float("nan"), "is_remote": True,
               "description": "Fully remote in the US. Build React and TypeScript apps. " * 5}
        self.assertNotIn("nan", fi._row_to_job(pd.Series(row))["location"])


class FeedOutageTests(unittest.TestCase):
    def run_main(self, feed_error):
        linkedin_job = {"title": "Frontend Engineer", "company": "Acme", "location": "Remote", "remote": True,
                        "url": "https://www.linkedin.com/jobs/view/42", "description_ai": "x",
                        "first_seen": "2999-01-01T00:00:00+00:00"}

        async def broken_feed(stats):
            raise feed_error

        def fake_jobspy(stats):
            stats["linkedin"] = {"raw": 1, "kept": 1}
            return [dict(linkedin_job)]

        with patch.object(ff, "fetch_github_feed", broken_feed), patch.object(ff, "fetch_jobspy", fake_jobspy), \
                patch.object(ff, "fetch_boards", lambda stats: []), \
                patch.object(ff, "is_recent", lambda first_seen, days=None: True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            asyncio.run(ff.main())
        with open(ff.FILTERED_JOBS_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        with open(ff.SOURCE_STATS_PATH, encoding="utf-8") as f:
            stats = json.load(f)
        return saved, stats, err.getvalue()

    def test_manifest_failure_keeps_the_other_sources(self):
        for error in (json.JSONDecodeError("Expecting value", "", 0), aiohttp.ClientError("503"),
                      TimeoutError(), AttributeError("'list' object has no attribute 'get'")):
            with self.subTest(error=type(error).__name__):
                saved, stats, err = self.run_main(error)
                self.assertEqual([j["url"] for j in saved], ["https://www.linkedin.com/jobs/view/42"])
                self.assertIn(type(error).__name__, stats["github_feed"]["error"])
                self.assertIn("GitHub feed fetch failed", err)
                health = run_pipeline.source_health(ff.SOURCE_STATS_PATH)
                self.assertTrue(any("GitHub feed fetch failed" in w for w in health["warnings"]))

    def test_jobspy_crash_is_recorded_for_every_searched_site(self):
        searches = [["linkedin", "United States", " remote", 10], ["glassdoor", "Remote", "", 10]]
        stats = {}
        with patch.dict(ff._SOURCES_CFG, {"searches": searches}), \
                patch("job_search_pipeline.sources.linkedin_indeed.fetch_indeed_jobs", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ff.fetch_jobspy(stats), [])
        self.assertEqual(sorted(stats), ["glassdoor", "linkedin"])
        self.assertEqual(stats["glassdoor"]["error"], "boom")

    def test_a_jobspy_crash_is_recorded_under_the_name_the_reports_use(self):
        stats = {}
        with patch.dict(ff._SOURCES_CFG, {"searches": [["ZipRecruiter", "Remote", "", 10], ["Google", "Remote", "", 10]]}), \
                patch("job_search_pipeline.sources.linkedin_indeed.fetch_indeed_jobs", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            ff.fetch_jobspy(stats)
        self.assertEqual(sorted(stats), ["google", "zip_recruiter"])


class OddDataTests(unittest.TestCase):
    """One row, site or download that fails costs only itself, while a source that changed format is still reported."""
    ROW = {"title": "Frontend Engineer", "company": "Acme", "location": "Remote, US", "url": "https://jobs.lever.co/acme/1",
           "first_seen": "2999-01-01T00:00:00+00:00"}

    def chunk(self, *rows):
        return ff._filter_chunk(gzip.compress(json.dumps(rows).encode()))

    def test_an_unreadable_feed_row_is_counted_and_skipped(self):
        for odd in (None, {**self.ROW, "company": 5}):
            with self.subTest(odd=odd):
                fetched, kept, index_rows, dropped, *_ = self.chunk(self.ROW, odd, self.ROW)
                self.assertEqual((fetched, len(kept), dropped["malformed"]), (3, 2, 1))
                self.assertEqual(len(index_rows), 2)
        self.assertIn("malformed", ff.PREFILTER_RULES)  # so the summary can name it

    def test_a_chunk_of_mostly_unreadable_rows_fails(self):
        with self.assertRaisesRegex(ValueError, "2 of 3 rows"):
            self.chunk(self.ROW, "a", "b")

    def test_a_chunk_is_asked_for_again_after_a_timeout(self):
        body = gzip.compress(json.dumps([self.ROW]).encode())

        def fetch(*replies):
            replies = list(replies)

            class Reply:
                async def __aenter__(self):
                    if isinstance(reply := replies.pop(0), Exception):
                        raise reply
                    return SimpleNamespace(raise_for_status=lambda: None, read=lambda: asyncio.sleep(0, reply))

                async def __aexit__(self, *exc):
                    return False

            async def run():
                return await ff.fetch_chunk(SimpleNamespace(get=lambda url, timeout: Reply()), asyncio.Semaphore(1), "u")
            return asyncio.run(run())
        self.assertEqual(fetch(TimeoutError(), body)[0], 1)
        with self.assertLogs(ff.log, "WARNING"):
            self.assertIsNone(fetch(TimeoutError(), aiohttp.ClientError("503"), body))

    def jobspy(self, site_rows):
        """fetch_indeed_jobs over {site: rows, or the error its search dies with}."""
        def scrape(site, *args):
            if isinstance(rows := site_rows[site], Exception):
                raise rows
            with patch.object(fi, "scrape_jobs", return_value=pd.DataFrame(rows)):
                return real(site, *args)
        real, stats = fi._scrape_site, {}
        with patch.object(fi, "SEARCHES", [(site, "Remote", "", 5) for site in site_rows]), \
                patch.object(fi, "_scrape_site", scrape), patch.object(fi, "THROTTLED_SITES", ("glassdoor",)), \
                patch.object(fi, "LINKEDIN_PAUSE_SECONDS", 0), patch.object(fi, "load_json", return_value={}), \
                patch.object(fi, "atomic_write_json") as save, contextlib.redirect_stdout(io.StringIO()), \
                self.assertLogs(fi.log, "WARNING") as logged:
            jobs = fi.fetch_indeed_jobs(stats=stats, terms=["Engineer"])
        return jobs, stats, logged.output, save

    def test_one_crashed_site_keeps_the_other_sites_rows(self):
        row = {"site": "indeed", "job_url": "https://www.indeed.com/viewjob?jk=1", "title": "Frontend Engineer",
               "company": "Acme", "location": "Remote", "is_remote": True, "description": "Fully remote React role."}
        jobs, stats, _, save = self.jobspy({"indeed": [row], "glassdoor": RuntimeError("bad cache")})
        self.assertEqual([j["company"] for j in jobs], ["Acme"])
        self.assertEqual((stats["glassdoor"]["kept"], stats["indeed"]["kept"]), (0, 1))
        self.assertIn("bad cache", stats["glassdoor"]["error"])
        save.assert_not_called()  # a crash says nothing about a block, so the cooldown state stays as it was

    def test_one_odd_row_keeps_the_sites_others(self):
        good = {"site": "indeed", "job_url": "https://www.indeed.com/viewjob?jk=1", "title": "Frontend Engineer",
                "company": "Acme", "location": "Remote", "is_remote": True, "description": "Fully remote React role."}
        rows = [{**good, "job_url": f"https://www.indeed.com/viewjob?jk={n}"} for n in range(3)]
        real = fi._row_to_job

        def fail_on(*bad):
            def convert(row, counts=None):
                if row["job_url"][-1] in bad:
                    raise TypeError("odd row")
                return real(row, counts)
            return patch.object(fi, "_row_to_job", convert)
        with fail_on("1"):
            jobs, stats, logged, _ = self.jobspy({"indeed": rows})
        self.assertEqual((len(jobs), stats["indeed"]["dropped"]), (2, {"malformed": 1}))
        self.assertIn("skipped 1 of 3 rows", logged[0])
        self.assertNotIn("error", stats["indeed"])
        with fail_on("1", "2"):
            _, stats, _, _ = self.jobspy({"indeed": rows})
        self.assertEqual(stats["indeed"]["error"], "2 of 3 rows could not be read")


class EveryLocationTests(unittest.TestCase):
    """The feed gives only a role's first place, so an Ashby role dropped on it is judged again on all of them."""
    OFFICE, ABROAD, TWICE = "11111111-aaaa", "22222222-bbbb", "33333333-cccc"

    def row(self, role_id, location="San Francisco", slug="hooli", **kw):
        return {"title": "Frontend Engineer", "company": slug, "location": location,
                "url": f"https://jobs.ashbyhq.com/{slug}/{role_id}", "first_seen": "2999-01-01T00:00:00+00:00", **kw}

    def chunk(self, *rows):
        return ff._filter_chunk(gzip.compress(json.dumps(rows).encode()))

    def recover(self, rows, boards, remote=False):
        """(recovered rows, boards read); a board is {role id: location}, or the error reading it raises."""
        read = []

        def board_jobs(ats, slug):
            read.append((ats, slug))
            if isinstance(board := boards[slug], Exception):
                raise board
            return [{"id": i, "location": loc, "remote": remote} for i, loc in board.items()]
        with patch("job_search_pipeline.sources.watchlist.board_jobs", board_jobs):
            return ff.recover_by_location(rows), read

    def test_a_chunk_sets_aside_only_ashby_rows_that_fail_on_location_alone(self):
        office = self.row(self.OFFICE)
        *_, dropped, _, unplaced = self.chunk(
            office, self.row("x", title="Ruby Developer"), self.row("y", first_seen="2000-01-01T00:00:00Z"),
            self.row("z", url="https://jobs.lever.co/hooli/z"), self.row("w", location="Remote, US"))
        self.assertEqual(unplaced, [office])
        self.assertEqual(dropped["location"], 3)

    def test_a_us_remote_second_place_brings_the_role_back(self):
        rows = [self.row(self.OFFICE), self.row(self.ABROAD, "Remote in Europe")]
        back, read = self.recover(rows, {"hooli": {self.OFFICE: "San Francisco; Remote (US)",
                                                   self.ABROAD: "Remote in Europe; Remote in the United States"}})
        self.assertEqual([j["location"] for j in back],
                         ["San Francisco; Remote (US)", "Remote in Europe; Remote in the United States"])
        self.assertEqual((back[0]["url"], back[0]["first_seen"]), (rows[0]["url"], rows[0]["first_seen"]))
        self.assertEqual(read, [("ashby", "hooli")])  # one request for the company, not one per role

    def test_roles_elsewhere_or_off_the_board_stay_dropped(self):
        rows = [self.row(self.OFFICE), self.row(self.ABROAD, "Remote in Europe"), self.row(self.TWICE)]
        back, _ = self.recover(rows, {"hooli": {self.OFFICE: "San Francisco; New York",
                                                self.ABROAD: "Remote in Europe; London"}})
        self.assertEqual(back, [])

    def test_the_boards_remote_flag_counts_only_beside_a_place_at_home(self):
        for places, kept in (("Seattle", 1), ("Americas", 1), ("Santiago", 0), ("Bogota; Cali", 0)):
            with self.subTest(places=places):
                back, _ = self.recover([self.row(self.OFFICE, "Santiago")], {"hooli": {self.OFFICE: places}}, remote=True)
                self.assertEqual(len(back), kept)

    def test_a_us_city_is_not_home_for_a_search_in_another_country(self):
        with patch.object(ff, "US_PATTERN", re.compile(r"\b(?:uk|united kingdom)\b")), \
                patch.object(ff, "FOREIGN_RE", re.compile(r"\b(?:usa|united states)\b")):
            for places, kept in (("Seattle", 0), ("Leeds, United Kingdom", 1)):
                with self.subTest(places=places):
                    back, _ = self.recover([self.row(self.OFFICE)], {"hooli": {self.OFFICE: places}}, remote=True)
                    self.assertEqual(len(back), kept)

    def test_boards_that_keep_failing_are_given_up_on(self):
        rows = [self.row(self.OFFICE, slug=f"co{n}") for n in range(60)]
        with self.assertLogs(ff.log, "WARNING") as logged:
            back, read = self.recover(rows, {f"co{n}": TimeoutError("timed out") for n in range(60)})
        self.assertEqual(back, [])
        self.assertLess(len(read), 15)  # Ashby is down: the other boards are not each waited for
        self.assertIn("giving up", logged.output[-1])

    def test_an_unreadable_board_costs_only_its_own_roles(self):
        rows = [self.row(self.TWICE, slug="initech"), self.row(self.OFFICE)]
        with self.assertLogs(ff.log, "WARNING") as logged:
            back, _ = self.recover(rows, {"initech": OSError("503"), "hooli": {self.OFFICE: "Austin, TX; Remote (US)"}})
        self.assertEqual([j["company"] for j in back], ["hooli"])
        self.assertIn("initech", logged.output[0])


class FeedCacheTests(unittest.TestCase):
    """The feed publishes one snapshot a day, so later runs that day reuse the first run's result."""

    class _Response:
        def __init__(self, body):
            self.body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return self.body

    def setUp(self):
        if os.path.exists(ff.FEED_CACHE_PATH):
            os.remove(ff.FEED_CACHE_PATH)
        self.chunk_calls = 0
        self.fail_chunks = False
        self.unplaced = []
        self.freshness = iter(())  # one per chunk; none left: a chunk without ATS names

    def fetch(self, last_updated="2026-11-28T17:09:28Z"):
        manifest = {"chunks": ["jobs_chunk_0.json.gz", "jobs_chunk_1.json.gz"], "last_updated": last_updated}
        test = self

        class Session:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def get(self, url, timeout=None):
                return test._Response(manifest)

        async def fake_chunk(session, semaphore, url):
            test.chunk_calls += 1
            if test.fail_chunks:
                return None
            job = {"url": url + "#job", "first_seen": "2026-11-28T00:00:00+00:00"}
            return 1000, [job], [("acme|frontend engineer", url, "2026-11-01T00:00:00", 2)], Counter(not_recent=999, location=1), next(self.freshness, {}), self.unplaced

        stats = {}
        with patch.object(ff.aiohttp, "ClientSession", Session), patch.object(ff, "fetch_chunk", fake_chunk), \
                contextlib.redirect_stdout(io.StringIO()):
            filtered, ats_index = asyncio.run(ff.fetch_github_feed(stats))
        return filtered, ats_index, stats["github_feed"]

    def test_same_snapshot_skips_the_chunk_downloads(self):
        first = self.fetch()
        self.assertEqual(self.chunk_calls, 2)
        second = self.fetch()
        self.assertEqual(self.chunk_calls, 2)
        self.assertEqual(second[:2], first[:2])
        self.assertTrue(second[2]["cached"])
        self.assertEqual(second[2]["fetched"], 2000)

    def test_a_role_brought_back_by_its_other_places_is_kept_cached_and_indexed(self):
        self.unplaced = [{"url": "u"}]
        role = {"title": "Frontend Engineer", "company": "Hooli", "location": "Remote in Europe; Remote (US)",
                "url": "https://jobs.ashbyhq.com/hooli/1", "first_seen": "2026-11-28T00:00:00+00:00"}
        with patch.object(ff, "recover_by_location", return_value=[role]) as recover:
            first = self.fetch()
            second = self.fetch()
        recover.assert_called_once_with(self.unplaced * 2)  # both chunks at once, and not again from the cache
        for filtered, index, stats in (first, second):
            self.assertIn(role, filtered)
            self.assertIn(role["url"], [e["url"] for e in index.values()])  # so a job board's copy is re-pointed here
            self.assertEqual((stats["kept"], stats["dropped"]["location"]), (3, 1))

    def test_the_newest_posting_of_each_ats_is_recorded_over_all_chunks_and_cached(self):
        self.freshness = iter([{"iCIMS": {"rows": 2, "newest": "2026-11-17T00:00:00Z"}},
                               {"iCIMS": {"rows": 3, "newest": "2026-11-16T00:00:00Z"},
                                "Lever": {"rows": 1, "newest": "2026-11-28T00:00:00Z"}}])
        expected = {"iCIMS": {"rows": 5, "newest": "2026-11-17T00:00:00Z"},
                    "Lever": {"rows": 1, "newest": "2026-11-28T00:00:00Z"}}
        self.assertEqual(self.fetch()[2]["ats"], expected)
        self.assertEqual(self.fetch()[2]["ats"], expected)  # from the cache
        self.assertEqual(self.chunk_calls, 2)

    def test_a_chunk_reports_the_newest_row_of_each_ats_whether_or_not_it_passes_the_filters(self):
        rows = [{"ats": "iCIMS", "first_seen": "2026-11-16T00:00:00Z", "title": "Nurse"},
                {"ats": "iCIMS", "first_seen": "2026-11-17T00:00:00Z", "title": "Cook"},
                {"ats": "iCIMS", "first_seen": None}, {"first_seen": "2026-11-17T00:00:00Z"}]
        *_, freshness, _ = ff._filter_chunk(gzip.compress(json.dumps(rows).encode()))
        self.assertEqual(freshness, {"iCIMS": {"rows": 2, "newest": "2026-11-17T00:00:00Z"}})

    def test_new_snapshot_downloads_again(self):
        self.fetch()
        self.fetch(last_updated="2026-11-29T17:09:28Z")
        self.assertEqual(self.chunk_calls, 4)

    def test_config_change_downloads_again(self):
        self.fetch()
        with patch.dict(ff._SOURCES_CFG, {"lookback_days": 99}):
            self.fetch()
        self.assertEqual(self.chunk_calls, 4)

    def test_partial_pull_is_not_cached(self):
        self.fail_chunks = True
        self.fetch()
        self.fail_chunks = False
        self.fetch()
        self.assertEqual(self.chunk_calls, 4)

    def test_feed_without_timestamp_is_never_cached(self):
        self.fetch(last_updated=None)
        self.fetch(last_updated=None)
        self.assertEqual(self.chunk_calls, 4)


class LinkedInDetailsCacheTests(unittest.TestCase):
    """The cache wraps a private jobspy method; these fail when a jobspy release renames or reshapes it."""

    def test_cache_round_trips_a_job_page_through_json(self):
        from jobspy.model import CompensationInterval, JobType
        page = {"description": "Build React apps", "job_type": [JobType.FULL_TIME],
                "interval": CompensationInterval.YEARLY, "min_amount": 150000.0, "max_amount": 180000.0}
        calls = []
        method = next(m for m in fi.LI_DETAIL_METHODS if hasattr(LinkedIn, m))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(fi, "LI_DETAILS_CACHE_PATH", f"{tmp}/cache.json"), \
                patch.object(fi, "LI_DETAIL_PAUSE_SECONDS", (0, 0)), \
                patch.object(LinkedIn, method, lambda self, job_id: calls.append(job_id) or dict(page)):
            fake = getattr(LinkedIn, method)
            finish = fi._install_linkedin_details_cache()
            self.assertIsNot(getattr(LinkedIn, method), fake, "cache did not wrap jobspy's job-page fetch")
            getattr(LinkedIn, method)(None, "1")
            self.assertEqual(finish(), 0)
            with open(f"{tmp}/cache.json") as f:
                self.assertEqual(json.load(f)["1"]["details"]["interval"], "YEARLY")
            finish = fi._install_linkedin_details_cache()
            cached = getattr(LinkedIn, method)(None, "1")
            self.assertEqual(finish(), 1)
        self.assertEqual(calls, ["1"])
        self.assertEqual(cached, page)

    def test_a_compensation_model_is_saved_and_restored(self):
        # jobspy 1.3+ returns pay as a Compensation model; before it was stored as a dict, saving the cache
        # raised TypeError and every LinkedIn job page was fetched again on the next run
        from jobspy.model import Compensation, CompensationInterval
        pay = Compensation(interval=CompensationInterval.YEARLY, min_amount=150000.0, max_amount=180000.0)
        method = next(m for m in fi.LI_DETAIL_METHODS if hasattr(LinkedIn, m))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(fi, "LI_DETAILS_CACHE_PATH", f"{tmp}/cache.json"), \
                patch.object(fi, "LI_DETAIL_PAUSE_SECONDS", (0, 0)), \
                patch.object(LinkedIn, method, lambda self, job_id: {"description": "React", "compensation": pay}):
            finish = fi._install_linkedin_details_cache()
            getattr(LinkedIn, method)(None, "7")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                finish()
            self.assertEqual(err.getvalue(), "")
            with open(f"{tmp}/cache.json") as f:
                self.assertEqual(json.load(f)["7"]["details"]["compensation"]["max_amount"], 180000.0)
            finish = fi._install_linkedin_details_cache()
            cached = getattr(LinkedIn, method)(None, "7")
            finish()
        self.assertEqual(cached["compensation"], pay)

    def test_a_closed_job_page_is_remembered_and_its_row_dropped(self):
        method = next(m for m in fi.LI_DETAIL_METHODS if hasattr(LinkedIn, m))
        banner = '<figure class="closed-job"><figcaption>No longer accepting applications</figcaption></figure>'

        class Session:
            def get(self, url):
                job_id = url.rsplit("/", 1)[-1]
                return SimpleNamespace(status_code=200, text=banner if job_id == "11" else "<html>open</html>")

        def fetch(self, job_id):
            self.session.get(f"https://www.linkedin.com/jobs/view/{job_id}")
            return {"description": "Build React and TypeScript apps. Fully remote in the US. " * 5}

        scraper = SimpleNamespace(session=Session(), scraper_input=SimpleNamespace(results_wanted=40))
        row = {"site": "linkedin", "title": "Frontend Engineer", "company": "Acme", "location": "Remote",
               "is_remote": True, "description": "Fully remote in the US. Build React and TypeScript apps. " * 5}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(fi, "LI_DETAILS_CACHE_PATH", f"{tmp}/cache.json"), \
                patch.object(fi, "LI_DETAIL_PAUSE_SECONDS", (0, 0)), \
                patch.object(fi, "LINKEDIN_CLOSED_JOB_IDS", set()), \
                patch.object(LinkedIn, method, fetch):
            finish = fi._install_linkedin_details_cache()
            getattr(LinkedIn, method)(scraper, "11")
            getattr(LinkedIn, method)(scraper, "12")
            finish()
            self.assertNotIn("get", vars(scraper.session), "the session's get was not restored")
            counts = {}
            self.assertIsNone(fi._row_to_job(dict(row, job_url="https://www.linkedin.com/jobs/view/11"), counts))
            self.assertEqual(counts, {"dropped": {"closed": 1}})
            self.assertIsNotNone(fi._row_to_job(dict(row, job_url="https://www.linkedin.com/jobs/view/12")))
            # A later run reads the closed state from the cache without fetching the page again
            fi.LINKEDIN_CLOSED_JOB_IDS.clear()
            finish = fi._install_linkedin_details_cache()
            getattr(LinkedIn, method)(None, "11")
            finish()
            self.assertTrue(fi.linkedin_job_closed("https://www.linkedin.com/jobs/view/frontend-engineer-at-acme-11"))
            self.assertFalse(fi.linkedin_job_closed("https://jobs.lever.co/acme/11"))

    def test_job_pages_stop_after_a_429_and_the_search_is_ended(self):
        method = next(m for m in fi.LI_DETAIL_METHODS if hasattr(LinkedIn, m))
        calls, sleeps = [], []
        counter = fi._ErrorCounter()
        scraper = SimpleNamespace(scraper_input=SimpleNamespace(results_wanted=40))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(fi, "LI_DETAILS_CACHE_PATH", f"{tmp}/cache.json"), \
                patch.object(fi.time, "sleep", sleeps.append), \
                patch.object(LinkedIn, method, lambda self, job_id: calls.append(job_id) or {}):
            finish = fi._install_linkedin_details_cache(counter)
            fetch = getattr(LinkedIn, method)
            fetch(scraper, "1")
            counter.handle(logging.LogRecord("jobspy.linkedin", logging.WARNING, "", 0,
                                             "job 2: response status code 429 (blocked: use a proxy)", None, None))
            self.assertEqual(fetch(scraper, "2"), {})
            finish()
        self.assertEqual(calls, ["1"])
        self.assertEqual(len(sleeps), 1, "uncached job pages should be spaced out")
        self.assertEqual(scraper.scraper_input.results_wanted, 0)


    def test_uncached_job_pages_stop_at_the_cap_and_cached_ones_are_still_served(self):
        method = next(m for m in fi.LI_DETAIL_METHODS if hasattr(LinkedIn, m))
        calls = []
        budget = fi._DetailBudget(2)
        scraper = SimpleNamespace(scraper_input=SimpleNamespace(results_wanted=40))
        with tempfile.TemporaryDirectory() as tmp:
            with open(f"{tmp}/cache.json", "w") as f:
                json.dump({"9": {"fetched": datetime.now(UTC).timestamp(), "details": {"description": "cached"}}}, f)
            with patch.object(fi, "LI_DETAILS_CACHE_PATH", f"{tmp}/cache.json"), \
                    patch.object(fi.time, "sleep", lambda s: None), \
                    patch.object(LinkedIn, method, lambda self, job_id: calls.append(job_id) or {"description": "x"}):
                finish = fi._install_linkedin_details_cache(budget=budget)
                fetch = getattr(LinkedIn, method)
                fetch(scraper, "1")
                self.assertEqual(scraper.scraper_input.results_wanted, 40)
                fetch(scraper, "2")
                self.assertEqual(scraper.scraper_input.results_wanted, 0, "the page that spends the cap ends the search")
                self.assertEqual(fetch(scraper, "3"), {})
                self.assertEqual(fetch(scraper, "9")["description"], "cached")
                finish()
        self.assertEqual(calls, ["1", "2"])
        self.assertEqual((budget.used, budget.spent), (2, True))

    def test_a_cap_of_zero_means_no_cap(self):
        budget = fi._DetailBudget(0)
        budget.used = 500
        self.assertFalse(budget.spent)


class ErrorCounterTests(unittest.TestCase):
    def emit(self, counter, level, message):
        counter.handle(logging.LogRecord("jobspy.linkedin", level, "", 0, message, None, None))

    def test_a_429_on_a_job_page_warning_counts_as_rate_limited_but_not_as_an_error(self):
        counter = fi._ErrorCounter()
        self.emit(counter, logging.WARNING, "job 4485613398: response status code 429 (blocked: use a proxy)")
        self.emit(counter, logging.WARNING, "empty page at start=50 (the end of the results, or throttled)")
        self.emit(counter, logging.INFO, "search page: 2")
        self.assertEqual((counter.count, counter.rate_limited), (0, 1))
        self.emit(counter, logging.ERROR, "response status code 429 (blocked: use a proxy)")
        self.assertEqual((counter.count, counter.rate_limited), (1, 2))

    def test_zip_recruiter_and_google_refusals_count_as_blocks(self):
        for message in ("ZipRecruiter response status code 307", "ZipRecruiter response status code 403",
                        "Google returned no job data"):
            counter = fi._ErrorCounter()
            self.emit(counter, logging.ERROR, message)
            self.assertEqual((counter.count, counter.rate_limited), (1, 1), message)


if __name__ == "__main__":
    unittest.main()
