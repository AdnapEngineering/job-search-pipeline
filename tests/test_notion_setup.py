"""`job-search notion-setup`: creates the database the sync needs and saves its id, with every request mocked."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.outputs.notion as sync
from job_search_pipeline import tracker
from job_search_pipeline.commands import notion_setup

PAGE = "0123456789abcdef0123456789abcdef"
PAGE_UUID = "01234567-89ab-cdef-0123-456789abcdef"
NEW_DB = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER = "ffffffffffffffffffffffffffffffff"


class _Res:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code, self._payload, self.text = status_code, payload, text

    def json(self):
        if self._payload is None:
            raise ValueError("not JSON")
        return self._payload


CREATED = _Res(200, {"id": NEW_DB, "url": "https://www.notion.so/" + NEW_DB.replace("-", "")})


class _Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "config.json")
        # No test may reach the network: each one sets its own reply
        self.post = self.enterContext(patch.object(sync.session, "post", side_effect=AssertionError("live POST")))
        self.get = self.enterContext(patch.object(sync.session, "get", side_effect=AssertionError("live GET")))
        self.enterContext(patch.dict(os.environ, {"JOB_PIPELINE_CONFIG": self.path, "NOTION_TOKEN": "ntn_test"}))
        os.environ.pop("NOTION_DATABASE_ID", None)

    def reply(self, mock, value):
        mock.side_effect = [value]

    def write_config(self, config):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(config, f)

    def read(self, path=None):
        with open(path or self.path, encoding="utf-8") as f:
            return json.load(f)

    def run_command(self, *argv):
        """(exit code, stdout + stderr)"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = notion_setup.main(list(argv))
            except SystemExit as e:  # argparse
                code = e.code
        return code, out.getvalue()


class NotionIdTests(unittest.TestCase):
    def test_ids_and_page_links(self):
        for text in (PAGE, PAGE_UUID, PAGE.upper(), f"  {PAGE} ", f"https://www.notion.so/{PAGE}",
                     f"https://www.notion.so/acme/Job-Search-{PAGE}?pvs=4#{OTHER}",
                     f"https://www.notion.so/acme/Cafe-{PAGE}/", f"https://www.notion.so/{PAGE_UUID}",
                     f"https://www.notion.so/{OTHER}?v={OTHER}&p={PAGE}&pm=s"):  # a page open beside a database
            with self.subTest(text=text):
                self.assertEqual(notion_setup.notion_id(text), PAGE_UUID)

    def test_a_link_without_an_id_is_refused(self):
        for text in ("", "Job Search", "https://www.notion.so/acme", PAGE[:-1], PAGE + "0",
                     f"https://www.notion.so/acme?v={PAGE}"):
            with self.subTest(text=text):
                self.assertIsNone(notion_setup.notion_id(text))


class CreateTests(_Base):
    def test_creates_the_schema_under_the_parent_and_saves_the_id_with_a_backup(self):
        before = {"notion": {"database_id": "", "summary_page_id": "p"}, "titles": {"target_patterns": ["é"]}}
        self.write_config(before)
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", f"https://www.notion.so/Jobs-{PAGE}")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.post.call_args.args[0], f"{sync.NOTION_API}/databases")
        body = self.post.call_args.kwargs["json"]
        self.assertEqual(body["parent"], {"type": "page_id", "page_id": PAGE_UUID})
        self.assertEqual(body["properties"], sync.database_schema())
        self.assertEqual(self.post.call_args.kwargs["headers"]["Authorization"], "Bearer ntn_test")
        self.assertIn(NEW_DB, out)
        self.assertEqual(self.read(), {**before, "notion": {"database_id": NEW_DB, "summary_page_id": "p"}})
        self.assertEqual(self.read(self.path + ".bak"), before)

    def test_a_config_without_a_notion_section_gets_one(self):
        self.write_config({"titles": {}})
        self.reply(self.post, CREATED)
        self.assertEqual(self.run_command("--parent", PAGE)[0], 0)
        self.assertEqual(self.read(), {"titles": {}, "notion": {"database_id": NEW_DB}})

    def test_an_id_already_set_is_kept_without_save(self):
        self.write_config({"notion": {"database_id": "old-db"}})
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", PAGE)
        self.assertEqual(code, 0)
        self.assertEqual(self.read()["notion"]["database_id"], "old-db")
        self.assertFalse(os.path.exists(self.path + ".bak"))
        self.assertIn("old-db", out)
        self.assertIn(NEW_DB, out)

    def test_save_replaces_it_and_prints_the_old_one(self):
        self.write_config({"notion": {"database_id": "old-db", "summary_block_id": "old-callout"}})
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", PAGE, "--save")
        self.assertEqual(code, 0)
        # Only the id changes; the old Callout would go on being updated, so the person is told
        self.assertEqual(self.read()["notion"], {"database_id": NEW_DB, "summary_block_id": "old-callout"})
        self.assertEqual(self.read(self.path + ".bak")["notion"]["database_id"], "old-db")
        self.assertIn("old-db", out)
        self.assertIn("summary_block_id", out)

    def test_an_environment_id_that_would_win_is_pointed_out(self):
        self.write_config({})
        self.reply(self.post, CREATED)
        with patch.dict(os.environ, {"NOTION_DATABASE_ID": "env-db"}):
            code, out = self.run_command("--parent", PAGE)
        self.assertEqual(code, 0)
        self.assertIn("NOTION_DATABASE_ID", out)
        self.assertIn("env-db", out)

    def test_without_a_config_the_id_is_printed_and_no_config_is_made(self):
        # A config.json holding only the id would make `job-search setup` refuse to run
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", PAGE)
        self.assertEqual(code, 0)
        self.assertIn(NEW_DB, out)
        self.assertFalse(os.path.exists(self.path))

    def test_save_without_a_usable_config_stops_before_creating_anything(self):
        self.assertEqual(self.run_command("--parent", PAGE, "--save")[0], 1)
        with open(self.path, "w") as f:
            f.write('{"notion": {')
        self.assertEqual(self.run_command("--parent", PAGE)[0], 1)
        self.post.assert_not_called()
        with open(self.path) as f:
            self.assertEqual(f.read(), '{"notion": {')

    def test_a_failed_save_still_reports_the_new_id(self):
        self.write_config({})
        self.reply(self.post, CREATED)
        with patch.object(notion_setup, "save_config", side_effect=PermissionError("read-only")):
            code, out = self.run_command("--parent", PAGE)
        self.assertEqual(code, 1)
        self.assertIn(NEW_DB, out)
        self.assertIn("read-only", out)

    def test_notion_errors_exit_1_with_the_fix_and_leave_the_config_alone(self):
        self.write_config({"notion": {}})
        for reply, expected in (
                (_Res(404, {"message": "Could not find page"}), "share the page with your integration"),
                (_Res(401, {"message": "API token is invalid."}), "token was rejected"),
                (_Res(403, {"message": "Insufficient permissions"}), "Insert content"),
                (_Res(400, {"message": "is a database, not a page"}), "is a database, not a page"),
                (_Res(502, text="<html>bad gateway"), "bad gateway"),
                (_Res(200), "unexpected reply"),
                (sync.requests.ConnectionError("down"), "could not reach"),
                (sync.requests.ReadTimeout("slow"), "may still have been created")):
            with self.subTest(expected=expected):
                self.reply(self.post, reply)
                code, out = self.run_command("--parent", PAGE)
                self.assertEqual(code, 1)
                self.assertIn(expected, out)
                self.assertEqual(self.read(), {"notion": {}})

    def test_a_missing_token_or_bad_parent_sends_nothing(self):
        self.write_config({})
        self.assertEqual(self.run_command("--parent", "my page")[0], 2)
        self.assertEqual(self.run_command()[0], 2)
        with patch.dict(os.environ):
            del os.environ["NOTION_TOKEN"]
            code, out = self.run_command("--parent", PAGE)
        self.assertEqual(code, 1)
        self.assertIn("NOTION_TOKEN", out)
        self.post.assert_not_called()


class TrackerTests(_Base):
    """`--tracker` creates the application tracker `job-search outcomes` reads, for someone who has none."""

    def test_it_is_created_and_saved_without_touching_the_jobs_database(self):
        before = {"notion": {"database_id": "jobs-db", "summary_block_id": "callout"}, "outcomes": {"no_reply_days": 30}}
        self.write_config(before)
        self.reply(self.post, CREATED)
        with patch.dict(os.environ, {"NOTION_DATABASE_ID": "env-db"}):
            code, out = self.run_command("--parent", PAGE, "--tracker")
        self.assertEqual(code, 0, out)
        body = self.post.call_args.kwargs["json"]
        self.assertEqual(body["title"][0]["text"]["content"], "Application Tracker")
        self.assertEqual(body["properties"], tracker.database_schema())
        self.assertEqual(self.read(), {**before, "outcomes": {"no_reply_days": 30, "tracker_database_id": NEW_DB}})
        self.assertIn("job-search outcomes", out)
        for about_the_jobs_database in ("NOTION_DATABASE_ID", "Callout", "jobs-db"):
            self.assertNotIn(about_the_jobs_database, out)

    def test_a_tracker_already_set_is_kept_without_save(self):
        self.write_config({"outcomes": {"tracker_database_id": "my-tracker"}})
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", PAGE, "--tracker")
        self.assertEqual(code, 0)
        self.assertEqual(self.read()["outcomes"]["tracker_database_id"], "my-tracker")
        self.assertIn("already reads applications from my-tracker", out)
        self.reply(self.post, CREATED)
        self.assertEqual(self.run_command("--parent", PAGE, "--tracker", "--save")[0], 0)
        self.assertEqual(self.read()["outcomes"]["tracker_database_id"], NEW_DB)

    def test_without_a_config_it_names_the_setting_and_no_env_variable(self):
        self.reply(self.post, CREATED)
        code, out = self.run_command("--parent", PAGE, "--tracker")
        self.assertEqual(code, 0)
        self.assertIn("outcomes.tracker_database_id", out)
        self.assertNotIn(".env", out)
        self.assertFalse(os.path.exists(self.path))

    def test_it_does_not_combine_with_check(self):
        code, out = self.run_command("--check", "--tracker")
        self.assertEqual(code, 2)
        self.assertIn("job-search --check", out)


class CheckTests(_Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(sync, "DEFAULT_DB_ID", NEW_DB))

    def check(self, changes=(), drop=()):
        """--check against a database with the sync's schema, minus `drop`, with the types in `changes`."""
        kinds = {name: next(iter(spec)) for name, spec in sync.database_schema().items() if name not in drop}
        kinds.update(changes)
        self.reply(self.get, _Res(200, {"title": [{"plain_text": "Jobs"}],
                                        "properties": {name: {"type": kind} for name, kind in kinds.items()}}))
        return self.run_command("--check")

    def test_a_matching_database_passes(self):
        code, out = self.check({"Notes": "rich_text"})  # other columns are the person's own
        self.assertEqual(code, 0, out)
        self.assertEqual(self.get.call_args.args[0], f"{sync.NOTION_API}/databases/{NEW_DB}")
        self.assertNotIn("Notes", out)
        self.post.assert_not_called()

    def test_a_missing_and_a_mistyped_property_are_both_listed_with_the_fix(self):
        code, out = self.check({"Match %": "number"}, drop=["Link"])
        self.assertEqual(code, 1)
        self.assertIn('"Link" is missing: add a property with that name and type URL', out)
        self.assertIn('"Match %" is number: change its type to Text', out)
        self.assertNotIn("Location", out)

    def test_the_title_column_is_renamed_not_added(self):
        # Notion allows exactly one title property, so neither adding one nor changing a type can work
        code, out = self.check({"Name": "title"}, drop=["Company & Stage"])
        self.assertEqual(code, 1)
        self.assertIn('rename the title column "Name" to "Company & Stage"', out)
        code, out = self.check({"Name": "title", "Company & Stage": "rich_text"})
        self.assertEqual(code, 1)
        self.assertIn('rename or delete it, then rename the title column "Name" to "Company & Stage"', out)

    def test_another_property_as_the_title_column(self):
        code, out = self.check({"Link": "title"}, drop=["Company & Stage"])
        self.assertEqual(code, 1)
        self.assertIn('rename the title column "Link" to "Company & Stage"', out)
        self.assertIn('then add a property "Link" with type URL', out)
        self.assertNotIn("change its type", out)

    def test_missing_optional_properties_are_mentioned_but_pass(self):
        code, out = self.check(drop=["Originally Posted", "Applied"])
        self.assertEqual(code, 0)
        self.assertIn('"Originally Posted" (Date)', out)
        self.assertIn('"Applied" (Checkbox)', out)

    def test_errors_exit_1_with_the_fix(self):
        for reply, expected in (
                (_Res(404, {"message": "Could not find database"}), "share the database with your integration"),
                (_Res(403, {"message": "Insufficient permissions"}), "Read content"),
                (_Res(200), "unexpected reply"),
                (_Res(200, {"object": "error"}), "unexpected reply"),
                (sync.requests.ConnectionError("down"), "could not reach")):
            with self.subTest(expected=expected):
                self.reply(self.get, reply)
                code, out = self.run_command("--check")
                self.assertEqual(code, 1)
                self.assertIn(expected, out)

    def test_without_a_database_id_it_says_how_to_make_one(self):
        with patch.object(sync, "DEFAULT_DB_ID", ""):
            code, out = self.run_command("--check")
        self.assertEqual(code, 1)
        self.assertIn("--parent", out)
        self.get.assert_not_called()

    def test_it_does_not_combine_with_creating(self):
        self.assertEqual(self.run_command("--check", "--parent", PAGE)[0], 2)
        self.assertEqual(self.run_command("--check", "--save")[0], 2)
        self.get.assert_not_called()
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
