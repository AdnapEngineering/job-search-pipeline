"""The company watchlist: reading boards directly (sources/watchlist.py) and `job-search watch` (commands/watch.py)."""
import contextlib
import io
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.commands import watch
from job_search_pipeline.core import source_history
from job_search_pipeline.core.config import load_json
from job_search_pipeline.sources import filter as stage1
from job_search_pipeline.sources import watchlist as wl

TITLE = "Senior Frontend Engineer"
DESC = "<p>Build the signup flow in React and TypeScript with a small product team, from design to launch, and own it.</p>"
ACME = {"ats": "ashby", "slug": "acme", "name": "Acme"}


def ashby(jid="a1", title=TITLE, location="Remote - US", workplace="Remote", **extra):
    return {"id": jid, "title": title, "location": location, "isRemote": True, "workplaceType": workplace,
            "isListed": True, "jobUrl": f"https://jobs.ashbyhq.com/acme/{jid}",
            "publishedAt": "2026-01-05T10:00:00+00:00", "descriptionHtml": DESC, **extra}


def serve(**boards):
    """A _get_json stand-in: {board slug: payload or exception}."""
    def get(url, timeout=30):
        for slug, payload in boards.items():
            if f"/{slug}" in url:
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise AssertionError(url)
    return patch.object(wl, "_get_json", side_effect=get)


class _Base(unittest.TestCase):
    def setUp(self):
        wl.save_watchlist([])

    def fetch(self, stats=None):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return wl.fetch_watchlist(stats)


class FindBoardTests(unittest.TestCase):
    def test_board_posting_embed_and_api_links(self):
        for url, want in {
            "https://jobs.ashbyhq.com/acme": ("ashby", "acme"),
            "https://jobs.ashbyhq.com/Acme%20Co/123-abc?utm_source=x": ("ashby", "Acme Co"),
            "https://job-boards.greenhouse.io/acme/jobs/123": ("greenhouse", "acme"),
            "https://boards.greenhouse.io/embed/job_board/js?for=acme": ("greenhouse", "acme"),
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs": ("greenhouse", "acme"),
            "https://jobs.lever.co/acme/123": ("lever", "acme"),
            "https://jobs.eu.lever.co/acme": ("lever_eu", "acme"),
        }.items():
            with self.subTest(url=url):
                self.assertEqual(wl.find_boards(url), [want])
        self.assertEqual(wl.find_boards("https://www.greenhouse.io/privacy https://www.ashbyhq.com/pricing"), [])


class FetchTests(_Base):
    def test_no_watchlist_fetches_nothing_and_leaves_stats_alone(self):
        stats = {}
        with patch.object(wl, "_get_json") as get:
            self.assertEqual(self.fetch(stats), [])
        get.assert_not_called()
        self.assertEqual(stats, {})

    def test_an_old_role_counts_as_new_when_first_seen_here(self):
        wl.save_watchlist([dict(ACME)])
        stats = {}
        with serve(acme={"jobs": [ashby(), ashby("a2", title="Account Executive"), ashby("a3", isListed=False)]}):
            jobs = self.fetch(stats)
        self.assertEqual([j["url"] for j in jobs], ["https://jobs.ashbyhq.com/acme/a1"])
        self.assertEqual((jobs[0]["posted"], jobs[0]["company"], jobs[0]["ats"]), ("2026-01-05", "Acme", "Ashby"))
        self.assertTrue(stage1.is_recent(jobs[0]["first_seen"]))
        self.assertIn("signup flow", jobs[0]["description_full"])
        self.assertEqual(stats["watchlist"], {"raw": 2, "kept": 1, "dropped": {"title": 1}})

    def test_first_seen_is_kept_so_a_role_ages_out_and_closed_ones_are_forgotten(self):
        old = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        wl.save_watchlist([{**ACME, "seen": {"a1": old, "closed": old}}])
        with serve(acme={"jobs": [ashby(), ashby("a2")]}):
            jobs = self.fetch()
        self.assertEqual([j["url"][-2:] for j in jobs], ["a2"])
        seen = wl.load_watchlist()[0]["seen"]
        self.assertEqual((set(seen), seen["a1"]), ({"a1", "a2"}, old))

    def test_a_hybrid_role_is_not_remote_even_when_ashby_flags_it(self):
        wl.save_watchlist([dict(ACME)])
        with serve(acme={"jobs": [ashby(location="Chicago", workplace="Hybrid"), ashby("a2", location="Chicago")]}):
            self.assertEqual([j["url"][-2:] for j in self.fetch()], ["a2"])

    def test_one_unreadable_board_costs_neither_the_others_nor_its_own_history(self):
        seen = {"b1": "2026-01-01T00:00:00+00:00"}
        wl.save_watchlist([{"ats": "greenhouse", "slug": "broken", "name": "Broken", "seen": seen}, dict(ACME)])
        stats = {}
        with serve(broken=OSError("down"), acme={"jobs": [ashby()]}):
            self.assertEqual(len(self.fetch(stats)), 1)
        self.assertIn("Broken", stats["watchlist"]["error"])
        self.assertEqual(wl.load_watchlist()[0]["seen"], seen)

    def test_greenhouse_and_lever_roles(self):
        wl.save_watchlist([{"ats": "greenhouse", "slug": "gco", "name": "G Co"}, {"ats": "lever", "slug": "lco", "name": "L Co"}])
        gh = {"jobs": [{"id": 7, "title": TITLE, "absolute_url": "https://g.co/careers?gh_jid=7", "company_name": "G Co",
                        "first_published": "2026-02-01T00:00:00Z", "location": {"name": "Remote, US"}, "content": DESC}]}
        lever = [{"id": "l1", "text": TITLE, "hostedUrl": "https://jobs.lever.co/lco/l1", "createdAt": 1767600000000,
                  "workplaceType": "remote", "categories": {"location": "Austin, TX"}, "description": DESC,
                  "lists": [{"text": "You have", "content": "<li>5 years of React</li>"}]}]
        with serve(gco=gh, lco=lever):
            g, lv = self.fetch()
        self.assertEqual((g["ats"], g["posted"], g["location"]), ("Greenhouse", "2026-02-01", "Remote, US"))
        self.assertEqual((lv["ats"], lv["posted"], lv["remote"]), ("Lever", "2026-01-05", True))
        self.assertIn("5 years of React", lv["description_full"])

    def test_a_crash_is_reported_and_does_not_stop_the_run(self):
        stats = {}
        with patch.object(wl, "fetch_watchlist", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stage1.fetch_watched(stats), [])
        self.assertEqual(stats["watchlist"]["error"], "boom")

    def test_its_matches_are_credited_to_the_watchlist(self):
        job = {"url": "https://jobs.ashbyhq.com/acme/a1", "ats": "Ashby", "via": "watchlist"}
        entry = source_history.run_entry({}, [{**job, "score": 90}], [], [job], 75, "now")
        self.assertEqual(entry["sources"]["watchlist"]["matches"], 1)


class WatchCommandTests(_Base):
    def run_cmd(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = watch.main(list(argv))
        return code, out.getvalue()

    def test_add_list_and_remove(self):
        with serve(**{"acme-labs": {"jobs": [ashby(), ashby("a2", title="Recruiter")]}}):
            code, out = self.run_cmd("https://jobs.ashbyhq.com/acme-labs/a1")
            self.assertEqual(code, 0)
            self.assertIn("Watching Acme Labs (Ashby): 2 open role(s), 1 pass", out)
            self.assertIn("Already watching", self.run_cmd("https://jobs.ashbyhq.com/acme-labs")[1])
        self.assertEqual(load_json(wl.WATCHLIST_PATH), [{"ats": "ashby", "slug": "acme-labs", "name": "Acme Labs"}])
        self.assertIn("Acme Labs (Ashby: acme-labs)", self.run_cmd()[1])
        self.assertEqual(self.run_cmd("--remove", "acme labs")[0], 0)
        self.assertEqual(wl.load_watchlist(), [])
        self.assertEqual(self.run_cmd("--remove", "nobody")[0], 1)

    def test_a_careers_page_is_searched_for_its_board(self):
        page = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=gco"></script>'
        with patch.object(watch, "_get_text", return_value=page), serve(gco={"jobs": []}):
            self.assertEqual(self.run_cmd("https://g.co/careers", "--name", "G Co")[0], 0)
        self.assertEqual(wl.load_watchlist(), [{"ats": "greenhouse", "slug": "gco", "name": "G Co"}])

    def test_nothing_is_added_when_the_board_is_unknown_ambiguous_or_unreadable(self):
        for page, want in (("<html></html>", "no Ashby"),
                           ("https://jobs.lever.co/one https://jobs.lever.co/two", "more than one")):
            with patch.object(watch, "_get_text", return_value=page):
                code, out = self.run_cmd("https://g.co/careers")
            self.assertEqual(code, 1)
            self.assertIn(want, out)
        with serve(gone=OSError("HTTP Error 404")):
            code, out = self.run_cmd("https://jobs.ashbyhq.com/gone")
        self.assertEqual((code, wl.load_watchlist()), (1, []))
        self.assertIn("404", out)
        self.assertEqual(self.run_cmd("acme")[0], 1)


if __name__ == "__main__":
    unittest.main()
