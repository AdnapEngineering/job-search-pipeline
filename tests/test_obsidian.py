"""Stage 5 Obsidian output: note contents, never overwriting, blocklisting, the summary note and the setup check."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.commands.check as cs
import job_search_pipeline.pipeline as run_pipeline
from job_search_pipeline.core import blocklist, passed_over
from job_search_pipeline.core.config import atomic_write_json
from job_search_pipeline.core.errors import OutputFailed
from job_search_pipeline.outputs import obsidian


def match(n, score=90, **extra):
    return {"company": f"company {n}", "title": f"Frontend Engineer {n}", "score": score,
            "url": f"https://example.com/jobs/{n}", "location": "Remote", "reason": "APPLY: fits", **extra}


class _Base(unittest.TestCase):
    def setUp(self):
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.DELIVERED_PATH, {})
        atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, {})
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = tmp.name
        self.notes = os.path.join(self.vault, "Job Prospects")
        quiet = contextlib.ExitStack()
        quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.err = quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.addCleanup(quiet.close)

    def read(self, name):
        with open(os.path.join(self.notes, name), encoding="utf-8") as f:
            return f.read()


class NoteTests(_Base):
    def test_writes_one_note_per_match_with_properties(self):
        job = match(1, posted="2026-11-01T00:00:00", first_seen="2026-11-15T08:00:00", third_party=True,
                    reason='Strong "React" fit: design systems')
        urls = obsidian.sync_jobs_to_obsidian([job, match(2, score=50)], self.vault, min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1"])
        self.assertEqual(os.listdir(self.notes), ["Company 1 - Frontend Engineer 1.md"])
        note = self.read("Company 1 - Frontend Engineer 1.md")
        self.assertTrue(note.startswith("---\ncompany: \"Company 1\"\nrole: \"Frontend Engineer 1\"\n"))
        for line in ("match: 90", 'link: "https://example.com/jobs/1"', "date_added: 2026-11-15",
                     "originally_posted: 2026-11-01", "third_party: true", "status: Prospect", "applied: false", "  - job-prospect"):
            self.assertIn(line + "\n", note)
        self.assertIn('Strong "React" fit: design systems', note)  # body text is not escaped

    def test_roles_held_back_by_the_company_cap_are_linked_in_the_note(self):
        job = match(1, also_open=[{"title": "UI Engineer", "score": 83, "url": "https://example.com/jobs/9", "keys": []}])
        self.assertIn("## Also Open at This Company\n\n- [UI Engineer](https://example.com/jobs/9) (83%)\n",
                      obsidian.build_note(job))

    def test_what_the_careers_page_said_is_in_the_note(self):
        said = "Not found on the company's careers page (https://acme.example/careers); check it is still open."
        self.assertIn(f"## Why It Matches\n\nAPPLY: fits\n\n{said}\n", obsidian.build_note(match(1, direct_link_note=said)))
        self.assertIn("## Why It Matches\n\nAPPLY: fits\n\n[Open the posting]", obsidian.build_note(match(1)))

    def sync(self, *jobs):
        return obsidian.sync_jobs_to_obsidian(list(jobs), self.vault, min_score=80)

    def edit(self, name, old, new, folder=""):
        """Save the note as Obsidian does after a property is edited, optionally moved to a subfolder."""
        note = self.read(name)
        self.assertIn(old, note)
        os.remove(os.path.join(self.notes, name))
        os.makedirs(os.path.join(self.notes, folder), exist_ok=True)
        with open(os.path.join(self.notes, folder, name), "w", encoding="utf-8") as f:
            f.write(note.replace(old, new))

    def test_a_note_marked_applied_tags_a_later_role_there(self):
        for old, new, folder in (("applied: false", "applied: true", ""), ("status: Prospect", "status: Applied", ""),
                                 ('company: "Vandelay"\n', "company: Vandelay\nother: 1\n", "Done")):
            with self.subTest(new=new):
                atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, {})
                self.sync({**match(1), "company": "Vandelay"})
                name = "Vandelay - Frontend Engineer 1.md"
                self.edit(name, old, new, folder)
                if folder:  # Obsidian drops the quotes it doesn't need
                    path = os.path.join(self.notes, folder, name)
                    with open(path, encoding="utf-8") as f:
                        note = f.read()
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(note.replace("applied: false", "applied: true"))
                self.sync({**match(2), "company": "Vandelay"}, match(3))
                self.assertIn(f"## Why It Matches\n\n{blocklist.APPLIED_NOTE} APPLY: fits", self.read("Vandelay - Frontend Engineer 2.md"))
                self.assertNotIn(blocklist.APPLIED_NOTE, self.read("Company 3 - Frontend Engineer 3.md"))
                self.setUp()

    def test_applied_notes_are_read_even_with_nothing_to_write(self):
        self.sync({**match(1), "company": 'Say "Hi" Co'})
        self.edit("Say Hi Co - Frontend Engineer 1.md", "applied: false", "applied: true")
        self.assertEqual(self.sync(), [])
        self.assertEqual(list(blocklist.load_applied_companies().values()), ['Say "Hi" Co'])

    def test_only_a_notes_own_properties_count(self):
        os.makedirs(self.notes)
        for name, text in (("body.md", "---\ncompany: Acme\nstatus: Prospect\n---\napplied: true\n"),
                           ("plain.md", "company: Acme\napplied: true\n"), ("open.md", "---\ncompany: Acme\napplied: true\n"),
                           ("nameless.md", "---\napplied: true\n---\n")):
            with open(os.path.join(self.notes, name), "w", encoding="utf-8") as f:
                f.write(text)
        self.assertEqual(obsidian.harvest_applied_notes(obsidian._read_notes(self.vault)), 0)

    def test_a_note_marked_not_a_match_is_saved_with_its_reason(self):
        self.addCleanup(atomic_write_json, passed_over.PASSED_OVER_PATH, {})
        name = "Company 1 - Frontend Engineer 1.md"
        for written, kept in (('mismatch_reason: "Asks for Go: 5+ years"', "Asks for Go: 5+ years"),
                              ("mismatch_reason: Too senior", "Too senior"),
                              ("mismatch_reason: |-\n  Hybrid,\n  three days", "Hybrid, three days"),
                              ("mismatch_reason: Pay is under\n  the floor", "Pay is under the floor"), ('mismatch_reason: ""', "")):
            with self.subTest(written=written):
                self.setUp()
                atomic_write_json(passed_over.PASSED_OVER_PATH, {})
                self.sync(match(1))
                self.edit(name, 'not_a_match: false\nmismatch_reason: ""', f"not_a_match: true\n{written}")
                self.sync()
                [row] = passed_over.load().values()
                self.assertEqual({k: v for k, v in row.items() if k not in ("on", "found")},
                                 {"company": "Company 1", "title": "Frontend Engineer 1", "url": "https://example.com/jobs/1",
                                  "score": 90, "reason": kept})
                self.assertEqual(blocklist.load_applied_companies(), {})

    def test_a_note_left_alone_or_from_before_the_property_saves_nothing(self):
        self.addCleanup(atomic_write_json, passed_over.PASSED_OVER_PATH, {})
        self.sync(match(1), match(2))
        self.edit("Company 2 - Frontend Engineer 2.md", 'not_a_match: false\nmismatch_reason: ""\n', "")
        self.sync()
        self.assertEqual(passed_over.load(), {})

    def test_unsafe_characters_are_removed_from_the_note_name(self):
        name = obsidian.note_name({"company": "a/b: co", "title": 'Engineer [Remote] #1 | "UI"?'})
        self.assertEqual(name, "A B Co - Engineer Remote 1 UI")

    def test_existing_note_is_kept_and_still_counts(self):
        os.makedirs(self.notes)
        path = os.path.join(self.notes, "Company 1 - Frontend Engineer 1.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("my edits")
        urls = obsidian.sync_jobs_to_obsidian([match(1)], self.vault, min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1"])
        self.assertEqual(self.read("Company 1 - Frontend Engineer 1.md"), "my edits")

    def test_written_roles_wait_for_the_other_outputs_and_are_not_written_again(self):
        both = {"obsidian", "notion"}
        self.assertEqual(len(obsidian.sync_jobs_to_obsidian([match(1)], self.vault, min_score=80, active_sinks=both)), 1)
        self.assertEqual(blocklist.load_blocklist(), set())
        self.assertEqual(obsidian.sync_jobs_to_obsidian([match(1)], self.vault, min_score=80, active_sinks=both), [])
        obsidian.sync_jobs_to_obsidian([match(2)], self.vault, min_score=80)
        self.assertEqual(obsidian.sync_jobs_to_obsidian([match(2)], self.vault, min_score=80), [])

    def test_missing_vault_writes_nothing(self):
        missing = os.path.join(self.vault, "nope")
        with self.assertRaisesRegex(OutputFailed, "does not exist"):
            obsidian.sync_jobs_to_obsidian([match(1)], missing, min_score=80)
        self.assertFalse(os.path.exists(missing))

    def test_a_vault_that_cannot_be_written_is_a_failed_output(self):
        full = OSError("No space left on device")
        with patch.object(obsidian, "_write_new", side_effect=full), \
                self.assertRaisesRegex(OutputFailed, r"none of the 2 note\(s\).*No space left"):
            obsidian.sync_jobs_to_obsidian([match(1), match(2)], self.vault, min_score=80)
        self.assertEqual(blocklist.load_blocklist(), set())  # so both are tried again
        with patch.object(obsidian, "atomic_write_text", side_effect=full), self.assertRaises(OutputFailed):
            obsidian.log_run_summary_to_obsidian({"top_matches": []}, [], vault_path=self.vault, history=[])

    def test_one_unwritable_note_keeps_the_others(self):
        with patch.object(obsidian, "_write_new", side_effect=[OSError("name too long"), True]):
            urls = obsidian.sync_jobs_to_obsidian([match(1), match(2)], self.vault, min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/2"])

    def test_summary_note_is_rewritten_each_run(self):
        results = {"top_matches": [match(1)], "total_evaluated": 40, "ai_skipped": [], "manual_reviews": []}
        path = obsidian.log_run_summary_to_obsidian(results, ["u"], min_score=80, vault_path=self.vault,
                                                    history=[{"time": "2026-11-15 07:10", "summary": "old run"}])
        obsidian.log_run_summary_to_obsidian(results, ["u"], min_score=80, vault_path=self.vault,
                                             history=[{"time": "2026-11-16 07:10", "summary": "newer run"}])
        with open(path, encoding="utf-8") as f:
            text = f.read()
        self.assertEqual(os.path.basename(path), "Job Search Run Summary.md")
        self.assertIn("| 40 | 1 | 1 | 1 |", text)
        self.assertIn("[Company 1 — Frontend Engineer 1](https://example.com/jobs/1)", text)
        self.assertIn("newer run", text)
        self.assertNotIn("old run", text)
        self.assertEqual(os.listdir(self.notes), ["Job Search Run Summary.md"])


class PipelineWiringTests(unittest.TestCase):
    def test_flag_overrides_config_and_no_obsidian_wins_over_config(self):
        args = run_pipeline.parse_args(["--obsidian-vault", "~/vault"])
        self.assertEqual(run_pipeline.obsidian_vault(args), os.path.expanduser("~/vault"))
        with patch.object(run_pipeline, "OBSIDIAN_ENABLED", True), patch.object(run_pipeline, "VAULT_PATH", "/v"):
            self.assertEqual(run_pipeline.obsidian_vault(run_pipeline.parse_args([])), "/v")
            self.assertIsNone(run_pipeline.obsidian_vault(run_pipeline.parse_args(["--no-obsidian"])))
        self.assertIsNone(run_pipeline.obsidian_vault(run_pipeline.parse_args([])))


class CheckTests(_Base):
    def run_check(self, cfg, env=None):
        report = cs.Report()
        cs.check_obsidian(report, cfg, env or {})
        return report.results[-1][:2]

    def test_off_by_default(self):
        self.assertEqual(self.run_check({}), (cs.OFF, "Obsidian"))

    def test_enabled_without_a_vault_fails(self):
        self.assertEqual(self.run_check({"obsidian": {"enabled": True}}), (cs.FAIL, "Obsidian"))
        missing = {"obsidian": {"enabled": True, "vault_path": os.path.join(self.vault, "nope")}}
        self.assertEqual(self.run_check(missing), (cs.FAIL, "Obsidian"))

    def test_folder_without_dot_obsidian_warns_and_a_vault_passes(self):
        cfg = {"obsidian": {"enabled": True}}
        self.assertEqual(self.run_check(cfg, {"OBSIDIAN_VAULT": self.vault}), (cs.WARN, "Obsidian"))
        os.mkdir(os.path.join(self.vault, ".obsidian"))
        self.assertEqual(self.run_check(cfg, {"OBSIDIAN_VAULT": self.vault}), (cs.OK, "Obsidian"))


if __name__ == "__main__":
    unittest.main()
