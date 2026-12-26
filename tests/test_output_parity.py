"""Whichever output a person uses, a match carries the same information. A field added to one belongs in all of them."""
import contextlib
import io
import json
import unittest

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.core import blocklist
from job_search_pipeline.core.config import atomic_write_json
from job_search_pipeline.outputs import html_digest, notion, obsidian, text_export

URL = "https://example.com/jobs/1"
# field: what every output must show of it
SHOWN = {
    "company": "Hooli, Inc.",
    "title": "Frontend Engineer",
    "location": "Remote, US",
    "url": URL,
    "posted": "2026-11-01",
    "reason": "APPLY: strong React fit",
    "direct_link_note": "Listed on the company's careers page (https://hooli.example/careers).",
}
JOB = {**SHOWN, "score": 91, "first_seen": "2026-11-15T08:00:00", "keys": []}
ALSO_OPEN = {"title": "UI Engineer", "score": 83, "url": "https://example.com/jobs/9", "keys": []}


class OutputParityTests(unittest.TestCase):
    def setUp(self):
        for path, empty in ((blocklist.BLOCKLIST_PATH, []), (blocklist.ROLE_BLOCKLIST_PATH, []),
                            (blocklist.APPLIED_COMPANIES_PATH, {"hooli": "Hooli"}), (html_digest.DIGEST_STORE_PATH, {})):
            atomic_write_json(path, empty)
        self.addCleanup(atomic_write_json, blocklist.APPLIED_COMPANIES_PATH, {})

    def outputs(self, job):
        """{output: everything it writes about `job`}, each through the function that writes one match."""
        with contextlib.redirect_stdout(io.StringIO()):
            tagged = blocklist.tag_applied([job])[0]
        store = html_digest.update_store({"top_matches": [job]})
        return {
            "Notion": json.dumps(notion._build_notion_payload(tagged, "db"), ensure_ascii=False),
            "Obsidian": obsidian.build_note(tagged),
            "text file": text_export.format_job(tagged),
            "digest": json.dumps(store, ensure_ascii=False),
        }

    def test_every_output_shows_every_field(self):
        for name, written in self.outputs(JOB).items():
            for field, value in SHOWN.items():
                with self.subTest(output=name, field=field):
                    self.assertIn(value, written)
            with self.subTest(output=name, field="score"):
                self.assertIn("91", written)

    def test_every_output_says_when_the_company_was_applied_to_before(self):
        for name, written in self.outputs(JOB).items():
            with self.subTest(output=name):
                self.assertIn('"applied_company": "Hooli"' if name == "digest" else blocklist.APPLIED_NOTE, written)

    def test_every_list_of_new_roles_names_the_ones_held_back_by_the_company_cap(self):
        written = self.outputs({**JOB, "also_open": [ALSO_OPEN]})
        for name in ("Notion", "Obsidian", "text file"):  # the digest shows them as cards of their own
            with self.subTest(output=name):
                self.assertIn("UI Engineer", written[name])


if __name__ == "__main__":
    unittest.main()
