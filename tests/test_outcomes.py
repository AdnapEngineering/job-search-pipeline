"""What became of the applications: the record of synced roles, the tracker's stages and the `job-search outcomes` report."""
import contextlib
import io
import os
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.pipeline as run_pipeline
from job_search_pipeline import tracker
from job_search_pipeline.commands import outcomes
from job_search_pipeline.core import passed_over, synced_roles
from job_search_pipeline.core.config import atomic_write_json

TODAY = "2026-12-14"


class _Files(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self.clear)
        self.clear()

    def clear(self):
        for path in (synced_roles.SYNCED_ROLES_PATH, tracker.STAGES_PATH, passed_over.PASSED_OVER_PATH):
            if os.path.exists(path):
                os.remove(path)


class SyncedRoleTests(_Files):
    MATCH = {"url": "https://jobs.lever.co/acme/1", "company": "Acme", "title": "Growth Engineer", "score": 92,
             "keyword_score": 80, "verdict": "apply", "components": {"core_work": 3}, "posted": "2026-12-10",
             "priority": "Growth: funnel, signup", "blockers": []}

    def test_what_was_known_at_the_time_is_kept_for_the_roles_an_output_took(self):
        other = dict(self.MATCH, url="https://jobs.lever.co/acme/2")
        enriched = [{"url": self.MATCH["url"], "ats": "Indeed", "description_full": "Own the funnel."}]
        self.assertEqual(synced_roles.record([self.MATCH, other], {"txt": [], "notion": [self.MATCH["url"]]}, enriched,
                                             "2026-12-14T02:00:00+00:00", scoring="abc"), 1)
        [role] = synced_roles.load()
        self.assertEqual({k: role[k] for k in ("company", "score", "components", "posted", "priority", "outputs", "source",
                                               "scoring", "description", "synced_at")},
                         {"company": "Acme", "score": 92, "components": {"core_work": 3}, "posted": "2026-12-10",
                          "priority": "Growth: funnel, signup", "outputs": ["notion"], "source": "indeed", "scoring": "abc",
                          "description": "Own the funnel.", "synced_at": "2026-12-14T02:00:00+00:00"})
        self.assertNotIn("blockers", role)

    def test_a_role_is_recorded_once_however_many_runs_and_outputs_take_it(self):
        for outputs in ({"txt": [self.MATCH["url"]]}, {"notion": [self.MATCH["url"] + "?utm_source=x"]}):
            synced_roles.record([self.MATCH], outputs, [], "2026-12-14T02:00:00+00:00")
        self.assertEqual(len(synced_roles.load()), 1)

    def test_a_role_repointed_at_the_employer_is_credited_to_the_board_that_brought_it(self):
        job = dict(self.MATCH, board_url="https://www.glassdoor.com/job-listing/j?jl=1")
        synced_roles.record([job], {"notion": [job["url"]]}, [{"url": job["board_url"], "ats": "Glassdoor"}], "now")
        self.assertEqual(synced_roles.load()[0]["source"], "glassdoor")

    def test_a_line_cut_short_costs_only_itself(self):
        synced_roles.append([{"url": "https://a/1"}])
        with open(synced_roles.SYNCED_ROLES_PATH, "a", encoding="utf-8") as f:
            f.write('{"url": "https://a/2", "comp')
        with self.assertLogs(synced_roles.log, "WARNING"):
            synced_roles.append([{"url": "https://a/3"}])
            self.assertEqual([r["url"] for r in synced_roles.load()], ["https://a/1", "https://a/3"])

    def test_a_run_records_what_it_delivered_and_survives_a_full_disk(self):
        delivered = run_pipeline.Delivered([], [], [self.MATCH["url"]])
        run_pipeline.record_synced_roles([self.MATCH], delivered)
        self.assertEqual([r["title"] for r in synced_roles.load()], ["Growth Engineer"])
        with patch.object(synced_roles, "append", side_effect=OSError("disk full")), \
                self.assertLogs(run_pipeline.log, "WARNING"):
            run_pipeline.record_synced_roles([self.MATCH], delivered)


def app(company, stage, role="Engineer", source="Cold apply", applied_on="2026-10-01", **extra):
    return {"id": f"{company}|{role}", "company": company, "role": role, "stage": stage, "source": source,
            "applied_on": applied_on, "referral": False, **extra}


class _Reply:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code, self._payload, self.text = status_code, payload or {}, text

    def json(self):
        return self._payload


def page(n, stage="Applied", **props):
    return {"id": f"p{n}", "created_time": "2026-11-05T10:00:00.000Z", "properties": {
        "Company": {"type": "title", "title": [{"plain_text": f"Company {n}"}]},
        "Role": {"type": "rich_text", "rich_text": [{"plain_text": "Growth "}, {"plain_text": "Engineer"}]},
        "Stage": {"type": "select", "select": {"name": stage} if stage else None},
        "Applied on": {"type": "date", "date": {"start": "2026-11-03"}},
        "Referral": {"type": "checkbox", "checkbox": True}, **props}}


class TrackerTests(_Files):
    def read(self, *replies):
        with patch.object(tracker, "notion_headers", return_value={}), \
                patch.object(tracker, "notion_post", side_effect=replies) as post:
            return tracker.read_applications("db"), [c.args[1] for c in post.call_args_list]

    def test_every_page_of_rows_is_read(self):
        rows, bodies = self.read(_Reply(payload={"results": [page(1, "Rejected")], "has_more": True, "next_cursor": "c2"}),
                                 _Reply(payload={"results": [page(2, None, **{"Applied on": {"type": "date", "date": None}})]}))
        self.assertEqual(rows[0], {"id": "p1", "company": "Company 1", "role": "Growth Engineer", "stage": "Rejected",
                                   "source": "", "applied_on": "2026-11-03", "referral": True})
        self.assertEqual((rows[1]["stage"], rows[1]["applied_on"]), ("", "2026-11-05"))  # the day the row was made
        self.assertEqual(bodies[1]["start_cursor"], "c2")

    def test_a_tracker_that_cannot_be_read_says_what_to_do(self):
        for reply, hint in ((_Reply(404), "share the tracker"), (_Reply(401), "NOTION_TOKEN"),
                            (_Reply(payload={"results": [{"id": "p", "properties": {"Company": {}}}]}), "outcomes.properties.stage")):
            with self.subTest(hint=hint), self.assertRaisesRegex(tracker.TrackerError, hint):
                self.read(reply)

    def test_an_interview_is_remembered_after_the_tracker_says_rejected(self):
        tracker.remember_stages([app("Acme", "Technical screen")], TODAY)
        tracker.remember_stages([app("Acme", "Recruiter screen")], TODAY)  # an earlier stage never replaces a later one
        self.assertEqual(tracker.remember_stages([app("Acme", "Rejected")], TODAY), 0)
        stages = tracker.load_stages()
        self.assertEqual(tracker.furthest_stage(app("Acme", "Rejected"), stages), "Technical screen")
        self.assertEqual(tracker.outcome(app("Acme", "Rejected"), stages, TODAY), tracker.INTERVIEW)

    def test_outcomes(self):
        cases = {("Rejected", "2026-12-10"): tracker.REJECTED, ("Ghosted", "2026-12-10"): tracker.NO_REPLY,
                 ("Applied", "2026-11-23"): tracker.NO_REPLY, ("Applied", "2026-11-24"): tracker.WAITING,
                 ("Offer", "2026-12-10"): tracker.INTERVIEW, ("To apply", "2026-12-10"): None, ("Withdrawn", "2026-10-10"): None}
        for (stage, applied_on), want in cases.items():
            with self.subTest(stage=stage, applied_on=applied_on):
                self.assertEqual(tracker.outcome(app("Acme", stage, applied_on=applied_on), {}, TODAY), want)

    def test_an_unreadable_tracker_never_costs_the_run(self):
        with patch.object(tracker, "read_applications", side_effect=tracker.TrackerError("HTTP 404")), \
                self.assertLogs(run_pipeline.log, "WARNING"):
            run_pipeline.record_application_stages()


class ReportTests(_Files):
    def test_titles_are_cut_from_the_trackers_notes(self):
        for role, title in {"Sr. Software Engineer - MarTech (Remote), MarTech team": "Sr. Software Engineer - MarTech",
                            "Frontend Engineer, R30471 — Growth org; reports to": "Frontend Engineer, R30471",
                            "Web Engineer. Remote, US": "Web Engineer", "": "", None: ""}.items():
            with self.subTest(role=role):
                self.assertEqual(outcomes.role_title(role), title)

    def joined(self, role, *synced, company="Acme", applied_on="2026-12-10"):
        synced = [{"company": "Acme", "synced_at": "2026-12-08T02:00:00", **s} for s in synced]
        found = outcomes.synced_role(app(company, "Applied", role, applied_on=applied_on),
                                     {outcomes.company_key("Acme"): synced}, {outcomes.company_key("Acme"): "Acme"})
        return found and found["title"]

    def test_an_application_is_matched_to_the_role_it_was_for(self):
        self.assertEqual(self.joined("Frontend Engineer, Communication squad", {"title": "Growth Engineer"},
                                     {"title": "Front-End Engineer"}), "Front-End Engineer")
        # Another role at the same company, one sent after the application, and one sent long before
        self.assertIsNone(self.joined("Frontend Software Engineer, Personal Loans",
                                      {"title": "Senior Software Engineer, Unsecured Installments"}))
        self.assertIsNone(self.joined("Growth Engineer", {"title": "Growth Engineer"}, applied_on="2026-12-01"))
        self.assertIsNone(self.joined("Growth Engineer", {"title": "Growth Engineer", "synced_at": "2026-06-01T02:00:00"}))
        self.assertIsNone(self.joined("Growth Engineer", {"title": "Growth Engineer"}, company="Globex"))

    def test_the_report_counts_and_withholds_rates_from_small_groups(self):
        apps = [*(app(f"Co {n}", "Rejected", "Frontend Engineer", applied_on="2026-12-10") for n in range(9)),
                app("Hit", "Recruiter screen", "Frontend Engineer"), app("Full", "Rejected", "Full Stack Engineer"),
                app("Inbound", "Offer", "Full Stack Engineer", source="Recruiter inbound"),
                app("New", "Applied", "Frontend Engineer", applied_on="2026-12-13"), app("Not yet", "To apply")]
        synced = [{"company": "Co 1", "title": "Frontend Engineer", "synced_at": "2026-12-09T02:00:00", "score": 92,
                   "posted": "2026-10-01", "priority": "Growth: funnel", "source": "indeed"}]
        text = outcomes.report(apps, {}, synced, TODAY)
        self.assertIn("13 applications: 2 reached an interview, 10 rejected, 0 without a reply, 1 still waiting", text)
        rows = {" ".join(line.split()[:-6]): line.split()[-6:] for line in text.splitlines() if len(line.split()) > 6}
        self.assertEqual(rows["Frontend"], ["10", "1", "9", "0", "1", "10%"])
        self.assertIn("Interviews: Hit (Recruiter screen), Inbound (Offer).", text)
        for shown in ("85%+", "30 days or more", "Indeed"):
            self.assertIn(shown, text)
        full = next(line for line in text.splitlines() if line.startswith("Full"))
        self.assertTrue(full.endswith("too few"), full)

    def test_backfilled_roles_do_not_claim_they_had_no_signals(self):
        synced = [{"company": "Acme", "title": "Engineer", "synced_at": "2026-09-30T02:00:00", "score": 90, "backfilled": True}]
        text = outcomes.report([app("Acme", "Rejected")], {}, synced, TODAY)
        self.assertIn("The 1 of those 1 that the pipeline sent you", text)
        self.assertNotIn("Priority signals", text)

    def test_what_was_turned_down_is_shown_by_match_beside_what_was_applied_to(self):
        def row(n, score, reason, on="2026-12-10"):
            return {"company": f"Co {n}", "score": score, "reason": reason, "on": on}
        rows = [row(1, 75, "Asks for Go"), row(2, 79, ""), row(3, 83, "Hybrid", on="2026-12-12"), row(4, None, "Closed " * 60)]
        text = "\n".join(outcomes.not_a_match_lines(rows, [75, 92, 100, None]))
        self.assertIn("What you turned down (4 roles)", text)
        table = [line.split() for line in text.splitlines() if "%  " in line and line[0].isdigit()]
        self.assertEqual(table, [["100%", "0", "1"], ["90-94%", "0", "1"], ["80-84%", "1", "0"], ["75-79%", "2", "1"]])
        self.assertLess(text.index("Co 3 (83%): Hybrid"), text.index("Co 1 (75%): Asks for Go"))  # the latest first
        self.assertNotIn("Co 2", text)
        self.assertLess(max(map(len, text.splitlines())), 200)

    def test_only_the_latest_reasons_are_listed(self):
        rows = [{"company": f"Co {n}", "score": 75, "reason": "No", "on": "2026-12-10"} for n in range(12)]
        self.assertIn("https://a.example/1: No", "\n".join(outcomes.not_a_match_lines([{"url": "https://a.example/1", "reason": "No"}])))
        self.assertIn("and 2 more in ", "\n".join(outcomes.not_a_match_lines(rows, [])))

    def test_reached_notes_one_clear_row(self):
        rows = [app("Acme", "Rejected", "Growth Engineer — measured on growth"), app("Acme", "Ghosted", "Frontend Engineer; growth org")]
        self.assertIn("Growth Engineer, reached Technical screen", outcomes.note_reached(rows, "ACME", "Technical screen", "growth"))
        self.assertEqual(tracker.outcome(rows[0], tracker.load_stages(), TODAY), tracker.INTERVIEW)
        for args, problem in ((("Acme", "Technical screen"), "pick one with --role"), (("Globex", "Offer"), "0 tracker rows"),
                              (("Acme", "Screened", "growth"), "not one of outcomes.interview_stages")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, problem):
                outcomes.note_reached(rows, *args)

    def run_main(self, *argv, db="db", **read):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(outcomes, "TRACKER_DB_ID", db), patch.object(outcomes, "read_applications", **read), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return outcomes.main(list(argv)), out.getvalue(), err.getvalue()

    def test_the_command(self):
        rows = [app("Old", "Rejected"), app("Newer", "Rejected", applied_on="2026-11-20")]
        self.assertIn("2 applications", self.run_main(return_value=rows)[1])
        self.assertIn("1 applications", self.run_main("--since", "2026-11-01", return_value=rows)[1])
        self.assertIn("tracker_database_id", self.run_main(db="", return_value=rows)[2])
        self.assertNotIn("turned down", self.run_main(return_value=rows)[1])
        passed_over.remember([{"id": "a", "company": "Early", "score": 75, "reason": "Go", "found": "2026-10-05"},
                              {"id": "b", "company": "Later", "score": 75, "reason": "Hybrid", "found": "2026-11-05"}])
        self.assertIn("Early (75%): Go", self.run_main(return_value=rows)[1])
        since = self.run_main("--since", "2026-11-01", return_value=rows)[1]
        self.assertEqual(("Early" in since, "Later (75%): Hybrid" in since), (False, True))
        code, out, err = self.run_main(db="")  # someone without a Notion tracker still sees what they turned down
        self.assertEqual((code, "Early (75%): Go" in out, "Applied to" in out, "tracker_database_id" in err), (1, True, False, True))
        self.assertIn("Early (75%): Go", self.run_main(return_value=[])[1])
        code, _, err = self.run_main(side_effect=tracker.TrackerError("share the tracker"))
        self.assertEqual((code, "share the tracker" in err), (1, True))
        self.assertEqual(self.run_main("--since", "soon", return_value=rows)[0], 2)
        atomic_write_json(tracker.STAGES_PATH, {})


class NewTrackerTests(_Files):
    """A tracker made by `notion-setup --tracker` must be one the report can read, whatever names the config uses."""

    @staticmethod
    def page(schema, n, **values):
        """A Notion page of a database with `schema`, as the API returns it."""
        def prop(name, spec):
            [kind] = spec
            value = values.get(name)
            if kind in ("title", "rich_text"):
                value = [{"plain_text": value}] if value else []
            elif kind == "select":
                value = {"name": value} if value else None
            elif kind == "date":
                value = {"start": value} if value else None
            return {"type": kind, kind: value}
        return {"id": str(n), "created_time": "2026-12-01T00:00:00.000Z",
                "properties": {name: prop(name, spec) for name, spec in schema.items()}}

    def read(self, pages):
        class Reply:
            status_code = 200

            @staticmethod
            def json():
                return {"results": pages, "has_more": False}
        with patch.object(tracker, "notion_post", return_value=Reply), patch.object(tracker, "notion_headers", return_value={}):
            return tracker.read_applications("db")

    def test_every_stage_offered_is_one_the_report_knows(self):
        schema = tracker.database_schema()
        offered = [o["name"] for o in schema["Stage"]["select"]["options"]]
        self.assertEqual((offered[0], offered[1], offered[-1]), ("To apply", "Applied", "Withdrawn"))
        self.assertEqual(len(offered), len(set(offered)))
        rows = self.read([self.page(schema, i, Company=f"Company {i}", Role="Engineer", Stage=stage, Source="Cold apply")
                          for i, stage in enumerate(offered)])
        found = {r["stage"]: tracker.outcome(r, {}, TODAY) for r in rows}
        self.assertEqual(found["Applied"], tracker.WAITING)
        self.assertEqual({s for s, o in found.items() if o == tracker.INTERVIEW}, set(tracker.INTERVIEW_STAGES))
        self.assertEqual({s for s, o in found.items() if o is None}, {"To apply", "Withdrawn"})
        self.assertEqual((found["Rejected"], found["Ghosted"]), (tracker.REJECTED, tracker.NO_REPLY))

    def test_it_uses_the_persons_own_names(self):
        own = {**tracker._CFG, "interview_stages": ["Phone screen", "Offer"], "ignored_stages": []}
        with patch.object(tracker, "PROPERTIES", {**tracker.PROPERTIES, "role": "Position"}), \
                patch.object(tracker, "_CFG", own), patch.object(tracker, "INTERVIEW_STAGES", own["interview_stages"]):
            schema = tracker.database_schema()
            [row] = self.read([self.page(schema, 1, Company="Acme", Position="Designer", Stage="Phone screen")])
        self.assertEqual([o["name"] for o in schema["Stage"]["select"]["options"]],
                         ["Applied", "Phone screen", "Offer", "Rejected", "Ghosted"])
        self.assertEqual((row["role"], row["stage"]), ("Designer", "Phone screen"))

    def test_a_new_empty_tracker_gives_a_report_not_an_error(self):
        out = io.StringIO()
        with patch.object(outcomes, "TRACKER_DB_ID", "db"), patch.object(outcomes, "read_applications", return_value=self.read([])), \
                contextlib.redirect_stdout(out):
            self.assertEqual(outcomes.main([]), 0)
        self.assertTrue(out.getvalue().strip())

    def test_without_a_tracker_it_says_how_to_make_one(self):
        err = io.StringIO()
        with patch.object(outcomes, "TRACKER_DB_ID", ""), contextlib.redirect_stderr(err):
            self.assertEqual(outcomes.main([]), 1)
        self.assertIn("notion-setup --parent PAGE --tracker", err.getvalue())


if __name__ == "__main__":
    unittest.main()
