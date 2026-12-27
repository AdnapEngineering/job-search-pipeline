"""`job-search outcomes`: which kinds of application led to interviews.

Reads the person's application tracker in Notion (see tracker.py) and joins it with the roles the pipeline sent them
(core/synced_roles.py). Groups are often tiny, so every line shows its counts, and a rate only when there are enough.
"""
import argparse
import difflib
import re
import sys
import textwrap
from collections import Counter, defaultdict
from datetime import UTC, date, datetime

from job_search_pipeline.core import passed_over, synced_roles
from job_search_pipeline.core.blocklist import company_key, company_match, role_key
from job_search_pipeline.core.config import CFG, display_path
from job_search_pipeline.core.posting_age import days_open
from job_search_pipeline.core.source_history import SOURCE_LABELS
from job_search_pipeline.rules.scoring import role_group
from job_search_pipeline.tracker import (
    INTERVIEW,
    INTERVIEW_STAGES,
    NO_REPLY,
    NO_REPLY_DAYS,
    REJECTED,
    TRACKER_DB_ID,
    WAITING,
    TrackerError,
    furthest_stage,
    load_stages,
    outcome,
    read_applications,
    remember_stages,
)

COLD_SOURCES = set(CFG["outcomes"]["cold_sources"] or [])
MIN_GROUP = int(CFG["outcomes"]["min_group"])
MATCH_WINDOW_DAYS = 90  # a role sent longer ago than this is not what was applied to
SAME_TITLE = 0.8  # on 85 real pairs, the different roles at one company all fell below this
REASONS_SHOWN = 10
OTHER, UNKNOWN = "Other titles", "Not recorded"
_SOURCE_LABEL = dict(SOURCE_LABELS)


def parse_args(argv):
    parser = argparse.ArgumentParser(prog="job-search outcomes",
                                     description="Which kinds of application led to interviews, from your Notion tracker.")
    parser.add_argument("--since", type=date.fromisoformat, metavar="DATE", help="Only applications from this day on (YYYY-MM-DD)")
    parser.add_argument("--reached", nargs=2, metavar=("COMPANY", "STAGE"),
                        help="Note that an application reached a stage the tracker no longer shows, e.g. a rejection after a screen")
    parser.add_argument("--role", metavar="TEXT", help="With --reached: words from the job title, when the company has more than one row")
    args = parser.parse_args(argv)
    if args.role and not args.reached:
        parser.error("--role goes with --reached")
    return args


def role_title(role):
    """The job title at the start of a tracker's role text, which often goes on with the team, the pay and so on."""
    return re.split(r"—|\(|;|\n|(?<!\b[SJ]r)\. ", role or "", maxsplit=1)[0].strip(" ,.-–")[:100]


def _title_likeness(a, b):
    """How alike two job titles are, from 0 to 1. One that only adds a team to the other ("Frontend Engineer" /
    "Frontend Engineer, Communication squad") is at least SAME_TITLE."""
    a, b = (role_key("x", t).partition("|")[2] for t in (a, b))
    if not a or not b:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    return max(ratio, SAME_TITLE) if a.startswith(b) or b.startswith(a) else ratio


def synced_role(application, by_company, names):
    """The recorded role `application` was for, or None: the same company and title, sent before the application and
    not long before. Another role at the company doesn't count."""
    key, _ = company_match(application["company"], names)
    applied, title = application["applied_on"], role_title(application["role"])
    near = [(_title_likeness(title, r.get("title")), str(r.get("synced_at")), n, r)
            for n, r in enumerate(by_company.get(key, [])) if str(r.get("synced_at"))[:10] <= applied
            and (days_open(r.get("synced_at"), applied) or 0) <= MATCH_WINDOW_DAYS]
    best = max(near, default=None)
    return best[3] if best and best[0] >= SAME_TITLE else None


def _match_band(role):
    score = role.get("score")
    if score is None:
        return UNKNOWN
    return next((f"{low}%+" if low == 85 else f"{low}-{low + 9}%" for low in (85, 75, 65) if score >= low), "Under 65%")


def _age_band(role):
    days = days_open(role.get("posted"), role.get("synced_at") or "")
    if days is None:
        return UNKNOWN
    return "Under 7 days" if days < 7 else "7-29 days" if days < 30 else "30 days or more"


def table(title, groups, order=()):
    """The lines of one breakdown. `groups` is {name: [outcome, ...]}; the biggest group comes first unless `order` says."""
    place = {name: i for i, name in enumerate(order)}
    rows = []
    for name, results in sorted(groups.items(), key=lambda kv: (place.get(kv[0], len(place)), kv[0] == UNKNOWN, -len(kv[1]))):
        n = Counter(results)
        decided = n[INTERVIEW] + n[REJECTED] + n[NO_REPLY]
        rate = f"{n[INTERVIEW] / decided:.0%}" if decided >= MIN_GROUP else "too few" if decided else "-"
        rows.append([name, decided, n[INTERVIEW], n[REJECTED], n[NO_REPLY], n[WAITING], rate])
    cols = [title, "Decided", "Interview", "Rejected", "No reply", "Waiting", "Rate"]
    widths = [max(len(str(r[i])) for r in [cols, *rows]) for i in range(len(cols))]
    return ["", *("  ".join(str(v).ljust(w) if i == 0 else str(v).rjust(w) for i, (v, w) in enumerate(zip(r, widths, strict=True)))
                  for r in [cols, *rows])]


def _score_step(score):
    """The five points a Match % falls in ("75-79%"): the AI's grades move it in steps of about 8, so 75% and 83% are
    different verdicts that one wider band would merge."""
    low = score // 5 * 5
    return "100%" if low >= 100 else f"{low}-{low + 4}%"


def not_a_match_lines(rows, applied_scores=None):
    """The roles turned down, by Match %, and the latest reasons; with `applied_scores`, beside the ones applied to."""
    ticked = Counter(_score_step(r["score"]) for r in rows if r.get("score") is not None)
    applied = Counter(_score_step(s) for s in applied_scores or () if s is not None)
    lines = ["", f"What you turned down ({len(rows)} role{'' if len(rows) == 1 else 's'})"]
    if ticked:
        both = applied_scores is not None
        lines += ["", f"{'Match %':<10}  Turned down" + ("  Applied to" if both else "")]
        lines += [f"{step:<10}  {ticked[step]:>11}" + (f"  {applied[step]:>10}" if both else "")
                  for step in sorted(ticked | applied, key=lambda s: int(re.match(r"\d+", s)[0]), reverse=True)]
        lines += ["", "Applied to counts only roles the pipeline sent you."] if both else []
    if reasons := [r for r in rows if r.get("reason")]:
        reasons.sort(key=lambda r: (r.get("on") or "", r.get("found") or ""), reverse=True)
        lines += ["", "Latest reasons:"]
        for r in reasons[:REASONS_SHOWN]:
            score = f" ({r['score']}%)" if r.get("score") is not None else ""
            lines.append(f"  {r.get('company') or r.get('url') or 'Unknown'}{score}: {textwrap.shorten(r['reason'], 160, placeholder='...')}")
        if len(reasons) > REASONS_SHOWN:
            lines.append(f"  and {len(reasons) - REASONS_SHOWN} more in {display_path(passed_over.PASSED_OVER_PATH)}")
    return lines


def report(applications, stages, synced, today, turned_down=()):
    """The report text."""
    results = [(a, o) for a in applications if (o := outcome(a, stages, today))]
    if not results:
        return "\n".join(["No applications to count yet.", *(not_a_match_lines(turned_down) if turned_down else ())])
    by_source = defaultdict(list)
    for a, o in results:
        by_source[a["source"] or UNKNOWN].append(o)
    n = Counter(o for _, o in results)
    lines = [(f"{len(results)} applications: {n[INTERVIEW]} reached an interview, {n[REJECTED]} rejected, "
              f"{n[NO_REPLY]} without a reply, {n[WAITING]} still waiting (under {NO_REPLY_DAYS} days)."),
             *table("How it started", by_source)]

    cold = [(a, o) for a, o in results if not COLD_SOURCES or a["source"] in COLD_SOURCES]
    names, by_company = {}, defaultdict(list)
    for role in synced:
        if key := company_key(role.get("company")):
            names.setdefault(key, role["company"])
            by_company[key].append(role)
    joined = [(a, o, synced_role(a, by_company, names)) for a, o in cold]
    groups = defaultdict(lambda: defaultdict(list))
    for a, o, role in joined:
        # The posting's own title when the pipeline sent it; the tracker's text is written by hand
        groups["Role type"][role_group((role or {}).get("title") or role_title(a["role"])) or OTHER].append(o)
        groups["Referral"]["Yes" if a["referral"] else "No"].append(o)
        if role:
            groups["Match %"][_match_band(role)].append(o)
            groups["Posting age when sent"][_age_band(role)].append(o)
            signal = UNKNOWN if role.get("backfilled") and not role.get("priority") else "Yes" if role.get("priority") else "No"
            groups["Priority signals"][signal].append(o)
            groups["Found through"][_SOURCE_LABEL.get(role.get("source"), UNKNOWN)].append(o)
    only = f" ({', '.join(sorted(COLD_SOURCES))} only)" if COLD_SOURCES else ""
    lines += ["", f"What you applied to{only}", *table("Role type", groups["Role type"])]
    if len(groups["Referral"]) > 1:
        lines += table("Referral", groups["Referral"])
    sent = [r for _, _, r in joined if r]
    if sent:
        lines += ["", f"The {len(sent)} of those {len(cold)} that the pipeline sent you"]
        lines += table("Match %", groups["Match %"], ("85%+", "75-84%", "65-74%", "Under 65%"))
        for name, order in (("Posting age when sent", ("Under 7 days", "7-29 days", "30 days or more")),
                            ("Priority signals", ("Yes", "No")), ("Found through", ())):
            if set(groups[name]) - {UNKNOWN}:
                lines += table(name, groups[name], order)
        if len({r.get("scoring") for r in sent}) > 1:
            lines += ["", "Match % comes from more than one version of the scoring, so its bands don't compare exactly."]
    if turned_down:
        lines += not_a_match_lines(turned_down, [r.get("score") for r in sent])
    reached = [f"{a['company']} ({furthest_stage(a, stages)})" for a, o in results if o == INTERVIEW]
    lines += ["", f"Interviews: {', '.join(reached) or 'none yet'}.",
              (f"Rate is interviews out of decided applications, shown from {MIN_GROUP} decided. Below that, one answer "
               "would change it too much to mean anything.")]
    return "\n".join(lines)


def note_reached(applications, company, stage, role=""):
    """Note that one application reached `stage`; returns the line to print. Raises ValueError when it isn't clear which."""
    if stage not in INTERVIEW_STAGES:
        raise ValueError(f"{stage!r} is not one of outcomes.interview_stages: {', '.join(INTERVIEW_STAGES)}")
    found = [a for a in applications if company_key(a["company"]) == company_key(company)
             and (role or "").lower() in role_title(a["role"]).lower()]
    if len(found) != 1:
        rows = "".join(f"\n  {a['applied_on']}  {role_title(a['role'])}" for a in found)
        raise ValueError(f"{len(found)} tracker rows match {company!r}" + (f"; pick one with --role:{rows}" if found else ""))
    remember_stages([{**found[0], "stage": stage}])
    return f"Noted: {found[0]['company']}, {role_title(found[0]['role'])}, reached {furthest_stage(found[0], load_stages())}."


def main(argv):
    try:
        args = parse_args(argv)
    except SystemExit as e:  # argparse already printed the usage
        return 2 if e.code else 0
    turned_down = list(passed_over.load().values())
    since = args.since.isoformat() if args.since else ""
    turned_down = [r for r in turned_down if (r.get("found") or r.get("on") or "") >= since]
    if not TRACKER_DB_ID:
        if turned_down and not args.reached:
            print("\n".join(not_a_match_lines(turned_down)[1:]) + "\n")
        print("No application tracker is set up. Create one in Notion with `uv run job-search notion-setup --parent PAGE "
              "--tracker`, or set outcomes.tracker_database_id in config.json to the ID of one you have. See docs/usage.md.",
              file=sys.stderr)
        return 1
    try:
        applications = read_applications()
        if args.reached:
            print(note_reached(applications, *args.reached, role=args.role))
            return 0
    except (TrackerError, ValueError, RuntimeError, OSError) as e:  # RuntimeError: no token; OSError: the network
        print(f"Outcomes: {e}", file=sys.stderr)
        return 1
    remember_stages(applications)
    applications = [a for a in applications if a["applied_on"] >= since]
    print(report(applications, load_stages(), synced_roles.load(), datetime.now(UTC).date().isoformat(), turned_down))
    return 0
