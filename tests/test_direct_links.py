"""Glassdoor links re-pointed at the employer's Greenhouse / Lever / Ashby posting before sync."""
import contextlib
import io
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.outputs.notion as sync
from job_search_pipeline import direct_links
from job_search_pipeline.core import blocklist
from job_search_pipeline.core.config import atomic_write_json, load_json
from job_search_pipeline.direct_links import (
    Resolver,
    annotate_employer_locations,
    ashby_location,
    board_from_url,
    greenhouse_location,
    known_boards,
    lever_location,
    match_posting,
    resolve_direct_links,
    slug_guesses,
)

GD = "https://www.glassdoor.com/job-listing/j?jl=101"


def boards(table):
    """A fetch stub: {(ats, slug): [(title, url)]}; boards not listed don't exist."""
    calls = []

    def fetch(ats, slug):
        calls.append((ats, slug))
        return table.get((ats, slug))
    fetch.calls = calls
    return fetch


def job(**extra):
    return {"company": "Acme Robotics, Inc.", "title": "Senior Frontend Engineer", "score": 90, "url": GD, **extra}


def run(jobs, fetch, known=None, enriched=()):
    with contextlib.redirect_stdout(io.StringIO()):
        return resolve_direct_links(jobs, 80, resolver=Resolver(known, fetch), enriched=list(enriched))


class BoardFromUrl(unittest.TestCase):
    def test_ats_urls(self):
        self.assertEqual(board_from_url("https://job-boards.greenhouse.io/boxinc/jobs/8328785"), ("greenhouse", "boxinc"))
        self.assertEqual(board_from_url("https://boards.greenhouse.io/embed/job_app?for=Acme&token=1"),
                         ("greenhouse", "acme"))
        self.assertEqual(board_from_url("https://jobs.lever.co/acme/abc-123"), ("lever", "acme"))
        self.assertEqual(board_from_url("https://jobs.eu.lever.co/acme/abc-123"), ("lever_eu", "acme"))
        self.assertEqual(board_from_url("https://jobs.ashbyhq.com/netboxlabs/b3d5"), ("ashby", "netboxlabs"))
        self.assertIsNone(board_from_url(GD))
        self.assertIsNone(board_from_url("https://careers.vandelay.example/jobs?gh_jid=1"))


class LeverHosts(unittest.TestCase):
    def test_an_eu_board_is_read_from_the_eu_api_and_never_guessed(self):
        for ats, host in (("lever", "api.lever.co"), ("lever_eu", "api.eu.lever.co")):
            with self.subTest(ats=ats), patch.object(direct_links, "_board_reply", return_value=[]) as reply:
                self.assertEqual(direct_links.fetch_board(ats, "acme"), [])
                reply.assert_called_once_with(f"https://{host}/v0/postings/acme?mode=json")
        eu = ("lever_eu", "acmerobotics")
        self.assertNotIn(eu, dict(Resolver().candidates(job())))
        known = known_boards([job(url="https://jobs.eu.lever.co/acmerobotics/1")])
        self.assertTrue(dict(Resolver(known).candidates(job()))[eu])


class SlugGuesses(unittest.TestCase):
    def test_name_suffix_and_website(self):
        slugs = dict(slug_guesses("Vandelay Network, Inc.", "https://www.vandelay.example"))
        self.assertTrue(slugs["vandelaynetwork"])
        self.assertTrue(slugs["vandelay"])  # the website's label is trusted
        self.assertFalse(slugs["vandelayinc"])

    def test_first_word_alone_is_untrusted(self):
        self.assertFalse(dict(slug_guesses("Acme Robotics"))["acme"])


class MatchPosting(unittest.TestCase):
    def test_title_ignores_case_punctuation_and_remote_tags(self):
        postings = [("Senior Front-End Engineer", "u1"), ("Backend Engineer", "u2")]
        self.assertIsNone(match_posting({"title": "Senior Frontend Engineer"}, postings))  # front-end != frontend
        self.assertEqual(match_posting({"title": "Sr. Front-End Engineer (Remote)"}, postings), "u1")
        self.assertEqual(match_posting({"title": "Senior Front End Engineer - Remote, US"}, postings), "u1")

    def test_jd_heading_when_the_board_title_differs(self):
        j = {"title": "Software Developer", "description_full": "**Full-Stack Engineer, Sharing**\n\nAbout the role"}
        self.assertEqual(match_posting(j, [("Full-Stack Engineer, Sharing", "u1")]), "u1")

    def test_ambiguous_title_is_no_match(self):
        self.assertIsNone(match_posting({"title": "Software Engineer"},
                                        [("Software Engineer", "u1"), ("Software Engineer", "u2")]))


class Resolve(unittest.TestCase):
    def test_swaps_to_the_guessed_board_and_keeps_the_board_link(self):
        jobs = [job()]
        fetch = boards({("greenhouse", "acmerobotics"): [("Senior Frontend Engineer", "https://gh/acme/1")]})
        self.assertEqual(run(jobs, fetch), 1)
        self.assertEqual(jobs[0]["url"], "https://gh/acme/1")
        self.assertEqual(jobs[0]["board_url"], GD)

    def test_known_board_from_saved_direct_links(self):
        enriched = [{"company": "Acme Robotics", "url": "https://jobs.ashbyhq.com/acme-r/xyz", "title": "Other"}]
        fetch = boards({("ashby", "acme-r"): [("Senior Frontend Engineer", "https://ashby/acme-r/1")]})
        jobs = [job()]
        run(jobs, fetch, known=known_boards(enriched))
        self.assertEqual(jobs[0]["url"], "https://ashby/acme-r/1")
        self.assertEqual(fetch.calls[0], ("ashby", "acme-r"))  # known boards are tried first

    def test_company_board_without_the_role_gets_a_note(self):
        jobs = [job()]
        run(jobs, boards({("greenhouse", "acmerobotics"): [("Account Executive", "u")]}))
        self.assertEqual(jobs[0]["url"], GD)
        self.assertIn("Greenhouse board", jobs[0]["direct_link_note"])

    def test_untrusted_guess_without_the_role_gets_no_note(self):
        jobs = [job()]
        run(jobs, boards({("lever", "acme"): [("Account Executive", "u")]}))  # some other "Acme"
        self.assertNotIn("direct_link_note", jobs[0])

    def test_jd_and_website_come_from_the_enriched_job(self):
        enriched = [{"url": GD, "company_site": "acme.dev", "description_full": "Platform UI Engineer\n..."}]
        jobs = [job(title="Software Developer")]
        run(jobs, boards({("lever", "acme"): [("Platform UI Engineer", "https://lever/acme/1")]}), enriched=enriched)
        self.assertEqual(jobs[0]["url"], "https://lever/acme/1")

    def test_only_resolve_hosts_at_or_above_min_score(self):
        fetch = boards({})
        run([job(score=70), job(url="https://www.linkedin.com/jobs/view/1"),
             job(url="https://jobs.lever.co/acme/1")], fetch)
        self.assertEqual(fetch.calls, [])

    def test_a_failing_lookup_never_blocks(self):
        def boom(ats, slug):
            raise RuntimeError("network down")
        jobs = [job()]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run(jobs, boom), 0)
        self.assertEqual(jobs[0]["url"], GD)


class SyncSide(unittest.TestCase):
    def test_note_reaches_notion_and_board_link_is_blocklisted(self):
        atomic_write_json(blocklist.BLOCKLIST_PATH, [])
        atomic_write_json(blocklist.ROLE_BLOCKLIST_PATH, [])
        j = job(url="https://gh/acme/1", board_url=GD, reason="APPLY: fits", location="Remote",
                direct_link_note="No posting with this title on the company's Greenhouse board; check it is still open.")
        why = sync._build_notion_payload(j, "db")["properties"]["Why It Matches"]["rich_text"][0]["text"]["content"]
        self.assertIn("Greenhouse board", why)
        with contextlib.redirect_stdout(io.StringIO()):
            blocklist.record_exported([j])
        saved = load_json(blocklist.BLOCKLIST_PATH)
        self.assertIn(GD, saved)
        self.assertIn("https://gh/acme/1", saved)


class PostingAbroadTests(unittest.TestCase):
    """A US role is not re-pointed at the company's posting in another country."""

    def swap(self, location):
        job = {"url": GD, "company": "Acme", "title": "Senior Frontend Engineer", "location": "Remote, USA", "score": 90}
        board = [("Senior Frontend Engineer", "https://job-boards.greenhouse.io/acme/jobs/1", location)]
        resolver = Resolver({"acme": [("greenhouse", "acme")]}, lambda ats, slug: board if (ats, slug) == ("greenhouse", "acme") else None)
        with contextlib.redirect_stdout(io.StringIO()):
            return resolve_direct_links([job], 80, resolver=resolver, enriched=[]), job

    def test_a_posting_abroad_keeps_the_board_link_and_gets_a_note(self):
        for location in ("Bangalore, India", "Hyderabad", "Bengaluru (remote)"):
            with self.subTest(location=location):
                swapped, job = self.swap(location)
                self.assertEqual((swapped, job["url"]), (0, GD))
                self.assertIn(location, job["direct_link_note"])

    def test_other_locations_are_swapped(self):
        for location in ("", "New York, NY", "Dublin, OH", "Bangalore, India; Remote - US"):
            with self.subTest(location=location):
                self.assertEqual(self.swap(location)[0], 1)


class EmployerLocation(unittest.TestCase):
    """Before the AI review, the employer posting's location is recorded without swapping the link."""

    def test_annotates_location_and_keeps_board_link(self):
        jobs = [job(), job(title="Staff Backend Engineer", url=GD + "2"), job(score=50, url=GD + "3"),
                job(score=50, url=GD + "4", priority="Growth: funnel, signup")]
        fetch = boards({("lever", "acmerobotics"): [
            ("Senior Frontend Engineer", "https://jobs.lever.co/acmerobotics/1", "Israel (remote)"),
            ("Staff Backend Engineer", "https://jobs.lever.co/acmerobotics/2", ""),
        ]})
        found = annotate_employer_locations(jobs, 80, resolver=Resolver(None, fetch), enriched=[])
        self.assertEqual(found, 2)
        self.assertEqual(jobs[0]["employer_location"], "Israel (remote)")
        self.assertEqual(jobs[3]["employer_location"], "Israel (remote)")  # reviewed despite its score
        self.assertEqual(jobs[0]["url"], GD)
        self.assertNotIn("employer_location", jobs[1])  # the board gave no location
        self.assertNotIn("employer_location", jobs[2])  # below the score floor

    def test_board_location_formats(self):
        self.assertEqual(lever_location({"categories": {"location": "Israel", "allLocations": ["Israel"]},
                                         "workplaceType": "remote"}), "Israel (remote)")
        self.assertEqual(lever_location({"categories": {"location": "Austin, TX"}, "workplaceType": "onsite"}),
                         "Austin, TX (onsite)")
        self.assertEqual(greenhouse_location({"location": {"name": "Remote - Israel"}}), "Remote - Israel")
        self.assertEqual(ashby_location({"location": "Tel Aviv", "secondaryLocations": [{"location": "Haifa"}],
                                         "isRemote": True}), "Tel Aviv; Haifa (remote)")
        self.assertEqual(lever_location({}), "")


if __name__ == "__main__":
    unittest.main()
