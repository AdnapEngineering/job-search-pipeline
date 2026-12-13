"""Stage 5 text export: appended runs, the score floor, and blocklisting so later runs add only new matches."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.core import blocklist
from job_search_pipeline.core.config import atomic_write_json
from job_search_pipeline.outputs import text_export


def match(n, score=90, **extra):
    return {"company": f"company {n}", "title": f"Frontend Engineer {n}", "score": score,
            "url": f"https://example.com/jobs/{n}", "location": "Remote", "reason": "APPLY: fits", **extra}


class TextExportTests(unittest.TestCase):
    def setUp(self):
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.DELIVERED_PATH, {})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "out", "matches.txt")
        quiet = contextlib.ExitStack()
        quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.addCleanup(quiet.close)

    def read(self):
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_qualified_matches_are_written_with_their_details(self):
        urls = text_export.export_jobs_to_text([match(1, posted="2026-11-01"), match(2, score=60)],
                                               path=self.path, min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1"])
        text = self.read()
        self.assertIn("1 new match(es) (min score 80%)", text)
        self.assertIn("[90%] Company 1 — Frontend Engineer 1\n", text)
        for line in ("Location: Remote", "Posted: 2026-11-01", "Why: APPLY: fits", "Link: https://example.com/jobs/1"):
            self.assertIn("    " + line + "\n", text)
        self.assertNotIn("Frontend Engineer 2", text)

    def test_roles_held_back_by_the_company_cap_are_listed(self):
        job = match(1, also_open=[{"title": "UI Engineer", "score": 83, "url": "https://example.com/jobs/9", "keys": []}])
        self.assertTrue(text_export.format_job(job).endswith(
            "\n    Also open: UI Engineer (83%) https://example.com/jobs/9"))

    def test_empty_fields_are_left_out(self):
        self.assertEqual(text_export.format_job({"score": 85, "company": None, "title": ""}),
                         "[85%] Unknown — Unknown Role")

    def test_later_runs_append_only_new_matches(self):
        text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        self.assertEqual(text_export.export_jobs_to_text([match(1), match(2)], path=self.path, min_score=80),
                         ["https://example.com/jobs/2"])
        text = self.read()
        self.assertEqual(text.count("===== Job Search Run"), 2)
        self.assertEqual(text.count("Company 1 — Frontend Engineer 1"), 1)

    def test_a_role_waiting_on_another_output_is_written_once_and_blocklisted_when_both_have_it(self):
        both = {"txt", "notion"}
        for _ in range(2):  # Notion missed it both times
            text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80, active_sinks=both)
        self.assertEqual(self.read().count("Company 1 — Frontend Engineer 1"), 1)
        self.assertEqual(blocklist.load_blocklist(), set())  # so Notion still gets it
        self.assertEqual(blocklist.select_new_matches([match(1)], 80, verbose=False, sink="notion"), [match(1)])
        blocklist.record_delivered([match(1)], "notion", both)
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/1"})
        self.assertEqual(blocklist.load_delivered(), {})

    def test_a_role_left_waiting_on_an_output_since_turned_off_is_blocklisted(self):
        text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80, active_sinks={"txt", "notion"})
        text_export.export_jobs_to_text([match(2)], path=self.path, min_score=80)  # Notion is off now
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/1", "https://example.com/jobs/2"})
        self.assertEqual(blocklist.load_delivered(), {})

    def test_a_run_stopped_before_recording_does_not_write_the_role_twice(self):
        with patch.object(text_export, "record_delivered", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        urls = text_export.export_jobs_to_text([match(1), match(2)], path=self.path, min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1", "https://example.com/jobs/2"])
        text = self.read()
        self.assertEqual((text.count("/jobs/1"), text.count("/jobs/2")), (1, 1))
        self.assertIn("https://example.com/jobs/1", blocklist.load_blocklist())

    def test_an_undismissed_role_is_written_again(self):
        text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        self.assertEqual(self.read().count("Link: https://example.com/jobs/1\n"), 2)

    def test_a_stopped_run_is_remembered_past_runs_without_the_role_then_forgotten(self):
        with patch.object(text_export, "record_delivered", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        text_export.export_jobs_to_text([match(2)], path=self.path, min_score=80)
        text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        self.assertEqual(self.read().count("Link: https://example.com/jobs/1\n"), 1)
        self.assertFalse(os.path.exists(text_export.PENDING_PATH))

    def test_an_export_file_in_another_encoding_is_still_appended_to(self):
        with patch.object(text_export, "record_delivered", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            text_export.export_jobs_to_text([match(1)], path=self.path, min_score=80)
        text = self.read()
        with open(self.path, "w", encoding="cp1252") as f:
            f.write(text)
        text_export.export_jobs_to_text([match(1), match(2)], path=self.path, min_score=80)
        with open(self.path, "rb") as f:
            data = f.read()
        self.assertEqual((data.count(b"/jobs/1"), data.count(b"/jobs/2")), (1, 1))

    def test_nothing_new_writes_nothing(self):
        self.assertEqual(text_export.export_jobs_to_text([match(1, score=50)], path=self.path, min_score=80), [])
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
