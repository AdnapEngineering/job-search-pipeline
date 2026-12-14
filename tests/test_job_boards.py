"""Job-board sources: salary parsing (it feeds the pay floor), the Hacker News "Who is hiring?" parser,
and the Himalayas and We Work Remotely fetchers."""
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.sources.job_boards as jb


class SalaryTests(unittest.TestCase):
    def test_annual_ranges(self):
        for text, want in {
            "$150 - 210K": (150000, 210000),       # one k covers both ends
            "$150K - $210K": (150000, 210000),
            "Salary $140,000 to $180,000 plus equity": (140000, 180000),
            "$150k": (150000, 150000),
            "$150k - 210": (150000, 210000),       # ...whichever end it is on
            "$120,000 - 150k": (120000, 150000),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(jb.parse_usd_salary(text), {"min": want[0], "max": want[1]})

    def test_hourly_rates_are_annualized(self):
        self.assertEqual(jb.parse_usd_salary("$120-160/hr"), {"min": 249600, "max": 332800})
        self.assertEqual(jb.parse_usd_salary("$60 - $80 per hour"), {"min": 124800, "max": 166400})

    def test_funding_and_revenue_ranges_are_not_read_as_pay(self):
        # "$40-60" with no k used to be annualized as an hourly rate ($83-125K), sinking real pay under the floor
        for text, want in {
            "Acme | Series B ($40-60M raised) | Remote (US) | $150-180k": (150000, 180000),
            "Acme | $2-3B ARR | $140 - 170K": (140000, 170000),
            "Acme | raised $10 to 20 million | $150k-$200k": (150000, 200000),
            "Acme | $150-180k, equity": (150000, 180000),
            "Acme | $120,000 - $150,000.": (120000, 150000),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(jb.parse_usd_salary(text), {"min": want[0], "max": want[1]})
        self.assertIsNone(jb.parse_usd_salary("Acme | ($40-60M raised) | Remote"))
        self.assertIsNone(jb.parse_usd_salary("Acme | $5-8MM ARR"))

    def test_no_salary(self):
        self.assertIsNone(jb.parse_usd_salary("Competitive pay"))
        self.assertIsNone(jb.parse_usd_salary(""))


class RemoteBoardLocationTests(unittest.TestCase):
    def test_foreign_only_locations_are_rejected(self):
        self.assertTrue(jb._is_us_eligible("remote (us)"))
        self.assertTrue(jb._is_us_eligible("remote, worldwide"))
        self.assertTrue(jb._is_us_eligible("remote (us or europe)"))
        self.assertFalse(jb._is_us_eligible("remote - europe"))
        self.assertFalse(jb._is_us_eligible("berlin, germany"))


def _iso(days_ago=0):
    """A timestamp with an offset, as Remote OK and Jobicy send it."""
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _iso_z(days_ago=0):
    """A timestamp ending in Z, as Hacker News sends it."""
    return _iso(days_ago).replace("+00:00", "Z")


def comment(cid, text, days_ago=0):
    return {"id": cid, "created_at": _iso_z(days_ago), "text": text}


class HackerNewsTests(unittest.TestCase):
    """Only the two HTTP calls are faked; the header parsing and the shared filters run for real."""

    def fetch(self, comments, thread_age_days=2):
        def fake_get_json(url, timeout=30):
            if url == jb.HN_SEARCH_URL:
                return {"hits": [
                    {"title": "Ask HN: Who wants to be hired? (November 2026)", "objectID": "1",
                     "created_at": _iso_z(1)},
                    {"title": "Ask HN: Who is hiring? (November 2026)", "objectID": "99",
                     "created_at": _iso_z(thread_age_days)},
                ]}
            self.assertEqual(url, jb.HN_ITEM_URL.format("99"))  # the hiring thread, not the first hit
            return {"children": comments}
        with patch.object(jb, "get_json", fake_get_json):
            return {j["company"]: j for j in jb.fetch_hn_whos_hiring()}

    def test_eligible_posts_are_parsed(self):
        jobs = self.fetch([
            comment(1, "Acme Corp | Senior Frontend Engineer | Remote (US) | Full-time | $150K - $190K"
                       "<p>We build React apps."),
            comment(2, "Hooli | Frontend Engineer | Boulder, CO | Full-time<p>React."),
            comment(3, "Vandelay | Remote (US) | Full-time<p>We are hiring a Frontend Engineer to own our UI."),
        ])
        self.assertEqual(set(jobs), {"Acme Corp", "Hooli", "Vandelay"})
        acme = jobs["Acme Corp"]
        self.assertEqual((acme["title"], acme["location"], acme["remote"]),
                         ("Senior Frontend Engineer", "Remote (US)", True))
        self.assertEqual(acme["salary"], {"min": 150000, "max": 190000})
        self.assertEqual(acme["url"], "https://news.ycombinator.com/item?id=1")
        self.assertIn("We build React apps.", acme["description_full"])
        self.assertEqual((jobs["Hooli"]["location"], jobs["Hooli"]["remote"]), ("Boulder, CO", False))  # local metro
        self.assertEqual(jobs["Vandelay"]["title"], "Frontend Engineer")  # role found in the body

    def test_company_name_drops_markdown_and_an_is_hiring_tail(self):
        jobs = self.fetch([
            comment(1, "*Thinkwell is hiring: AI Engineers, Full-Stack Developers &amp; Business Development* "
                       "| Full-Stack Developer | Remote (US) | Full-time<p>React and TypeScript."),
            comment(2, "Initrode (https://initrode.example) | Senior Frontend Engineer | Remote (US)<p>React."),
        ])
        self.assertEqual(set(jobs), {"Thinkwell", "Initrode"})

    def test_ineligible_posts_are_dropped(self):
        jobs = self.fetch([
            comment(1, "Globex | Frontend Engineer | Remote (EU only) | Full-time<p>React."),
            comment(2, "Initech | Frontend Engineer | Remote | Contract<p>React."),
            comment(3, "Umbrella | Account Executive | Remote (US)<p>Sales."),
            comment(4, "Old Co | Frontend Engineer | Remote (US)<p>React.", days_ago=30),
            comment(5, "Massive Dynamic | Frontend Engineer | NYC, onsite<p>React."),
            comment(6, "No header separators at all<p>Frontend Engineer, remote."),
            {"id": 7, "created_at": _iso_z()},  # deleted comment
        ])
        self.assertEqual(jobs, {})

    def test_stale_thread_is_ignored(self):
        post = comment(1, "Acme | Frontend Engineer | Remote (US)<p>React.")
        self.assertEqual(self.fetch([post], thread_age_days=jb.HN_THREAD_MAX_AGE_DAYS + 1), {})


def hima(title, days_ago=0, **extra):
    item = {"title": title, "companyName": "Acme", "employmentType": "Full Time",
            "locationRestrictions": ["United States"], "currency": "USD", "minSalary": None, "maxSalary": None,
            "salaryPeriod": "annual", "description": "<p>React and TypeScript.</p>",
            "pubDate": int((datetime.now(UTC) - timedelta(days=days_ago)).timestamp()),
            "guid": f"https://himalayas.app/companies/acme/jobs/{title.lower().replace(' ', '-')}"}
    item.update(extra)
    return item


class HimalayasTests(unittest.TestCase):
    """Only the HTTP call is faked; location, recency, salary and title filters run for real."""

    def fetch(self, pages, terms=("Frontend Engineer",)):
        calls = []

        def fake_get_json(url, timeout=30):
            calls.append(url)
            page = int(url.rsplit("page=", 1)[1])
            return {"jobs": pages[page - 1] if page <= len(pages) else []}
        with patch.object(jb, "get_json", fake_get_json), patch.object(jb, "HIMALAYAS_PAUSE_SECONDS", 0):
            return jb.fetch_himalayas(list(terms)), calls

    def test_eligible_hits_are_kept_with_salary(self):
        jobs, _ = self.fetch([[
            hima("Senior Frontend Engineer", minSalary=150000, maxSalary=190000),
            hima("Frontend Engineer", salaryPeriod="hourly", minSalary=80, maxSalary=100,
                 locationRestrictions=[]),
        ]])
        by_title = {j["title"]: j for j in jobs}
        self.assertEqual(by_title["Senior Frontend Engineer"]["salary"], {"min": 150000, "max": 190000})
        self.assertEqual(by_title["Frontend Engineer"]["salary"], {"min": 166400, "max": 208000})
        self.assertEqual(by_title["Frontend Engineer"]["location"], "Remote")
        self.assertEqual(by_title["Senior Frontend Engineer"]["ats"], "Himalayas")
        self.assertIn("React and TypeScript.", by_title["Senior Frontend Engineer"]["description_full"])

    def test_ineligible_hits_are_dropped(self):
        jobs, _ = self.fetch([[
            hima("Frontend Engineer", days_ago=30),
            hima("Frontend Engineer II", employmentType="Contractor"),
            hima("Senior Frontend Engineer", locationRestrictions=["Germany"]),
            hima("Account Executive"),
        ]])
        self.assertEqual(jobs, [])

    def test_paging_stops_once_postings_are_older_than_the_lookback(self):
        fresh = [hima(f"Frontend Engineer {i}") for i in range(20)]
        stale = [hima(f"Senior Frontend Engineer {i}", days_ago=30) for i in range(20)]
        _, calls = self.fetch([fresh, fresh, stale, fresh])
        self.assertEqual(len(calls), 3)

    def test_a_posting_found_by_two_terms_is_kept_once(self):
        jobs, calls = self.fetch([[hima("Senior Frontend Engineer")]], terms=("Frontend Engineer", "Frontend"))
        self.assertEqual((len(jobs), len(calls)), (1, 2))


def wwr_item(title, region="USA Only", days_ago=0, job_type="Full-Time", when=None):
    when = when or format_datetime(datetime.now(UTC) - timedelta(days=days_ago))
    slug = title.lower().replace(" ", "-").replace(":", "")
    return (f"<item><title>{title}</title><region>{region}</region><country></country><type>{job_type}</type>"
            f"<description>&lt;p&gt;React.&lt;/p&gt;</description><pubDate>{when}</pubDate>"
            f"<link>https://weworkremotely.com/remote-jobs/{slug}</link></item>")


class WeWorkRemotelyTests(unittest.TestCase):
    def fetch(self, items):
        rss = f"<rss><channel>{''.join(items)}</channel></rss>"
        with patch.object(jb, "get_text", lambda url, timeout=30: rss), \
                patch.object(jb, "WWR_FEEDS", ["https://example.test/a.rss", "https://example.test/b.rss"]):
            return {j["company"]: j for j in jb.fetch_wwr()}

    def test_us_eligible_full_time_posts_are_kept_once(self):
        jobs = self.fetch([wwr_item("Acme: Senior Frontend Engineer"),
                           wwr_item("Hooli: Frontend Engineer", region="Anywhere in the World"),
                           wwr_item("Initech: Frontend Engineer", region="North America Only")])
        self.assertEqual(set(jobs), {"Acme", "Hooli", "Initech"})  # each feed served the same items: no dupes
        acme = jobs["Acme"]
        self.assertEqual((acme["title"], acme["location"], acme["ats"]),
                         ("Senior Frontend Engineer", "Remote - USA Only", "We Work Remotely"))
        self.assertEqual(acme["description_full"].strip(), "React.")

    def test_other_regions_stale_and_contract_posts_are_dropped(self):
        jobs = self.fetch([wwr_item("Globex: Frontend Engineer", region="Asia Only"),
                           wwr_item("Umbrella: Frontend Engineer", region="Europe Only"),
                           wwr_item("Old Co: Frontend Engineer", days_ago=30),
                           wwr_item("Gig Co: Frontend Engineer", job_type="Contract"),
                           wwr_item("No company separator")])
        self.assertEqual(jobs, {})

    def test_a_date_without_a_zone_does_not_sink_the_whole_feed(self):
        # "-0000" (and no zone at all) parse to a naive datetime; comparing it with an aware "now" raised
        # TypeError, so fetch_wwr died and the board reported "fetch failed" for every post
        naive = (datetime.now(UTC) - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S")
        jobs = self.fetch([wwr_item("Acme: Senior Frontend Engineer", when=naive + " -0000"),
                           wwr_item("Hooli: Frontend Engineer", when=naive),
                           wwr_item("Initech: Frontend Engineer")])
        self.assertEqual(set(jobs), {"Acme", "Hooli", "Initech"})
        self.assertIsNotNone(datetime.fromisoformat(jobs["Acme"]["first_seen"]).tzinfo)


class RemoteOkTests(unittest.TestCase):
    def fetch(self, items):
        with patch.object(jb, "get_json", return_value=[{"legal": "API terms notice"}] + items):
            return {j["company"]: j for j in jb.fetch_remoteok()}

    def item(self, company, **extra):
        return {"position": "Senior Frontend Engineer", "company": company, "date": _iso(),
                "url": f"https://remoteok.com/remote-jobs/{company.lower()}", "location": "",
                "description": "<p>React and TypeScript.</p>", **extra}

    def test_recent_eligible_posts_are_kept_with_salary_and_location(self):
        jobs = self.fetch([self.item("Acme", salary_min=150000, salary_max=190000, location="USA"),
                           self.item("Hooli")])
        self.assertEqual(set(jobs), {"Acme", "Hooli"})
        self.assertEqual(jobs["Acme"]["salary"], {"min": 150000, "max": 190000})
        self.assertEqual(jobs["Acme"]["location"], "Remote - USA")
        self.assertEqual(jobs["Acme"]["posted"], _iso()[:10])
        self.assertEqual((jobs["Hooli"]["salary"], jobs["Hooli"]["location"]), (None, "Remote"))
        self.assertIsNone(self.fetch([self.item("Zero", salary_min="0", salary_max="0")])["Zero"]["salary"])
        self.assertEqual(jobs["Acme"]["description_full"].strip(), "React and TypeScript.")

    def test_stale_foreign_and_linkless_posts_are_dropped(self):
        jobs = self.fetch([self.item("Old Co", date=_iso(30)),
                           self.item("Euro Co", location="Germany"),
                           self.item("No Link Co", url=None),
                           self.item("Undated Co", date=None)])
        self.assertEqual(jobs, {})


class JobicyTests(unittest.TestCase):
    def fetch(self, items):
        with patch.object(jb, "get_json", return_value={"jobs": items}):
            return {j["company"]: j for j in jb.fetch_jobicy()}

    def item(self, company, **extra):
        return {"jobTitle": "Senior Frontend Engineer", "companyName": company, "pubDate": _iso(),
                "url": f"https://jobicy.com/jobs/{company.lower()}", "jobGeo": "USA", "jobType": ["Full-Time"],
                "jobDescription": "&lt;p&gt;React.&lt;/p&gt;", **extra}

    def test_full_time_us_posts_are_kept_and_hourly_pay_is_annualized(self):
        jobs = self.fetch([self.item("Acme", salaryCurrency="USD", salaryMin=70, salaryMax=90,
                                     salaryPeriod="hourly"),
                           self.item("Hooli &amp; Co", salaryCurrency="EUR", salaryMin=90000, salaryMax=120000)])
        self.assertEqual(set(jobs), {"Acme", "Hooli & Co"})  # HTML entities in names are decoded
        self.assertEqual(jobs["Acme"]["salary"], {"min": 145600, "max": 187200})
        self.assertIsNone(jobs["Hooli & Co"]["salary"])  # only USD feeds the pay floor
        self.assertEqual(jobs["Acme"]["description_full"].strip(), "React.")

    def test_contract_stale_and_foreign_posts_are_dropped(self):
        jobs = self.fetch([self.item("Gig Co", jobType=["Contract"]),
                           self.item("Old Co", pubDate=_iso(30)),
                           self.item("Euro Co", jobGeo="Germany")])
        self.assertEqual(jobs, {})


class BoardIsolationTests(unittest.TestCase):
    def fetch_one(self, key, fn, **patches):
        stats = {}
        with patch.object(jb, "enabled_boards", return_value=[(key, key, fn)]), \
                patch.multiple(jb, **patches), patch("sys.stdout"), patch("sys.stderr"):
            return jb.fetch_board_jobs(stats), stats[key]

    def test_a_failed_himalayas_page_keeps_the_jobs_already_read(self):
        replies = iter([{"jobs": [hima("Senior Frontend Engineer")]}, OSError("HTTP Error 429")])

        def get(url, timeout=30):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return reply
        jobs, stats = self.fetch_one("himalayas", lambda: jb.fetch_himalayas(["a", "b", "c"]),
                                     get_json=get, HIMALAYAS_PAUSE_SECONDS=0)
        self.assertEqual([j["title"] for j in jobs], ["Senior Frontend Engineer"])
        self.assertEqual(stats, {"kept": 1, "error": "HTTP Error 429"})

    def test_a_mostly_unreadable_himalayas_page_keeps_the_postings_it_could_read(self):
        odd = {**hima("Senior Frontend Engineer"), "title": {"text": "Senior Frontend Engineer"}}
        with self.assertLogs(jb.log, "WARNING"):
            jobs, stats = self.fetch_one("himalayas", lambda: jb.fetch_himalayas(["a"]), HIMALAYAS_PAUSE_SECONDS=0,
                                         get_json=lambda url: {"jobs": [hima("Senior Frontend Engineer"), odd, odd]})
        self.assertEqual([j["title"] for j in jobs], ["Senior Frontend Engineer"])
        self.assertEqual(stats["kept"], 1)
        self.assertIn("strip", stats["error"])

    def test_a_mostly_unreadable_wwr_feed_keeps_the_postings_it_could_read(self):
        feed = f"<rss><channel>{''.join(wwr_item(f'{c}: Senior Frontend Engineer') for c in ('Acme', 'Odd', 'Odd'))}</channel></rss>"
        real = jb._wwr_job

        def convert(item):
            if item.findtext("title").startswith("Odd"):
                raise TypeError("odd item")
            return real(item)
        with self.assertLogs(jb.log, "WARNING"):
            jobs, stats = self.fetch_one("wwr", jb.fetch_wwr, get_text=lambda url: feed, WWR_FEEDS=["feed"],
                                         _wwr_job=convert)
        self.assertEqual([j["company"] for j in jobs], ["Acme"])
        self.assertEqual(stats, {"kept": 1, "error": "odd item"})

    def test_every_failed_wwr_feed_is_reported(self):
        def down(url):
            raise OSError(f"{url} is down")
        with self.assertLogs(jb.log, "WARNING") as logged:
            jobs, stats = self.fetch_one("wwr", jb.fetch_wwr, get_text=down, WWR_FEEDS=["feed-a", "feed-b"])
        self.assertEqual((jobs, stats), ([], {"kept": 0, "error": "feed-a is down; feed-b is down"}))
        self.assertEqual(len(logged.output), 2)
        self.assertNotIn("part way", logged.output[0])

    def test_one_bad_wwr_feed_does_not_cost_the_others(self):
        good = f"<rss><channel>{wwr_item('Acme: Senior Frontend Engineer')}</channel></rss>"
        feeds = {"https://w/bad.rss": "<rss><cut off", "https://w/good.rss": good}
        jobs, stats = self.fetch_one("wwr", jb.fetch_wwr, get_text=lambda url: feeds[url], WWR_FEEDS=list(feeds))
        self.assertEqual([j["company"] for j in jobs], ["Acme"])
        self.assertEqual(stats["kept"], 1)
        self.assertTrue(stats["error"])

    def test_an_odd_posting_is_skipped_without_costing_the_board_its_others(self):
        odd = {"position": "Senior Frontend Engineer", "company": "Odd", "date": _iso(), "location": ["US"]}
        good = [{"position": "Senior Frontend Engineer", "company": c, "date": _iso(), "url": f"https://r/{c}"}
                for c in ("Acme", "Hooli")]
        with self.assertLogs(jb.log, "WARNING") as logged:
            jobs, stats = self.fetch_one("remoteok", jb.fetch_remoteok, get_json=lambda url: [odd, *good])
        self.assertEqual([j["company"] for j in jobs], ["Acme", "Hooli"])
        self.assertEqual(stats, {"kept": 2})
        self.assertIn("skipped 1 of 3", logged.output[0])

    def test_a_board_whose_format_changed_is_reported_as_failed(self):
        items = [{"position": "Senior Frontend Engineer", "company": c, "date": _iso(), "url": f"https://r/{c}",
                  "location": ["US"] if c != "Acme" else ""} for c in ("Acme", "Hooli", "Initech")]
        with self.assertLogs(jb.log, "WARNING"):
            jobs, stats = self.fetch_one("remoteok", jb.fetch_remoteok, get_json=lambda url: items)
        self.assertEqual([j["company"] for j in jobs], ["Acme"])  # what could be read is kept
        self.assertEqual(stats["kept"], 1)
        self.assertTrue(stats["error"])

    def test_one_failing_board_is_recorded_and_the_others_still_count(self):
        def boom():
            raise OSError("HTTP Error 503")

        boards = [("remoteok", "Remote OK", boom), ("jobicy", "Jobicy", lambda: [{"url": "https://j/1"}])]
        stats = {}
        with patch.object(jb, "enabled_boards", return_value=boards), \
                patch("sys.stdout"), patch("sys.stderr"):
            jobs = jb.fetch_board_jobs(stats)
        self.assertEqual(jobs, [{"url": "https://j/1"}])
        self.assertEqual(stats["jobicy"], {"kept": 1})
        self.assertEqual(stats["remoteok"]["kept"], 0)
        self.assertIn("503", stats["remoteok"]["error"])

if __name__ == "__main__":
    unittest.main()
