"""`job-search dismiss` / `job-search applied`: the command-line way to stop a role coming back."""
import contextlib
import io
import unittest

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.commands import marks
from job_search_pipeline.core import blocklist, passed_over
from job_search_pipeline.core.config import atomic_write_json, load_json
from job_search_pipeline.outputs import html_digest

URL = "https://boards.greenhouse.io/acme/jobs/123"
RECORD = {"url": URL, "company": "Acme", "title": "Frontend Engineer", "score": 88,
          "keys": ["acme|frontendengineer", "jd:abc"], "first_seen": "2026-11-01T10:00:00+00:00",
          "last_seen": "2026-11-01T10:00:00+00:00"}


class MarkCommandTests(unittest.TestCase):
    def setUp(self):
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, {})
        atomic_write_json(html_digest.DIGEST_STORE_PATH, {URL: dict(RECORD)})
        atomic_write_json(marks.ENRICHED_JOBS, [])
        atomic_write_json(passed_over.PASSED_OVER_PATH, {})
        self.addCleanup(atomic_write_json, passed_over.PASSED_OVER_PATH, {})

    def run_cmd(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = marks.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def store_record(self):
        return load_json(html_digest.DIGEST_STORE_PATH)[URL]

    def test_dismiss_blocklists_the_url_and_every_role_key(self):
        code, out = self.run_cmd("dismiss", URL + "?utm_source=x")
        self.assertEqual(code, 0)
        self.assertEqual(blocklist.load_blocklist(), {URL})
        self.assertEqual(blocklist.load_role_blocklist(), {"acme|frontendengineer", "jd:abc"})
        self.assertEqual(self.store_record()["status"], "dismissed")
        self.assertIn("Dismissed: Acme · Frontend Engineer", out)
        self.assertEqual(blocklist.load_applied_companies(), {})

    def test_applied_also_remembers_the_company(self):
        self.assertEqual(self.run_cmd("applied", URL)[0], 0)
        self.assertEqual(blocklist.load_applied_companies(), {"acme": "Acme"})
        self.assertEqual(self.store_record()["status"], "applied")
        self.assertIn(URL, blocklist.load_blocklist())

    def test_a_dismissed_role_is_saved_as_turned_down_with_its_reason(self):
        self.run_cmd("dismiss", URL)
        [row] = passed_over.load().values()
        self.assertEqual({k: v for k, v in row.items() if k != "on"}, {
            "company": "Acme", "title": "Frontend Engineer", "url": URL, "score": 88, "reason": "", "found": "2026-11-01"})
        self.assertEqual(self.run_cmd("dismiss", URL, "--reason", "Asks for Go")[0], 0)
        self.assertEqual(passed_over.load()[URL]["reason"], "Asks for Go")
        # The same role ticked in Notion or Obsidian is not counted twice
        passed_over.remember([{"id": "p1", "url": URL + "?utm_source=x", "reason": "Asks for Go", "score": 88}])
        self.assertEqual(len(passed_over.load()), 1)
        self.assertEqual(self.run_cmd("dismiss", "--undo", URL)[0], 0)
        self.assertEqual(passed_over.load(), {})

    def test_a_reason_goes_only_with_dismiss(self):
        self.assertEqual(self.run_cmd("applied", URL, "--reason", "x")[0], 2)
        self.assertEqual(self.run_cmd("dismiss", "--undo", URL, "--reason", "x")[0], 2)
        self.run_cmd("applied", URL)
        self.run_cmd("dismiss", "https://example.com/unknown")  # nothing is known about it
        self.assertEqual(passed_over.load(), {})

    def test_undo_lets_the_role_come_back(self):
        self.run_cmd("applied", URL)
        code, out = self.run_cmd("applied", "--undo", URL)
        self.assertEqual(code, 0)
        self.assertEqual((blocklist.load_blocklist(), blocklist.load_role_blocklist()), (set(), set()))
        self.assertEqual(blocklist.load_applied_companies(), {})
        self.assertNotIn("status", self.store_record())
        self.assertIn("Undone", out)

    def test_role_found_only_in_the_fetched_postings_gets_its_keys(self):
        atomic_write_json(html_digest.DIGEST_STORE_PATH, {})
        other = "https://jobs.lever.co/beta/9"
        atomic_write_json(marks.ENRICHED_JOBS, [{"url": other, "company": "Beta", "title": "UI Engineer"}])
        self.run_cmd("dismiss", other)
        self.assertEqual(blocklist.load_role_blocklist(), {"beta|uiengineer"})

    def test_a_url_found_under_a_reposts_old_link_uses_that_record(self):
        old = "https://example.com/old"
        atomic_write_json(html_digest.DIGEST_STORE_PATH, {URL: dict(RECORD, previous_urls=[old])})
        self.run_cmd("dismiss", old)
        self.assertEqual(blocklist.load_blocklist(), {old, URL})

    def test_unknown_url_is_blocked_by_url_only_with_a_note(self):
        code, out = self.run_cmd("dismiss", "https://example.com/unknown")
        self.assertEqual(code, 0)
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/unknown"})
        self.assertEqual(blocklist.load_role_blocklist(), set())
        self.assertIn("not among recent matches", out)

    def test_bad_input_exits_2(self):
        self.assertEqual(self.run_cmd("dismiss")[0], 2)
        self.assertEqual(self.run_cmd("dismiss", "not-a-url")[0], 2)
        self.assertEqual(blocklist.load_blocklist(), set())


if __name__ == "__main__":
    unittest.main()
