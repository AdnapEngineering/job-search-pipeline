"""Stage 5: Notion rate limits, per-page blocklisting, held reviews, and honest summary counts."""
import contextlib
import functools
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.outputs.notion as sync
import job_search_pipeline.pipeline as run_pipeline
from job_search_pipeline import review
from job_search_pipeline.ai import cli as ai_cli
from job_search_pipeline.core import blocklist, passed_over
from job_search_pipeline.core.config import atomic_write_json, load_json
from job_search_pipeline.core.errors import OutputFailed
from job_search_pipeline.outputs.html_digest import DIGEST_STORE_PATH


class _Res:
    def __init__(self, status_code, headers=None, text="", payload=None):
        self.status_code, self.headers, self.text, self._payload = status_code, headers or {}, text, payload

    def json(self):
        return self._payload or {}


def match(n, score=90, **extra):
    return {"company": f"Company {n}", "title": f"Frontend Engineer {n}", "score": score,
            "url": f"https://example.com/jobs/{n}", "location": "Remote", "reason": "APPLY: fits", **extra}


class _Base(unittest.TestCase):
    def setUp(self):
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.DELIVERED_PATH, {})
        atomic_write_json(sync.PENDING_PATH, {})
        atomic_write_json(DIGEST_STORE_PATH, {})
        self.quiet = contextlib.ExitStack()
        self.quiet.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.quiet.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.quiet.enter_context(patch.object(sync, "notion_headers", return_value={}))
        self.sleep = self.quiet.enter_context(patch.object(sync.time, "sleep"))
        self.addCleanup(self.quiet.close)
        atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, {})
        if not isinstance(self, AppliedCompanyTests):
            # Its own request; these tests count the page-create POSTs only
            self.quiet.enter_context(patch.object(sync, "harvest_applied_companies", return_value=0))
        self.quiet.enter_context(patch.object(sync, "harvest_not_a_match", return_value=0))  # see NotAMatchTests


class NotionSyncTests(_Base):
    def test_rate_limited_post_is_retried_after_the_advertised_wait(self):
        with patch.object(sync.session, "post", side_effect=[_Res(429, {"Retry-After": "2"}), _Res(200)]) as post:
            urls = sync.sync_jobs_to_notion([match(1)], database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1"])
        self.assertEqual(post.call_count, 2)
        self.assertIn(2.0, [c.args[0] for c in self.sleep.call_args_list])
        self.assertIn("429", self.err.getvalue())

    def test_persistent_rate_limit_gives_up_without_blocklisting(self):
        with patch.object(sync.session, "post", return_value=_Res(429, {"Retry-After": "3600"})) as post, \
                self.assertRaisesRegex(OutputFailed, "HTTP 429"):
            sync.sync_jobs_to_notion([match(1)], database_id="db", min_score=80)
        self.assertEqual(post.call_count, sync.RATE_LIMIT_RETRIES + 1)
        self.assertEqual(blocklist.load_blocklist(), set())  # retried on the next run
        waits = [c.args[0] for c in self.sleep.call_args_list if c.args[0] != sync.SYNC_DELAY_SECONDS]
        self.assertEqual(waits, [sync.RATE_LIMIT_MAX_WAIT] * sync.RATE_LIMIT_RETRIES)  # not the hour Notion asked for

    def test_server_errors_are_not_retried(self):
        with patch.object(sync.session, "post", return_value=_Res(500)) as post, self.assertRaises(OutputFailed):
            sync.sync_jobs_to_notion([match(1)], database_id="db", min_score=80)
        self.assertEqual(post.call_count, 1)  # a 5xx may have created the page; repeating could duplicate it

    def test_each_page_is_blocklisted_as_soon_as_it_is_created(self):
        seen = []

        def post(*args, **kwargs):
            seen.append(set(blocklist.load_blocklist()))
            if len(seen) == 3:
                raise KeyboardInterrupt  # the run dies while creating the third page
            return _Res(200)

        with patch.object(sync.session, "post", side_effect=post), self.assertRaises(KeyboardInterrupt):
            sync.sync_jobs_to_notion([match(1), match(2), match(3)], database_id="db", min_score=80)
        self.assertEqual(seen[1], {"https://example.com/jobs/1"})
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/1", "https://example.com/jobs/2"})
        self.assertEqual(len(blocklist.load_role_blocklist()), 2)

    def test_failed_ai_review_is_never_synced_or_exported(self):
        held = match(1, score=95, review_failed=True)
        with patch.object(sync.session, "post", return_value=_Res(200)) as post:
            urls = sync.sync_jobs_to_notion([held, match(2)], database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/2"])
        self.assertEqual(post.call_count, 1)
        self.assertNotIn("https://example.com/jobs/1", blocklist.load_blocklist())  # so it is retried
        self.assertEqual(blocklist.select_new_matches([held], 80, verbose=False), [])


class OptionalPropertyTests(_Base):
    MISSING = ('{"object":"error","status":400,"code":"validation_error",'
               '"message":"Originally Posted is not a property that exists."}')

    def test_a_database_without_the_optional_column_still_syncs(self):
        # Every match carries "posted", so every page used to fail with 400 on such a database,
        # though the docs and --check call the column optional
        sent = []

        def post(url, json=None, **kwargs):
            sent.append(json["properties"])
            return _Res(400, text=self.MISSING) if "Originally Posted" in json["properties"] else _Res(200)

        jobs = [match(1, posted="2026-12-01"), match(2, posted="2026-12-02")]
        with patch.object(sync.session, "post", side_effect=post):
            urls = sync.sync_jobs_to_notion(jobs, database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1", "https://example.com/jobs/2"])
        self.assertEqual(len(sent), 3)  # one refused try, then the column is left out for the rest of the run
        self.assertNotIn("Originally Posted", sent[2])
        self.assertIn("Originally Posted", self.err.getvalue())

    def test_other_bad_payloads_are_not_retried(self):
        with patch.object(sync.session, "post", return_value=_Res(400, text='{"message":"Link is not a url"}')) as post, \
                self.assertRaisesRegex(OutputFailed, "HTTP 400"):
            sync.sync_jobs_to_notion([match(1, posted="2026-12-01")], database_id="db", min_score=80)
        self.assertEqual(post.call_count, 1)

    def test_the_optional_column_is_sent_when_the_database_has_it(self):
        props = sync._build_notion_payload(match(1, posted="2026-12-01T10:00:00"), "db")["properties"]
        self.assertEqual(props["Originally Posted"], {"date": {"start": "2026-12-01"}})


class DatabaseSchemaTests(unittest.TestCase):
    """The schema notion-setup creates must accept everything the sync writes and reads."""

    def test_every_written_property_is_in_the_schema_with_its_type(self):
        written = sync._build_notion_payload(match(1, posted="2026-12-01"), "db")["properties"]
        self.assertEqual(set(written), set(sync.NOTION_PROPERTIES) | set(sync.OPTIONAL_NOTION_PROPERTIES))
        schema = sync.database_schema()
        self.assertEqual({name: list(schema[name]) for name in written},
                         {name: list(value) for name, value in written.items()})

    def test_the_columns_the_person_fills_in_are_included_and_nothing_else(self):
        schema = sync.database_schema()
        self.assertEqual({name: schema.pop(name) for name in sync.READ_PROPERTIES},
                         {"Applied": {"checkbox": {}}, "Not a Match": {"checkbox": {}}, "Mismatch Reason": {"rich_text": {}}})
        self.assertEqual(set(schema), set(sync.NOTION_PROPERTIES) | set(sync.OPTIONAL_NOTION_PROPERTIES))
        self.assertEqual([name for name, spec in schema.items() if "title" in spec], ["Company & Stage"])


class SummaryBlockTests(_Base):
    RESULTS = {"top_matches": [match(1)], "total_evaluated": 1}

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = os.path.join(tmp.name, "config.json")
        atomic_write_json(self.config, {"notion": {"summary_block_id": "old-block"}})
        for target, value in ((sync, "CONFIG_PATH"), (sync, "RUN_HISTORY_PATH")):
            self.quiet.enter_context(patch.object(target, value, self.config if value == "CONFIG_PATH"
                                                  else os.path.join(tmp.name, "history.json")))
        self.quiet.enter_context(patch.object(sync, "DEFAULT_DB_ID", "db"))
        self.quiet.enter_context(patch.object(sync, "_database_parent_page", return_value="parent-page"))

    def run_summary(self, patch_reply):
        created = _Res(200, payload={"results": [{"id": "new-block"}]})

        def patched(url, **kwargs):
            if url.endswith("/children"):
                return created
            if isinstance(patch_reply, Exception):
                raise patch_reply
            return patch_reply

        with patch.object(sync.session, "patch", side_effect=patched) as call:
            block = sync.log_run_summary_to_notion(self.RESULTS, [], min_score=80, history=[])
        return block, [c.args[0] for c in call.call_args_list]

    def test_an_existing_block_is_updated_in_place(self):
        block, urls = self.run_summary(_Res(200))
        self.assertEqual((block, len(urls)), ("old-block", 1))

    def test_a_deleted_or_archived_block_is_recreated_and_remembered(self):
        for reply in (_Res(404), _Res(400, text="Can't edit block that is archived.")):
            with self.subTest(status=reply.status_code):
                atomic_write_json(self.config, {"notion": {"summary_block_id": "old-block"}})
                block, urls = self.run_summary(reply)
                self.assertEqual(block, "new-block")
                self.assertTrue(urls[-1].endswith("/blocks/parent-page/children"))
                self.assertEqual(load_json(self.config)["notion"]["summary_block_id"], "new-block")

    def test_a_transient_failure_does_not_create_a_duplicate_block(self):
        # A 502 or a timeout used to add a second Callout and repoint config at it, leaving the old one stale
        for reply in (_Res(502), _Res(429), sync.requests.Timeout("slow")):
            with self.subTest(reply=reply):
                block, urls = self.run_summary(reply)
                self.assertIsNone(block)
                self.assertEqual(len(urls), 1)
                self.assertEqual(load_json(self.config)["notion"]["summary_block_id"], "old-block")

    def test_a_refused_integration_is_a_failed_output(self):
        # Unlike a 502, a revoked token fails the same way on every run until someone fixes it
        with self.assertRaisesRegex(OutputFailed, "update the run summary.*check NOTION_TOKEN"):
            self.run_summary(_Res(401))

    def test_a_refusal_before_the_first_block_exists_is_a_failed_output_too(self):
        atomic_write_json(self.config, {"notion": {"summary_page_id": "page"}})
        with patch.object(sync.session, "patch", return_value=_Res(404)), \
                self.assertRaisesRegex(OutputFailed, "create the run summary.*shared with the integration"):
            sync.log_run_summary_to_notion(self.RESULTS, [], min_score=80, history=[])


class ParentPageTests(unittest.TestCase):
    def test_a_refused_database_is_a_failure_and_one_outside_a_page_is_not(self):
        with patch.object(sync.session, "get", return_value=_Res(401)), self.assertRaises(OutputFailed):
            sync._database_parent_page("db", {})
        top_level = _Res(200, payload={"parent": {"type": "workspace", "workspace": True}})
        with patch.object(sync.session, "get", return_value=top_level):
            self.assertIsNone(sync._database_parent_page("db", {}))


class SyncErrorTests(_Base):
    def test_a_rejected_token_is_a_failed_output(self):
        # It used to return [], so the run ended "Successfully synced 0" with exit code 0
        with patch.object(sync.session, "post", return_value=_Res(401, text="API token is invalid.")), \
                self.assertRaisesRegex(OutputFailed, r"none of the 2 role\(s\).*HTTP 401, check NOTION_TOKEN"):
            sync.sync_jobs_to_notion([match(1), match(2)], database_id="db", min_score=80)
        self.assertEqual(blocklist.load_blocklist(), set())

    def test_a_failed_page_is_reported_and_the_rest_still_sync(self):
        replies = [sync.requests.Timeout("slow"), sync.requests.ConnectionError("reset"), _Res(503, text="busy"),
                   _Res(200)]
        jobs = [match(n) for n in range(1, 5)]
        with patch.object(sync.session, "post", side_effect=replies):
            urls = sync.sync_jobs_to_notion(jobs, database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/4"])
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/4"})  # the rest retry next run
        err = self.err.getvalue()
        for text in ("Timeout syncing", "Request error", "(503): busy"):
            self.assertIn(text, err)

    def test_no_database_id_skips_the_sync(self):
        with patch.object(sync.session, "post") as post:
            self.assertEqual(sync.sync_jobs_to_notion([match(1)], database_id="", min_score=80), [])
        post.assert_not_called()


class PendingPageTests(_Base):
    """A page Notion may have created without confirming it is looked up by Link, never blindly created again."""

    URL = "https://example.com/jobs/1"

    def sync(self, jobs, replies, **kwargs):
        """Run one sync against `replies` (in order); returns (synced URLs, [(endpoint, body), ...]), with no URLs
        when the sync reports that Notion confirmed none of the jobs."""
        with patch.object(sync.session, "post", side_effect=list(replies)) as post:
            try:
                urls = sync.sync_jobs_to_notion(jobs, database_id="db", min_score=80, **kwargs)
            except OutputFailed:
                urls = []
        return urls, [(c.args[0].removeprefix(sync.NOTION_API), c.kwargs["json"]) for c in post.call_args_list]

    def test_a_timeout_leaves_the_job_pending_and_not_blocklisted(self):
        urls, _ = self.sync([match(1), match(2)], [sync.requests.ReadTimeout("slow"), _Res(200)])
        self.assertEqual(urls, ["https://example.com/jobs/2"])
        self.assertEqual(set(load_json(sync.PENDING_PATH)), {self.URL})
        self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/2"})

    def test_the_link_lookup_tells_found_from_missing_from_unknown(self):
        class _Garbled(_Res):
            def json(self):
                raise ValueError("not JSON")

        cases = [(_Res(200, payload={"results": [{"id": "page"}]}), True), (_Res(200, payload={"results": []}), False),
                 (_Res(200, payload={"object": "error"}), None), (_Res(200, payload=["odd"]), None),
                 (_Garbled(200), None), (_Res(400), None), (_Res(502), None),
                 (sync.requests.ReadTimeout("slow"), None)]
        for reply, expected in cases:
            with self.subTest(reply=reply, expected=expected):
                with patch.object(sync.session, "post", side_effect=[reply]) as post:
                    self.assertIs(sync._find_page_by_link("https://x.test/1?a=b", "db", {}), expected)
                self.assertTrue(post.call_args.args[0].endswith("/databases/db/query"))
                self.assertEqual(post.call_args.kwargs["json"]["filter"],
                                 {"property": "Link", "url": {"equals": "https://x.test/1?a=b"}})

    def test_a_rate_limited_lookup_waits_and_tries_again(self):
        replies = [_Res(429, {"Retry-After": "2"}), _Res(200, payload={"results": []})]
        with patch.object(sync.session, "post", side_effect=replies):
            self.assertIs(sync._find_page_by_link(self.URL, "db", {}), False)
        self.sleep.assert_called_once_with(2.0)

    QUERY, PAGES = "/databases/db/query", "/pages"
    FOUND, MISSING = _Res(200, payload={"results": [{"id": "page"}]}), _Res(200, payload={"results": []})

    def time_out(self, job):
        self.sync([job], [sync.requests.ReadTimeout("slow")])

    def test_a_page_that_turns_out_to_exist_is_blocklisted_and_never_created_again(self):
        self.time_out(match(1))
        urls, sent = self.sync([match(1)], [self.FOUND])
        self.assertEqual([path for path, _ in sent], [self.QUERY])
        self.assertEqual(sent[0][1]["filter"]["url"], {"equals": self.URL})
        self.assertEqual(urls, [self.URL])  # it is in Notion now, so the digest and summary count it
        self.assertEqual(blocklist.load_blocklist(), {self.URL})
        self.assertEqual(sync.load_pending(), {})
        self.assertEqual(self.sync([match(1)], []), ([], []))  # the next sync asks Notion nothing

    def test_a_page_that_was_never_created_is_created_once(self):
        self.time_out(match(1))
        urls, sent = self.sync([match(1)], [self.MISSING, _Res(200)])
        self.assertEqual([path for path, _ in sent], [self.QUERY, self.PAGES])
        self.assertEqual((urls, blocklist.load_blocklist()), ([self.URL], {self.URL}))
        self.assertEqual(sync.load_pending(), {})

    def test_a_second_timeout_makes_the_job_pending_again(self):
        self.time_out(match(1))
        self.sync([match(1)], [self.MISSING, sync.requests.ReadTimeout("slow")])
        self.assertEqual(set(sync.load_pending()), {self.URL})

    def test_a_failed_lookup_leaves_the_job_pending_and_the_rest_still_sync(self):
        self.time_out(match(1))
        before = sync.load_pending()
        for reply in (_Res(502), sync.requests.ConnectionError("down")):
            with self.subTest(reply=reply):
                atomic_write_json(blocklist.BLOCKLIST_PATH, [])
                atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
                urls, sent = self.sync([match(1), match(2)], [reply, _Res(200)])
                self.assertEqual([path for path, _ in sent], [self.QUERY, self.PAGES])
                self.assertEqual(urls, ["https://example.com/jobs/2"])
                self.assertNotIn(self.URL, blocklist.load_blocklist())
                self.assertEqual(sync.load_pending(), before)  # its age is not reset, so it still expires

    def test_a_repost_under_another_url_is_looked_up_by_the_link_that_was_sent(self):
        # A direct employer link can replace the board's between runs; the page would carry the old one
        self.time_out(match(1))
        repost = match(1, url="https://example.com/direct/1")
        _, sent = self.sync([repost], [self.FOUND])
        self.assertEqual([(path, body["filter"]["url"]["equals"]) for path, body in sent], [(self.QUERY, self.URL)])
        self.assertEqual(self.sync([repost], []), ([], []))

    def test_held_back_roles_on_the_unconfirmed_page_are_blocklisted_with_it(self):
        extra = {"title": "Other", "score": 85, "url": "https://example.com/jobs/9", "keys": ["company1|other"]}
        self.time_out(match(1, also_open=[extra]))
        self.sync([match(1)], [self.FOUND])
        self.assertEqual(blocklist.load_blocklist(), {self.URL, extra["url"]})
        self.assertIn("company1|other", blocklist.load_role_blocklist())

    def test_with_another_output_on_a_found_page_counts_as_notions_delivery(self):
        self.time_out(match(1))
        self.sync([match(1)], [self.FOUND], active_sinks=("notion", "txt"))
        self.assertEqual(blocklist.load_blocklist(), set())  # the .txt export has yet to write it
        self.assertEqual(blocklist.load_delivered()[self.URL]["sinks"], ["notion"])

    def test_an_expired_or_malformed_entry_is_dropped_and_the_page_created_without_a_lookup(self):
        now = sync.datetime.now(sync.UTC)
        old = (now - sync.timedelta(days=sync.PENDING_MAX_DAYS, minutes=1)).isoformat()
        for entry in ({"since": old, "job": match(1)}, {"since": "soon", "job": match(1)},
                      {"since": now.replace(tzinfo=None).isoformat(), "job": match(1)},
                      {"since": now.isoformat(), "job": {}}, {"since": now.isoformat()}, {}, "odd"):
            with self.subTest(entry=entry):
                atomic_write_json(blocklist.BLOCKLIST_PATH, [])
                atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
                atomic_write_json(sync.PENDING_PATH, {self.URL: entry})
                _, sent = self.sync([match(1)], [_Res(200)])
                self.assertEqual([path for path, _ in sent], [self.PAGES])
                self.assertEqual(sync.load_pending(), {})

    def test_an_entry_inside_the_limit_is_still_looked_up(self):
        since = sync.datetime.now(sync.UTC) - sync.timedelta(days=sync.PENDING_MAX_DAYS - 1)
        atomic_write_json(sync.PENDING_PATH, {self.URL: {"since": since.isoformat(), "job": match(1)}})
        _, sent = self.sync([match(1)], [self.FOUND])
        self.assertEqual([path for path, _ in sent], [self.QUERY])

    def test_every_unconfirmed_outcome_is_looked_up_before_another_create(self):
        errors = sync.requests.exceptions
        for reply in (_Res(500), _Res(502), _Res(503), _Res(504), errors.ConnectionError("reset"),
                      errors.ChunkedEncodingError("cut off mid-reply")):
            with self.subTest(reply=getattr(reply, "status_code", reply)):
                atomic_write_json(sync.PENDING_PATH, {})
                atomic_write_json(blocklist.BLOCKLIST_PATH, [])
                atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
                self.sync([match(1)], [reply])
                self.assertEqual(set(sync.load_pending()), {self.URL})
                self.assertEqual(blocklist.load_blocklist(), set())
                _, sent = self.sync([match(1)], [self.FOUND])
                self.assertEqual([path for path, _ in sent], [self.QUERY])

    def test_a_refused_page_is_not_pending(self):
        # Notion answered, so no page exists: the next run creates it without a lookup
        for status in (400, 401, 404, 409, 429):
            with self.subTest(status=status):
                with patch.object(sync.session, "post", return_value=_Res(status)), self.assertRaises(OutputFailed):
                    sync.sync_jobs_to_notion([match(1)], database_id="db", min_score=80)
                self.assertEqual(sync.load_pending(), {})

    def test_an_error_on_the_retry_without_the_optional_column_is_pending_too(self):
        refused = _Res(400, text=OptionalPropertyTests.MISSING)
        self.sync([match(1, posted="2026-12-01")], [refused, _Res(502)])
        self.assertEqual(set(sync.load_pending()), {self.URL})


class NotAMatchTests(unittest.TestCase):
    """Rows ticked "Not a Match" and their reasons are saved before the person deletes them."""

    def setUp(self):
        atomic_write_json(passed_over.PASSED_OVER_PATH, {})
        self.addCleanup(atomic_write_json, passed_over.PASSED_OVER_PATH, {})

    @staticmethod
    def row(n, reason="", match="75%"):
        def text(value, kind="rich_text"):
            return {"type": kind, kind: [{"plain_text": value}] if value else []}
        return {"id": f"p{n}", "properties": {
            "Company & Stage": text(f"Company {n}", "title"), "Role Title & Compensation": text("Frontend Engineer"),
            "Match %": text(match), "Link": {"url": f"https://example.com/jobs/{n}"}, "Mismatch Reason": text(reason),
            "Date Posted": {"date": {"start": "2026-12-10"}}}}

    def harvest(self, *replies):
        with patch.object(sync.session, "post", side_effect=replies) as post:
            return sync.harvest_not_a_match("db", {}), post

    def test_ticked_rows_are_saved_once_with_what_the_row_said(self):
        reply = _Res(200, payload={"results": [self.row(1, "Asks for Go"), self.row(2, match="92% (by hand)")]})
        saved, post = self.harvest(reply)
        self.assertEqual(saved, 2)
        self.assertEqual(post.call_args.kwargs["json"]["filter"], {"property": "Not a Match", "checkbox": {"equals": True}})
        first, second = passed_over.load().values()
        self.assertEqual({k: v for k, v in first.items() if k != "on"},
                         {"company": "Company 1", "title": "Frontend Engineer", "url": "https://example.com/jobs/1",
                          "score": 75, "reason": "Asks for Go", "found": "2026-12-10"})
        self.assertEqual((second["score"], second["reason"]), (92, ""))
        self.assertEqual(self.harvest(reply)[0], 0)

    def test_a_reason_added_or_changed_later_is_picked_up_and_never_lost(self):
        for reason, changed, kept in (("", 1, ""), ("Too senior", 1, "Too senior"), ("Hybrid", 1, "Hybrid"), ("", 0, "Hybrid")):
            with self.subTest(reason=reason):
                self.assertEqual(self.harvest(_Res(200, payload={"results": [self.row(1, reason)]}))[0], changed)
                self.assertEqual(passed_over.load()["https://example.com/jobs/1"]["reason"], kept)
        self.assertEqual(self.harvest(_Res(200, payload={"results": []}))[0], 0)
        self.assertEqual(passed_over.load()["https://example.com/jobs/1"]["reason"], "Hybrid")  # the row was deleted

    def test_a_database_without_the_columns_saves_nothing_and_says_nothing(self):
        with self.assertNoLogs(sync.log, "WARNING"):
            self.assertEqual(self.harvest(_Res(400))[0], 0)
        bare = {"id": "p1", "properties": {"Company & Stage": {"title": [{"plain_text": "Acme"}]}}}
        self.assertEqual(self.harvest(_Res(200, payload={"results": [bare]}))[0], 1)  # a tick, but no other column

    def test_a_problem_never_costs_the_sync(self):
        first = _Res(200, payload={"results": [self.row(1)], "has_more": True, "next_cursor": "c2"})
        with self.assertLogs(sync.log, "WARNING"):
            self.assertEqual(self.harvest(first, sync.requests.ConnectionError("down"))[0], 1)
        with open(passed_over.PASSED_OVER_PATH, "w", encoding="utf-8") as f:
            f.write("{cut short")
        with self.assertLogs(sync.log, "WARNING"):
            self.assertEqual(self.harvest(_Res(200, payload={"results": [self.row(2)]}))[0], 0)

    def test_every_sync_reads_them_even_with_nothing_to_send(self):
        with patch.object(sync, "notion_headers", return_value={}), contextlib.redirect_stdout(io.StringIO()) as out, \
                patch.object(sync.session, "post", side_effect=[_Res(200), _Res(200, payload={"results": [self.row(1)]})]):
            sync.sync_jobs_to_notion([], database_id="db", min_score=80)
        self.assertIn("Saved 1 Not a Match row(s)", out.getvalue())


class HarvestErrorTests(unittest.TestCase):
    def test_unreachable_or_garbled_replies_record_nothing(self):
        class _Garbled(_Res):
            def json(self):
                raise ValueError("not JSON")

        for reply in (sync.requests.ConnectionError("down"), _Garbled(200)):
            with self.subTest(reply=type(reply).__name__), \
                    patch.object(sync.session, "post", side_effect=[reply]), \
                    patch.object(sync, "record_applied_companies") as record:
                self.assertEqual(sync.harvest_applied_companies("db", {}), 0)
                record.assert_not_called()


class SummaryContentTests(unittest.TestCase):
    def test_every_section_appears_and_stays_inside_notions_limits(self):
        results = {
            "top_matches": [match(n, reason="APPLY: " + "fits " * 40) for n in range(1, 8)],
            "manual_reviews": [{"company": "Scrape Co", "title": "Frontend", "url": "https://s.test/1",
                                "reason": "Failed scrape / missing description"}],
            "ai_skipped": [{"company": f"Skip {n}", "title": "Frontend", "verdict": "skip",
                            "reason": "SKIP: backend"} for n in range(6)],
            "location_filtered": [{}, {}],
            "total_evaluated": 40,
            "source_health": {"line": "Sources: Indeed 10", "warnings": ["Glassdoor returned 0 rows"]},
        }
        history = [{"time": f"2026-12-0{n} 13:10", "summary": f"run {n}"} for n in range(1, 7)]
        segments = sync._build_summary_rich_text(results, ["https://example.com/jobs/1"], min_score=80,
                                                 history=history)
        text = "".join(seg["text"]["content"] for seg in segments)
        for expected in ("Evaluated: 40", "Manual Reviews Required (1", "Scrape Co", "showing 5 of 7",
                         "Filtered by AI Review (6)", "...and 2 more", "Glassdoor returned 0 rows",
                         "Recent Runs", "run 6"):
            self.assertIn(expected, text)
        self.assertNotIn("run 2", text)  # only the last 4 runs
        self.assertLessEqual(len(segments), 100)  # Notion's cap on rich-text segments per block
        self.assertTrue(all(len(seg["text"]["content"]) <= sync.RICH_TEXT_MAX for seg in segments))
        linked = [seg for seg in segments if seg["text"].get("link")]
        self.assertTrue(linked and all(seg["text"]["link"]["url"].startswith("http") for seg in linked))


class RememberSummaryBlockTests(unittest.TestCase):
    def test_an_unreadable_config_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w") as f:
                f.write('{"notion": {"database_id": "db",}')  # a typo the person is mid-way through fixing
            with patch.object(sync, "CONFIG_PATH", path), contextlib.redirect_stderr(io.StringIO()) as err:
                sync._remember_summary_block("new-block")
            with open(path) as f:
                self.assertEqual(f.read(), '{"notion": {"database_id": "db",}')
            self.assertIn("unreadable", err.getvalue())

    def test_the_block_id_is_added_without_losing_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            atomic_write_json(path, {"notion": {"database_id": "db"}, "sources": {"lookback_days": 5}})
            with patch.object(sync, "CONFIG_PATH", path):
                sync._remember_summary_block("new-block")
            self.assertEqual(load_json(path), {"notion": {"database_id": "db", "summary_block_id": "new-block"},
                                               "sources": {"lookback_days": 5}})


class _Query:
    """A database-query reply: Notion rows whose Applied checkbox is ticked."""
    def __init__(self, status_code, companies=(), has_more=False, next_cursor=None):
        self.status_code, self.headers, self.text = status_code, {}, ""
        self._data = {"results": [{"properties": {"Company & Stage": {"title": [{"plain_text": c}]}}}
                                  for c in companies],
                      "has_more": has_more, "next_cursor": next_cursor}

    def json(self):
        return self._data


class AppliedCompanyTests(_Base):
    """A new role at a company already applied to is tagged on its Notion row, not dropped."""

    def why(self, job):
        return sync._build_notion_payload(job, "db")["properties"]["Why It Matches"]["rich_text"][0]["text"]["content"]

    def test_ticked_applied_rows_are_recorded_and_tag_a_later_role(self):
        replies = [_Query(200, ["Vandelay"], has_more=True, next_cursor="c2"), _Query(200, ["Initrode"]),
                   _Res(200), _Res(200)]
        payloads = []

        def post(url, **kwargs):
            payloads.append((url, kwargs["json"]))
            return replies.pop(0)

        jobs = [role("Vandelay Network, Inc.", "Senior Software Engineer", 92, 1), role("Acme", "Frontend Engineer", 90, 2)]
        with patch.object(sync.session, "post", side_effect=post):
            urls = sync.sync_jobs_to_notion(jobs, database_id="db", min_score=80)
        self.assertEqual(len(urls), 2)
        query_url, query = payloads[0]
        self.assertTrue(query_url.endswith("/databases/db/query"))
        self.assertEqual(query["filter"], {"property": "Applied", "checkbox": {"equals": True}})
        self.assertEqual(payloads[1][1]["start_cursor"], "c2")
        whys = [p[1]["properties"]["Why It Matches"]["rich_text"][0]["text"]["content"] for p in payloads[2:]]
        self.assertTrue(whys[0].startswith(blocklist.APPLIED_NOTE), whys[0])
        self.assertNotIn(blocklist.APPLIED_NOTE, whys[1])
        # Remembered after the Notion row is deleted
        self.assertEqual(set(load_json(blocklist.APPLIED_COMPANIES_PATH)), {"vandelay", "initrode"})

    def test_ticks_are_read_even_with_nothing_to_sync(self):
        with patch.object(sync.session, "post", side_effect=[_Query(200, ["Acme"])]):
            self.assertEqual(sync.sync_jobs_to_notion([], database_id="db", min_score=80), [])
        self.assertEqual(set(load_json(blocklist.APPLIED_COMPANIES_PATH)), {"acme"})

    def test_a_failed_page_keeps_the_ticks_already_read(self):
        for failure in (_Res(502), sync.requests.ConnectionError("down")):
            with self.subTest(failure=failure):
                atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, {})
                pages = [_Query(200, ["Acme"], has_more=True, next_cursor="c2"), failure]
                with patch.object(sync.session, "post", side_effect=pages):
                    self.assertEqual(sync.harvest_applied_companies("db", {}), 1)

    def test_a_database_without_the_checkbox_still_syncs(self):
        with patch.object(sync.session, "post", side_effect=[_Res(400), _Res(200)]) as post:
            urls = sync.sync_jobs_to_notion([match(1)], database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/1"])
        self.assertEqual(post.call_count, 2)

    def test_stored_companies_are_rekeyed_from_their_names(self):
        stored = {"ycw24": "Beacons (YC W24)", "initrode": "Initrode"}  # the first key predates bracketed notes being ignored
        atomic_write_json(blocklist.APPLIED_COMPANIES_PATH, stored)
        self.assertEqual(blocklist.load_applied_companies(), {"beacons": "Beacons (YC W24)", "initrode": "Initrode"})
        self.assertEqual(blocklist.record_applied_companies(["Beacons"]), 0)
        self.assertEqual(blocklist.forget_applied_companies(["Beacons (YC W24)"]), 1)
        self.assertEqual(blocklist.load_applied_companies(), {"initrode": "Initrode"})

    def test_config_list_tags_and_short_keys_match_exactly(self):
        with patch.dict(blocklist.CFG["companies"], {"applied_companies": ["Box", "Hooli", "North"]}):
            applied = blocklist.load_applied_companies()
        self.assertEqual(blocklist.applied_company({"company": "Hooli, Inc."}, applied), "Hooli")
        self.assertEqual(blocklist.applied_company({"company": "Boxed"}, applied), "")
        self.assertEqual(blocklist.applied_company({"company": "Northwind Traders"}, applied), "")
        self.assertEqual(blocklist.applied_company({"company": "Box"}, applied), "Box")
        self.assertTrue(self.why(match(1, applied_company="Hooli")).startswith(blocklist.APPLIED_NOTE))

    def test_company_match_levels(self):
        def level(company, *known):
            return blocklist.company_match(company, {blocklist.company_key(n): n for n in known})
        self.assertEqual(level("Hooli, Inc.", "Hooli"), ("hooli", "exact"))
        self.assertEqual(level("Hooli Uxr", "Hooli"), ("hooli", "possible"))
        self.assertEqual(level("Hooli", "Hooli UXR"), ("hooliuxr", "possible"))
        self.assertEqual(level("Vandelay Network, Inc.", "Vandelay"), ("vandelay", "possible"))
        # A short name matches whole words only, from the first word
        for company, known in (("Northwind Traders", "North"), ("Boxed", "Box"), ("Big Hooli", "Hooli"),
                               ("Lowe's", "Lowe"), ("Go Daddy", "Go"), ("", "Hooli"), (None, "Hooli")):
            self.assertEqual(level(company, known), ("", ""), (company, known))
        # An exact match wins over a possible one, then the longest name does
        self.assertEqual(level("Hooli Uxr", "Hooli", "Hooli UXR"), ("hooliuxr", "exact"))
        self.assertEqual(level("Blue River Health", "Blue", "Blue River"), ("blueriver", "possible"))

    def test_a_possible_match_is_tagged_with_the_name_it_matched(self):
        self.assertEqual(blocklist.applied_company({"company": "Hooli Uxr"}, {"hooli": "Hooli"}), "Hooli")
        possible = self.why({**match(1, applied_company="Hooli"), "company": "Hooli Uxr"})
        self.assertTrue(possible.startswith(f"{blocklist.APPLIED_NOTE} (possible match: Hooli) "), possible)
        self.assertNotIn("possible match", self.why({**match(1, applied_company="Hooli"), "company": "Hooli, Inc."}))


def role(company, title, score, n):
    return {"company": company, "title": title, "score": score, "url": f"https://example.com/jobs/{n}",
            "location": "Remote", "reason": "APPLY: fits"}


class PerCompanyCapTests(_Base):
    """companies.max_roles_per_run: one company's batch of roles becomes one row that names the rest."""

    BATCH = [role("Umbrella Health", "Frontend Engineer, Sites", 92, 1), role("Globex", "Frontend Engineer", 90, 2),
             role("Umbrella Health, Inc.", "Senior Frontend Engineer, EMR", 100, 3),
             role("Umbrella Health", "Product Engineer, Merchant", 83, 4)]

    def select(self, cap):
        return blocklist.select_new_matches(self.BATCH, 80, verbose=False, max_per_company=cap)

    def test_keeps_the_top_role_per_company_and_lists_the_rest_on_it(self):
        out = self.select(1)
        self.assertEqual([j["url"][-1] for j in out], ["2", "3"])  # input order kept
        self.assertEqual([(e["title"], e["score"]) for e in out[1]["also_open"]],
                         [("Frontend Engineer, Sites", 92), ("Product Engineer, Merchant", 83)])
        self.assertNotIn("also_open", self.BATCH[2])  # the input job is not changed

    def test_cap_of_two_keeps_two_and_zero_keeps_all(self):
        self.assertEqual([j["score"] for j in self.select(2)], [92, 90, 100])
        self.assertEqual(self.select(0), self.BATCH)

    def test_held_back_roles_are_blocklisted_with_the_synced_one(self):
        with patch.object(sync.session, "post", return_value=_Res(200)) as post, \
                patch.object(blocklist, "MAX_ROLES_PER_RUN", 1):
            urls = sync.sync_jobs_to_notion(self.BATCH, database_id="db", min_score=80)
        self.assertEqual(urls, ["https://example.com/jobs/2", "https://example.com/jobs/3"])
        self.assertEqual(post.call_count, 2)
        why = post.call_args_list[1].kwargs["json"]["properties"]["Why It Matches"]["rich_text"][0]["text"]["content"]
        self.assertEqual(why, "APPLY: fits Also open at this company: Frontend Engineer, Sites (92%); "
                              "Product Engineer, Merchant (83%)")
        self.assertEqual(len(blocklist.load_blocklist()), 4)
        self.assertEqual(blocklist.select_new_matches(self.BATCH, 80, verbose=False), [])  # none trickle in later

    def test_failed_sync_leaves_the_held_back_roles_open(self):
        with patch.object(sync.session, "post", return_value=_Res(500)), \
                patch.object(blocklist, "MAX_ROLES_PER_RUN", 1), self.assertRaises(OutputFailed):
            sync.sync_jobs_to_notion(self.BATCH, database_id="db", min_score=80)
        self.assertEqual(blocklist.load_blocklist(), set())

    def test_long_list_is_cut_to_notions_limit(self):
        job = dict(match(1), also_open=[{"title": "x" * 300, "score": 90, "url": "u", "keys": []}] * 10)
        why = sync._build_notion_payload(job, "db")["properties"]["Why It Matches"]["rich_text"][0]["text"]["content"]
        self.assertEqual(len(why), sync.RICH_TEXT_MAX)


class SummaryLabelTests(_Base):
    MATCHES = [match(1, 92), match(2, 75, third_party=True), match(3, 67), match(4, 95, review_failed=True)]

    def test_tally_separates_threshold_matches_from_open_ones(self):
        self.assertEqual(sync.match_tally(self.MATCHES, 80), {"at_threshold": 1, "held": 1, "third_party": 1})

    def test_callout_does_not_call_every_open_match_qualified(self):
        text = "".join(seg["text"]["content"] for seg in sync._build_summary_rich_text(
            {"top_matches": self.MATCHES, "total_evaluated": 100}, [], min_score=80))
        self.assertIn("Open matches: 4", text)
        self.assertIn("At 80%+: 1", text)
        self.assertIn("Held (AI review failed): 1", text)
        self.assertNotIn("Qualified", text)

    def test_run_history_is_saved_and_trimmed(self):
        old = [{"time": f"2026-01-01 00:{i:02d}", "summary": f"run {i}"} for i in range(sync.RUN_HISTORY_KEEP)]
        atomic_write_json(sync.RUN_HISTORY_PATH, old)
        previous = sync.record_run({"top_matches": self.MATCHES, "total_evaluated": 100}, [], 80)
        self.assertEqual(previous, old)
        saved = load_json(sync.RUN_HISTORY_PATH, default=[])
        self.assertEqual(len(saved), sync.RUN_HISTORY_KEEP)
        self.assertEqual(saved[0], old[1])  # the oldest run is dropped
        self.assertIn("4 open matches (1 at 80%+), 0 synced", saved[-1]["summary"])

    def notify(self, matches, synced=()):
        with patch.object(run_pipeline, "send_notification") as send:
            run_pipeline.notify_results({"top_matches": matches}, list(synced), [], None, True, min_score=80)
        return send.call_args.args[0], send.call_args.args[1]

    def test_notification_reports_threshold_held_and_third_party_counts(self):
        title, body = self.notify(self.MATCHES)
        self.assertEqual(title, "Job Search: 1 New Match(es) at 80%+")
        self.assertIn("4 open match(es), 1 at 80%+ (0 synced to Notion).", body)
        self.assertIn("1 held back: AI review failed", body)
        self.assertIn("1 from third-party posters", body)
        self.assertIn("(75%) [third-party]", body)

    def test_leftover_run_is_not_announced_as_qualified_matches(self):
        title, _ = self.notify([match(2, 75), match(3, 67)])
        self.assertEqual(title, "Job Search: No New Matches at 80%+ (2 below)")
        title.encode("latin-1")  # HTTP header values must encode

    def test_skipped_ai_review_is_flagged_in_the_notification(self):
        results = {"top_matches": [match(1, 85)]}
        # The real review, with no claude CLI installed
        with patch.object(review, "PROVIDER", "anthropic"), patch.object(ai_cli, "_LLM_CFG", {}), \
                patch("job_search_pipeline.ai.cli.shutil.which", return_value=None):
            run_pipeline.ai_review(results, 55)
        self.assertIn("claude CLI", results["ai_review_skipped"])
        self.assertNotIn("ai_spend", results)
        self.assertEqual(results["top_matches"], [match(1, 85)])  # keyword results pass through untouched
        with patch.object(run_pipeline, "send_notification") as send:
            run_pipeline.notify_results(results, [], [], None, True, min_score=80)
        title, body = send.call_args.args[:2]
        self.assertTrue(title.endswith("(AI review skipped)"))
        self.assertIn("⚠️ " + results["ai_review_skipped"], body)
        self.assertEqual(send.call_args.kwargs["priority"], run_pipeline.PRIORITY_HIGH)

    def test_failed_review_gets_a_visible_reason(self):
        results = {"top_matches": [match(1, 80)]}
        failed = dict(match(1, 80), review_failed=True, reason="Frontend, React")
        with patch.object(run_pipeline, "review_matches", return_value=([failed], [])):
            run_pipeline.ai_review(results, 55)
        self.assertEqual(results["top_matches"][0]["reason"], "[AI review failed, held for retry] Frontend, React")

    def test_notion_sync_step_is_skipped_when_database_id_is_unset(self):
        args = run_pipeline.parse_args(["--skip-fetch", "--skip-scrape", "--no-llm-review", "--no-notify",
                                        "--no-txt-export", "--no-obsidian", "--no-html"])
        out = io.StringIO()
        with patch.object(run_pipeline, "DEFAULT_DB_ID", ""), \
                patch.object(run_pipeline, "evaluate_jobs", return_value={"top_matches": []}), \
                patch.object(run_pipeline, "sync_jobs_to_notion") as sync_fn, \
                contextlib.redirect_stdout(out):
            run_pipeline.run(args)
        sync_fn.assert_not_called()
        self.assertIn("Batch Sync to Notion: skipped (no Notion database_id configured).", out.getvalue())


class NewMatchNotificationTests(_Base):
    """Notifications lead with roles not seen in an earlier run, whichever outputs are on."""

    def notify(self, matches, synced=(), warnings=()):
        health = {"warnings": list(warnings)} if warnings else None
        with patch.object(run_pipeline, "send_notification") as send:
            run_pipeline.notify_results({"top_matches": matches}, list(synced), [], health, False, min_score=80)
        return send.call_args.args[0], send.call_args.args[1], send.call_args.kwargs["priority"]

    def test_only_new_roles_are_counted_and_listed(self):
        matches = [match(1, 92, new=False), match(2, 85), match(3, 70, new=False)]
        title, body, priority = self.notify(matches)
        self.assertEqual(title, "Job Search: 1 New Match(es) at 80%+")
        self.assertIn("1 new since the last run; 2 still open from earlier runs.", body)
        self.assertIn("New Matches:\n• Company 2", body)
        self.assertNotIn("Company 1 —", body)
        self.assertEqual(priority, run_pipeline.PRIORITY_DEFAULT)

    def test_nothing_new_is_said_plainly_and_quietly(self):
        title, body, priority = self.notify([match(1, 92, new=False), match(3, 70, new=False)])
        self.assertEqual(title, "Job Search: No New Matches at 80%+ (1 still open)")
        self.assertIn("Nothing new since the last run.", body)
        self.assertNotIn("Company 1 —", body)
        self.assertEqual(priority, run_pipeline.PRIORITY_LOW)

    def test_a_source_warning_keeps_its_priority_with_nothing_new(self):
        _, _, priority = self.notify([match(1, 92, new=False)], warnings=["feed down"])
        self.assertEqual(priority, run_pipeline.PRIORITY_HIGH)

    def test_runs_without_any_output_mark_repeat_matches_as_seen(self):
        args = run_pipeline.parse_args(["--skip-fetch", "--skip-scrape", "--no-llm-review", "--no-notify",
                                        "--no-html", "--no-notion", "--no-obsidian", "--no-txt-export"])
        seen = []
        for found in ([match(1)], [match(1), match(2)]):
            results = {"top_matches": [dict(j) for j in found]}
            with patch.object(run_pipeline, "evaluate_jobs", return_value=results), \
                    patch.object(run_pipeline, "resolve_direct_links", return_value=0):
                run_pipeline.run(args)
            seen.append({j["url"][-1]: j["new"] for j in results["top_matches"]})
        self.assertEqual(seen, [{"1": True}, {"1": False, "2": True}])

    def test_a_role_sent_on_this_run_counts_as_new(self):
        store = {"top_matches": [match(1)]}
        run_pipeline.track_matches(store, [], [])
        again = {"top_matches": [match(1)]}
        run_pipeline.track_matches(again, ["https://example.com/jobs/1"], [])
        self.assertTrue(again["top_matches"][0]["new"])

    def test_a_repost_of_a_seen_role_is_not_new(self):
        run_pipeline.track_matches({"top_matches": [match(1)]}, [], [])
        repost = {"top_matches": [match(1, url="https://example.com/jobs/1-repost")]}
        run_pipeline.track_matches(repost, [], [])
        self.assertFalse(repost["top_matches"][0]["new"])


class OutputLedgerRunTests(_Base):
    """pipeline.run with the .txt export and Notion both on: each output writes a role once."""

    def run_once(self, txt_path, notion_status, exit_code=0):
        """Run the pipeline on one match and check its exit code; returns how many pages it tried to create."""
        self.results = {"top_matches": [match(1)]}
        args = run_pipeline.parse_args(["--skip-fetch", "--skip-scrape", "--no-llm-review", "--no-notify",
                                        "--no-html", "--no-notion-log", "--no-obsidian", "--min-score", "80",
                                        "--txt-output", txt_path])
        notion = functools.partial(sync.sync_jobs_to_notion, database_id="db")

        def post(url, **kwargs):  # the lookup of a page left unconfirmed by the 503 finds nothing
            return _Res(200, payload={"results": []}) if url.endswith("/query") else _Res(notion_status)

        with patch.object(run_pipeline, "evaluate_jobs", return_value=self.results), \
                patch.object(run_pipeline, "DEFAULT_DB_ID", "db"), \
                patch.object(run_pipeline, "sync_jobs_to_notion", notion), \
                patch.object(run_pipeline, "resolve_direct_links", return_value=0), \
                patch.object(sync.session, "post", side_effect=post) as posts:
            try:
                run_pipeline.run(args)
                code = 0
            except SystemExit as e:
                code = e.code
        self.assertEqual(code, exit_code)
        return sum(c.args[0].endswith("/pages") for c in posts.call_args_list)

    def test_notion_failure_is_retried_without_appending_the_txt_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            txt = os.path.join(tmp, "matches.txt")
            self.assertEqual(self.run_once(txt, 503, exit_code=1), 1)
            [failure] = self.results["output_failures"]
            self.assertIn("HTTP 503", failure)
            self.assertEqual(blocklist.load_blocklist(), set())
            self.assertEqual(self.run_once(txt, 200), 1)  # Notion retries it
            self.assertEqual(blocklist.load_blocklist(), {"https://example.com/jobs/1"})
            self.assertEqual(self.run_once(txt, 200), 0)  # done everywhere
            with open(txt, encoding="utf-8") as f:
                self.assertEqual(f.read().count("Company 1 — Frontend Engineer 1"), 1)
        self.assertEqual(blocklist.load_delivered(), {})


if __name__ == "__main__":
    unittest.main()
