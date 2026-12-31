"""End-to-end orchestrator: fetch, scrape, evaluate, AI review, .txt export / Obsidian / Notion sync, summary and notification."""
import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from typing import NamedTuple

import requests

from job_search_pipeline import tracker
from job_search_pipeline.ai.budget import SPEND_PATH, Budget, spend_line
from job_search_pipeline.ai.cli import PROVIDER
from job_search_pipeline.careers_check import check_careers_pages
from job_search_pipeline.core import source_history, synced_roles
from job_search_pipeline.core.blocklist import (
    check_state_files,
    is_blocked,
    load_blocklist,
    load_role_blocklist,
)
from job_search_pipeline.core.config import (
    CFG,
    CONFIG_PATH,
    ROOT_DIR,
    display_path,
    get_path,
    load_json,
    short_local_time,
)
from job_search_pipeline.core.errors import DamagedStateFile, OutputFailed
from job_search_pipeline.core.http import log_failure
from job_search_pipeline.core.locks import AlreadyRunning, run_lock
from job_search_pipeline.core.posting_age import days_open, long_open_text
from job_search_pipeline.core.urls import normalize_url
from job_search_pipeline.direct_links import (
    annotate_employer_locations,
    resolve_direct_links,
)
from job_search_pipeline.evaluate import evaluate_jobs
from job_search_pipeline.open_check import drop_closed
from job_search_pipeline.outputs.html_digest import (
    DIGEST_STORE_PATH,
    HTML_DIGEST_ENABLED,
    HTML_DIGEST_PATH,
    HTML_DIGEST_URL,
    update_store,
    write_digest,
)
from job_search_pipeline.outputs.markdown import generate_markdown
from job_search_pipeline.outputs.notion import (
    DEFAULT_DB_ID,
    PENDING_PATH,
    log_run_summary_to_notion,
    match_tally,
    record_run,
    sync_jobs_to_notion,
)
from job_search_pipeline.outputs.obsidian import (
    OBSIDIAN_ENABLED,
    VAULT_PATH,
    log_run_summary_to_obsidian,
    sync_jobs_to_obsidian,
)
from job_search_pipeline.outputs.text_export import (
    TEXT_EXPORT_ENABLED,
    TEXT_EXPORT_PATH,
    export_jobs_to_text,
)
from job_search_pipeline.review import (
    reason_for_notion,
    review_matches,
    scoring_version,
)
from job_search_pipeline.sources.filter import PREFILTER_RULES
from job_search_pipeline.sources.watchlist import WATCHLIST_PATH

log = logging.getLogger("job_search_pipeline.pipeline")

FILTERED_JOBS = get_path("filtered_jobs")
ENRICHED_JOBS = get_path("enriched_jobs")
EVALUATED_JOBS = get_path("evaluated_jobs")
SOURCE_STATS_PATH = get_path("source_stats")

_SOURCES_CFG = CFG["sources"]
_SKILLS_CFG = CFG["skills_and_scoring"]
_NOTIF_CFG = CFG["notifications"]

FEED_STALE_HOURS = int(_SOURCES_CFG["feed_stale_hours"])
FEED_ATS_STALE_DAYS = int(_SOURCES_CFG["feed_ats_stale_days"])
FEED_ATS_MIN_ROWS = 1000  # an ATS with fewer rows can go days without a new posting
_SOURCE_LABELS = [(k, label) for k, label in source_history.SOURCE_LABELS if k != "github_feed"]
PRIORITY_LOW = 2
PRIORITY_DEFAULT = 3
PRIORITY_HIGH = 4
NOTIFY_TOP_MATCHES = 5


def _stale_ats_warnings(feed):
    """A warning per ATS whose newest posting is over FEED_ATS_STALE_DAYS older than the feed itself: the feed goes on
    updating, and keeps the old rows, when it stops reading one ATS."""
    warnings = []
    for ats, seen in sorted((feed.get("ats") or {}).items()):
        try:
            newest = datetime.fromisoformat(seen["newest"])
            behind = datetime.fromisoformat(feed["last_updated"]) - newest
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < FEED_ATS_STALE_DAYS < behind.total_seconds() / 86400 and seen["rows"] >= FEED_ATS_MIN_ROWS:
            warnings.append(f"GitHub feed: no new {ats} postings since {newest:%b %d} (stale upstream?)")
    return warnings


def _feed_warnings(feed):
    warnings = []
    if feed.get("error"):
        warnings.append(f"GitHub feed fetch failed: {feed['error']}")
    if feed.get("failed_chunks"):
        warnings.append(f"GitHub feed: {feed['failed_chunks']} of {feed.get('chunks')} chunks failed to download")
    try:
        updated = datetime.fromisoformat(feed["last_updated"])
        age_hours = (datetime.now(UTC) - updated).total_seconds() / 3600
        if age_hours > FEED_STALE_HOURS:
            warnings.append(f"GitHub feed last updated {age_hours:.0f}h ago (stale upstream?)")
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return warnings + _stale_ats_warnings(feed)


def _short_time(iso):
    """'Nov 24 19:12' in local time for an ISO timestamp, or None."""
    try:
        return short_local_time(datetime.fromisoformat(iso))
    except (TypeError, ValueError):
        return None


def source_health(path=SOURCE_STATS_PATH):
    """One line of per-source counts from the last fetch, plus warnings for sources that look broken or stale."""
    stats = load_json(path)
    if not isinstance(stats, dict):
        return None
    parts, warnings = [], []
    feed = stats.get("github_feed") or {}
    if feed:
        parts.append(f"GitHub feed {feed.get('kept', 0)}")
        warnings.extend(_feed_warnings(feed))
    for key, label in _SOURCE_LABELS:
        s = stats.get(key)
        if s is None:
            continue
        part = f"{label} {s.get('kept', 0)}"
        if s.get("rate_limited"):
            part += f" ({s['rate_limited']} rate-limited)"
        until = _short_time(s.get("cooldown_until"))
        cooling = s.get("cooldown_queries") is not None
        if cooling:
            part += " (cooling down)"
            warnings.append(f"{label} cooling down after a block: skipped all {s['cooldown_queries']} queries"
                            + (f", next try after {until}" if until else ""))
        elif s.get("rate_limited") and (s.get("skipped_queries") or until):
            warnings.append(f"{label} rate-limited: skipped {s.get('skipped_queries', 0)} remaining queries"
                            + (f"; paused until {until}" if until else ""))
        elif s.get("detail_cap_reached"):
            # Expected, not a fault: the cap keeps the site under its block threshold
            part += (f" (job-page cap reached, {s['skipped_queries']} queries left for the next run)"
                     if s.get("skipped_queries") else " (job-page cap reached)")
        parts.append(part)
        if s.get("error"):
            warnings.append(f"{label} fetch {'partly ' if s.get('kept') else ''}failed: {s['error']}")
        elif key in ("linkedin", "indeed", "glassdoor") and not cooling and s.get("raw", 0) == 0:
            warnings.append(f"{label} returned no rows at all (blocked, or jobspy needs an update?)")
    return {"line": "Sources (rows passed filters, before deduplication): " + " · ".join(parts), "warnings": warnings}


def prefilter_drops(path=SOURCE_STATS_PATH):
    """Stage 1 drop counts per source and rule from the last fetch, shaped like evaluate's dropped_by_rule.
    Rows outside the recency window are left out: in the ATS feed they are its whole archive (over a million
    rows a run), which says nothing about whether a filter is too aggressive."""
    stats = load_json(path)
    if not isinstance(stats, dict):
        return []
    drops = []
    for key, label in [("github_feed", "GitHub feed"), *_SOURCE_LABELS]:
        for rule, count in ((stats.get(key) or {}).get("dropped") or {}).items():
            if rule in ("not_recent", "no_url"):
                continue
            drops.append({"rule": rule, "label": PREFILTER_RULES.get(rule, rule), "stage": f"Stage 1 · {label}",
                          "count": count, "examples": []})
    return sorted(drops, key=lambda d: d["count"], reverse=True)


def send_notification(title: str, message: str, priority: int = PRIORITY_DEFAULT, click: str = ""):
    notify_url = os.getenv("NOTIFY_URL") or _NOTIF_CFG["notify_url"]
    if not notify_url:
        return

    headers = {"Title": title, "Priority": str(priority)}
    if click:
        headers["Click"] = click
    try:
        res = requests.post(
            notify_url,
            data=message.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
        if res.status_code == 200:
            print(f"[Notification] Sent: {title}")
        else:
            print(f"[Notification] Not sent: HTTP {res.status_code}")
    except (requests.RequestException, ValueError) as e:  # ValueError: a host name urllib3 refuses
        # The error text holds the URL, and whoever knows an ntfy topic can read it
        log.warning(f"[Notification] Failed to send notification: {type(e).__name__}")


def print_banner(step_name):
    print(f"\n=== {step_name} ===", flush=True)


def run_step(step_name, cmd):
    """Run a stage script as a subprocess; returns True on exit code 0."""
    print_banner(step_name)
    started = time.monotonic()
    res = subprocess.run(cmd, cwd=ROOT_DIR, check=False)
    status = "completed" if res.returncode == 0 else "failed"
    print(f"  {step_name}: {status} in {time.monotonic() - started:.0f}s")
    if res.returncode != 0:
        log.error(f"Error during step '{step_name}' (exit code {res.returncode})")
        return False
    return True


def run_stage_script(args, step_name, cmd):
    """Run a subprocess stage, notifying and exiting the pipeline when it fails."""
    if run_step(step_name, cmd):
        return
    if not args.no_notify:
        send_notification("Job Search Failed", f"{step_name} step failed. Check pipeline logs.", priority=PRIORITY_HIGH)
    sys.exit(1)


COMMANDS_HELP = """commands (before any flags):
  setup                    create config.json with guided questions (setup --help for its flags)
  first-run                a first search over the last 30 days: no Notion, AI review or notification
  rescore                  re-score the postings already fetched, after a skills or scoring edit
  dismiss URL ...          never show these roles (or their reposts) again; --reason TEXT notes why, --undo reverses
  applied URL ...          dismiss them and remember the company as applied to; --undo reverses
  watch URL ...            check a company's own job board on every run; no URL lists them, --remove NAME stops
  sources [--runs N]       rows, matches and blocks per source over the last runs (default 14)
  outcomes [--since DATE]  which kinds of application led to interviews, from your Notion tracker
  notion-setup             create the Notion database (--parent PAGE) or check the one you have (--check);
                           with --tracker, create an application tracker for `outcomes`

first-run and rescore accept the flags below too, e.g. `job-search rescore --min-score 70`."""


def _positive_days(value):
    if not (value.isascii() and value.isdigit() and int(value) > 0):
        raise argparse.ArgumentTypeError(f"expected a whole number of days above 0, got {value!r}")
    return int(value)


def build_parser():
    default_min_score = int(_SKILLS_CFG["min_sync_score"])
    default_review_score = int(_SKILLS_CFG["min_review_score"])

    # No abbreviations: __main__ reads some flags itself, before this, and only knows their full names
    parser = argparse.ArgumentParser(prog="job-search", allow_abbrev=False,
                                     description="End-to-End Automated Job Search Pipeline",
                                     epilog=COMMANDS_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true",
                        help="Check the setup (config, profile, AI reviewer, Notion, Obsidian, outputs) and exit without running")
    parser.add_argument("--explain", metavar="URL", default=None,
                        help="Trace one posting through the filters, rules and score breakdown, then exit")
    parser.add_argument("--calibrate", action="store_true",
                        help="Check the Stage 3 rules and keyword score against the cached AI reviews (no LLM "
                             "calls), then exit")
    parser.add_argument("--auto-calibrate", action="store_true",
                        help="Run the 3-stage calibration agent workflow (Mine -> Propose -> Replay & Verify) "
                             "against cached AI reviews, write config.calibrated.json, then exit")
    parser.add_argument("--calibrate-output", metavar="PATH", default=None,
                        help="With --auto-calibrate: where to write the calibrated config (default config.calibrated.json)")
    parser.add_argument("--holdout", type=float, default=None, metavar="FRACTION",
                        help="With --auto-calibrate: share of cached reviews kept from the agent to verify its "
                             "changes generalize (default 0.3; 0 verifies on the reviews it saw)")
    parser.add_argument("--apply", action="store_true",
                        help="With --auto-calibrate: write verified rule updates directly to config.json")
    parser.add_argument("--triage-model", type=str, default=None,
                        help="Optional lightweight model for Pass-1 triage in Stage 4 AI review (overrides llm_review.triage_model)")
    parser.add_argument("--title", default=None, help="With --explain: the posting's title, for one not seen yet")
    parser.add_argument("--company", default=None, help="With --explain: the company (guessed from the URL otherwise)")
    parser.add_argument("--location", default=None, help="With --explain: the posting's location")
    parser.add_argument("--rescrape", action="store_true",
                        help="With --explain: fetch the description again even if it is saved")
    parser.add_argument("--init-config", nargs="*", metavar="SAMPLE_URL", default=None,
                        help="Draft a config from candidate_profile.md (and up to 3 sample postings you would "
                             "want) with the AI reviewer's CLI, write it to config.draft.json, then exit")
    parser.add_argument("--init-output", metavar="PATH", default=None,
                        help="With --init-config: where to write the draft (default config.draft.json)")
    parser.add_argument("--force", action="store_true", help="With --init-config: overwrite --init-output if it exists")
    parser.add_argument("--lookback-days", type=_positive_days, metavar="N",
                        help="Look back N days for postings this run instead of sources.lookback_days (first-run "
                             "uses 30); postings it finds are kept that long")
    parser.add_argument("--skip-fetch", action="store_true", help="Skip fetching and filtering step")
    parser.add_argument("--skip-scrape", action="store_true", help="Skip batch scraping JD step")
    parser.add_argument("--no-notion", action="store_true", help="Skip syncing to Notion")
    parser.add_argument("--no-notion-log", action="store_true", help="Skip logging run summary to Notion")
    vault = parser.add_mutually_exclusive_group()
    vault.add_argument("--obsidian-vault", type=str, default=None,
                       help="Write new matches as notes in this Obsidian vault (overrides obsidian in config.json)")
    vault.add_argument("--no-obsidian", action="store_true",
                       help="Skip the Obsidian notes even when obsidian.enabled is true in config.json")
    parser.add_argument("--no-obsidian-log", action="store_true", help="Skip writing the run-summary note to Obsidian")
    parser.add_argument("--no-notify", action="store_true", help="Skip sending push notification")
    parser.add_argument("--min-score", type=int, default=default_min_score,
                        help=f"Minimum Match %% to sync to Notion / Obsidian / .txt (default: {default_min_score})")
    parser.add_argument("--review-min-score", type=int, default=default_review_score,
                        help=f"Minimum keyword score for the AI review (default: {default_review_score})")
    parser.add_argument("--no-llm-review", action="store_true",
                        help="Skip the AI review of matches against candidate_profile.md")
    parser.add_argument("--md-output", type=str, default=None, help="Optional path to save Markdown summary")
    txt = parser.add_mutually_exclusive_group()
    txt.add_argument("--txt-output", type=str, default=None,
                     help="Append new matches to this .txt file (overrides text_export in config.json)")
    txt.add_argument("--no-txt-export", action="store_true",
                     help="Skip the .txt export even when text_export.enabled is true in config.json")
    page = parser.add_mutually_exclusive_group()
    page.add_argument("--html-output", type=str, default=None,
                      help="Write the HTML digest to this path (overrides html_digest in config.json)")
    page.add_argument("--no-html", action="store_true",
                      help="Skip the HTML digest even when html_digest.enabled is true in config.json")
    return parser


def parse_args(argv=None):
    return build_parser().parse_args(argv)


def text_export_path(args):
    """Where to append this run's matches as text, or None when the export is off."""
    if args.txt_output:
        return args.txt_output
    if TEXT_EXPORT_ENABLED and not args.no_txt_export:
        return TEXT_EXPORT_PATH
    return None


def obsidian_vault(args):
    """The Obsidian vault to write this run's notes into, or None when that output is off."""
    if args.obsidian_vault:
        return os.path.expanduser(args.obsidian_vault)
    if OBSIDIAN_ENABLED and not args.no_obsidian:
        return VAULT_PATH or None
    return None


def html_digest_path(args):
    """Where to write this run's HTML digest, or None when it is off."""
    if args.html_output:
        return args.html_output
    if HTML_DIGEST_ENABLED and not args.no_html:
        return HTML_DIGEST_PATH
    return None


def drop_blocklisted(eval_results):
    """Drop already-synced or dismissed roles before they cost an AI review."""
    blocked_urls, blocked_roles = load_blocklist(), load_role_blocklist()
    top_matches = eval_results.get("top_matches", [])
    kept = [j for j in top_matches if not is_blocked(j, blocked_urls, blocked_roles)]
    if len(top_matches) > len(kept):
        print(f"Dropped {len(top_matches) - len(kept)} match(es) already synced, exported or dismissed.")
    eval_results["top_matches"] = kept


def ai_review(eval_results, min_score, triage_model=None):
    """Re-grade top matches against candidate_profile.md; AI-skipped roles move to eval_results['ai_skipped']."""
    print_banner(f"AI Review ({PROVIDER})")
    started = time.monotonic()
    spend = {}
    top_matches, ai_skipped = review_matches(eval_results["top_matches"], ENRICHED_JOBS, min_score=min_score,
                                             stats=spend, triage_model=triage_model)
    if spend.get("skipped"):
        eval_results["ai_review_skipped"] = spend.pop("skipped")
    elif spend:
        eval_results["ai_spend"] = spend
    print(f"  AI Review: completed in {time.monotonic() - started:.0f}s")
    for job in top_matches:
        if job.get("verdict") or job.get("review_failed"):
            job["keyword_reason"] = job.get("reason", "")
            job["reason"] = reason_for_notion(job)
    eval_results["top_matches"] = top_matches
    eval_results["ai_skipped"] = ai_skipped


def write_markdown(eval_results, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(generate_markdown(eval_results))
    print(f"\nSaved Markdown evaluation table to: {display_path(path)}")


def track_matches(eval_results, synced_urls, exported_urls, obsidian_urls=()):
    """Merge this run's matches into the match store (the digest's, kept even with the page off) and flag each
    match `new` when no earlier run had it (a repost of a stored role is not new), or an output took it this
    run. Returns (store, now)."""
    before = load_json(DIGEST_STORE_PATH, default={})
    before = set(before) if isinstance(before, dict) else set()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    store = update_store(eval_results, synced_urls, exported_urls, now=now, obsidian_urls=obsidian_urls)
    sent = {normalize_url(u) for u in [*synced_urls, *exported_urls]}
    for job in eval_results.get("top_matches", []):
        if job.get("url"):
            key = normalize_url(job["url"])
            rec = store.get(key) or {}
            job["new"] = key in sent or (key not in before and not rec.get("previous_urls"))
    return store, now


def _new_matches(eval_results):
    """Matches flagged new by track_matches. One it never saw (a caller that skips it) counts as new."""
    return [j for j in eval_results["top_matches"] if j.get("new", True)]


def _tally_lines(eval_results, synced_urls, exported_urls, notion_enabled, min_score, obsidian_urls):
    """The notification's counts: what is open, what is new, what was written where and what was held or dropped."""
    top_matches, new = eval_results["top_matches"], _new_matches(eval_results)
    tally = match_tally(top_matches, min_score)
    lines = [f"{len(top_matches)} open match(es), {tally['at_threshold']} at {min_score}%+"
             + (f" ({len(synced_urls)} synced to Notion)." if notion_enabled else ".")]
    if top_matches and len(new) < len(top_matches):
        lines.append(f"{len(new)} new since the last run; {len(top_matches) - len(new)} still open from earlier runs."
                     if new else "Nothing new since the last run.")
    deferred = sum(1 for j in top_matches if j.get("review_deferred"))
    counted = (
        (len(obsidian_urls), "new note(s) added to Obsidian."),
        (len(exported_urls), "new match(es) exported to text file."),
        (tally["held"] - deferred, "held back: AI review failed, will retry next run."),
        (deferred, "held back: AI review budget cap reached, will review next run."),
        (tally["third_party"], "from third-party posters (agency/recruiter/aggregator)."),
        (len(eval_results.get("manual_reviews", [])), "manual review(s) needed."),
        (len(eval_results.get("ai_skipped", [])), "filtered out by AI review."),
        (len(eval_results.get("location_filtered", [])), "dropped for onsite/hybrid/ineligible location wording."),
    )
    return lines + [f"{count} {what}" for count, what in counted if count]


def _match_lines(eval_results):
    """The notification's list of the top new matches, or nothing when there are none."""
    new = _new_matches(eval_results)
    if not new:
        return []
    lines = ["", "Top Matches:" if len(new) == len(eval_results["top_matches"]) else "New Matches:"]
    for job in new[:NOTIFY_TOP_MATCHES]:
        flag = " [third-party]" if job.get("third_party") else ""
        if open_for := long_open_text(days_open(job.get("posted"), datetime.now(UTC).isoformat())):
            flag += f" [open {open_for}]"
        lines.append(f"• {job.get('company', 'Unknown')} — {job.get('title', 'Role')} ({job.get('score', 0)}%){flag}")
    return lines


def _notification_title(eval_results, min_score, review_skipped, warnings):
    # Headers must stay ASCII: requests encodes them as latin-1
    top_matches = eval_results["top_matches"]
    at_threshold = match_tally(top_matches, min_score)["at_threshold"]
    new_at = match_tally(_new_matches(eval_results), min_score)["at_threshold"]
    if not top_matches:
        title = "Job Search Complete: No Matches"
    elif new_at:
        title = f"Job Search: {new_at} New Match(es) at {min_score}%+"
    elif at_threshold:
        title = f"Job Search: No New Matches at {min_score}%+ ({at_threshold} still open)"
    else:
        title = f"Job Search: No New Matches at {min_score}%+ ({len(top_matches)} below)"
    return (title + (" (output failed)" if eval_results.get("output_failures") else "")
            + (" (AI review skipped)" if review_skipped else "") + (" (source warning)" if warnings else ""))


def notify_results(eval_results, synced_urls, exported_urls, health, notion_enabled, min_score=80, digest_path=None,
                   obsidian_urls=()):
    warnings = health["warnings"] if health else []
    review_skipped = eval_results.get("ai_review_skipped")
    lines = _tally_lines(eval_results, synced_urls, exported_urls, notion_enabled, min_score, obsidian_urls)
    if eval_results.get("ai_spend"):
        lines.append(spend_line(eval_results["ai_spend"]))
    if digest_path and not HTML_DIGEST_URL:
        lines.append(f"Digest: {digest_path}")
    problems = [*eval_results.get("output_failures", []), *([review_skipped] if review_skipped else []), *warnings]
    if problems:
        lines += ["", *(f"⚠️ {w}" for w in problems)]
    lines += _match_lines(eval_results)

    # Nothing new and nothing wrong: still sent, so a silent run is noticed, but at low priority (no sound on ntfy)
    priority = PRIORITY_HIGH if problems else PRIORITY_DEFAULT if _new_matches(eval_results) else PRIORITY_LOW
    send_notification(_notification_title(eval_results, min_score, review_skipped, warnings), "\n".join(lines),
                      priority=priority, click=HTML_DIGEST_URL if digest_path else "")


def step(name, enabled, skip_note="", banner_note="", banner=True):
    """Print the step's banner (unless the step prints its own) and return True, or print that it was
    skipped and return False."""
    if not enabled:
        print(f"  {name}: skipped{skip_note}.")
    elif banner:
        print_banner(name + banner_note)
    return enabled


def record_source_health(eval_results):
    """Attach this run's Stage 1 drops and source health to the results, print it and return it."""
    eval_results["prefilter_drops"] = prefilter_drops()
    health = source_health()
    if health:
        eval_results["source_health"] = health
        print(health["line"])
        for w in health["warnings"]:
            log.warning(w)
    return health


def record_source_history(eval_results, min_score):
    """Append this run's per-source rows and matches to the source history (`job-search sources` reads it)."""
    stats = load_json(SOURCE_STATS_PATH)
    if not isinstance(stats, dict):
        return
    enriched = load_json(ENRICHED_JOBS, default=[])
    entry = source_history.run_entry(stats, eval_results.get("top_matches", []), eval_results.get("ai_skipped", []),
                                     enriched if isinstance(enriched, list) else [], min_score,
                                     datetime.now(UTC).isoformat(timespec="seconds"))
    source_history.record(entry)


def record_synced_roles(matches, delivered):
    """Keep what is known now about each role an output took this run: `job-search outcomes` needs it long after the
    fetch files have forgotten the role. A failure here never costs the run."""
    if not any(delivered):
        return
    enriched = load_json(ENRICHED_JOBS, default=[])
    try:
        synced_roles.record(matches, delivered._asdict(), enriched if isinstance(enriched, list) else [],
                            datetime.now(UTC).isoformat(timespec="seconds"), scoring=scoring_version())
    except OSError as e:
        log.warning(f"Could not record the synced roles: {e}")


def record_application_stages():
    """Note the interview stages the application tracker shows today, before a rejection replaces them."""
    try:
        if changed := tracker.remember_stages(tracker.read_applications()):
            print(f"Noted {changed} application(s) at a new interview stage.")
    except Exception as e:  # the tracker only feeds `job-search outcomes`
        log_failure(log, "Could not read the application tracker", e)


FEW_MATCHES = 5
NEAR_MISS_HINTS = 5


def few_matches_hint(eval_results):
    """Lines saying why postings were dropped, for a run with fewer than FEW_MATCHES matches; else []."""
    if len(eval_results["top_matches"]) >= FEW_MATCHES:
        return []
    drops = eval_results.get("dropped_by_rule") or []
    near_misses = eval_results.get("title_near_misses") or []
    lines = ["Few matches. The rules that dropped the most postings:"] if drops else []
    for d in drops[:3]:
        lines.append(f"  {d['count']:,} × {d.get('label') or d['rule']}")
        # A job board's search returns many unrelated titles: show the title drop that fits best, not the first one
        ex = near_misses[0] if d["rule"] == "title" and near_misses else (d.get("examples") or [None])[0]
        if ex:
            lines.append(f"      e.g. {ex.get('company')} · {ex.get('title')}: {ex.get('url')}")
    if near_misses:
        lines.append("Postings that fit your skills but not your titles (add a title you want with "
                     "uv run job-search setup --add-titles ...):")
        lines += [f"  {e['score']}% · {e.get('company')} · {e.get('title')}: {e.get('url')}"
                  for e in near_misses[:NEAR_MISS_HINTS]]
    lines.append("See why any posting was dropped: uv run job-search --explain 'URL'. Missing title spellings and "
                 "too few skills are the usual causes: uv run job-search setup --add-titles ... / --add-skills ...")
    return lines


def print_match_summary(eval_results, min_score):
    matches = eval_results["top_matches"]
    tally = match_tally(matches, min_score)
    deferred = sum(1 for j in matches if j.get("review_deferred"))
    print(f"\nOpen matches: {len(matches)}")
    held = tally["held"] - deferred
    details = [f"{tally['at_threshold']} at {min_score}%+"]
    details += [f"{held} held for a failed AI review"] if held else []
    details += [f"{deferred} held by the AI review budget"] if deferred else []
    details += [f"{tally['third_party']} from third-party posters"] if tally["third_party"] else []
    print("  " + "; ".join(details))
    print(f"Manual reviews needed: {len(eval_results.get('manual_reviews', []))}")
    for line in few_matches_hint(eval_results):
        print(line)


def fetch_and_scrape(args):
    """Stages 1 and 2, each in a process of its own: postings into FILTERED_JOBS, descriptions into ENRICHED_JOBS."""
    if step("Fetch & Filter", not args.skip_fetch, banner=False):
        run_stage_script(args, "Fetch & Filter", [sys.executable, "-m", "job_search_pipeline.sources.filter"])
    if step("Batch Scrape JDs", not args.skip_scrape, banner=False):
        run_stage_script(args, "Batch Scrape JDs",
                         [sys.executable, "-m", "job_search_pipeline.scrape", FILTERED_JOBS, ENRICHED_JOBS])


def evaluate_and_review(args):
    """Stages 3 and 4: (evaluation results with the AI's verdicts applied, source health or None)."""
    print_banner("Evaluate Matches")
    started = time.monotonic()
    eval_results = evaluate_jobs(ENRICHED_JOBS, EVALUATED_JOBS)
    print(f"  Evaluate Matches: completed in {time.monotonic() - started:.0f}s")
    eval_results.setdefault("top_matches", [])
    health = None if args.skip_fetch else record_source_health(eval_results)
    drop_blocklisted(eval_results)
    if not args.skip_scrape:  # `rescore` works from the saved postings, without the network
        drop_closed(eval_results, ENRICHED_JOBS)

    if step("AI Review", not args.no_llm_review, " (--no-llm-review flag passed)", banner=False):
        # Job boards can mislabel the location; the employer's own posting is the reviewer's tiebreaker
        if found := annotate_employer_locations(eval_results["top_matches"], args.review_min_score):
            print(f"Read the employer's own posting location for {found} job-board match(es).")
        ai_review(eval_results, args.review_min_score, triage_model=args.triage_model)
    print_match_summary(eval_results, args.min_score)
    return eval_results, health


def attempt(name, failures, write, *args, **kwargs):
    """write(*args, **kwargs), or None when it fails, with a line about it added to `failures`: one broken output (a
    missing token, a full disk) must not cost the run its others. A damaged state file still stops the run."""
    try:
        return write(*args, **kwargs)
    except DamagedStateFile:
        raise
    except OutputFailed as e:  # the message says it all: no traceback
        log.warning(f"{name} failed: {e}")
        failures.append(f"{name} failed: {e}")
        return None
    except Exception as e:
        log_failure(log, f"{name} failed", e)
        failures.append(f"{name} failed: {type(e).__name__}: {e}")
        return None


class Delivered(NamedTuple):
    """The URLs each output wrote this run."""
    txt: list
    obsidian: list
    notion: list


def deliver(args, matches, txt_path, vault, notion_active, failures):
    """Stage 5: export to .txt / Obsidian / Notion. Each output skips what it already wrote, and a role is
    blocklisted once every output has it, so one that fails on one output is retried there next run without being
    written again to the others. An output that is set up but skipped this run (`rescore` skips Notion) counts too."""
    active_sinks = {name for name, on in (("txt", txt_path or TEXT_EXPORT_ENABLED),
                                          ("obsidian", vault or (OBSIDIAN_ENABLED and VAULT_PATH)),
                                          ("notion", notion_active or DEFAULT_DB_ID)) if on}
    min_score = f" (Min Score: {args.min_score}%)"
    exported_urls, obsidian_urls, synced_urls = [], [], []
    if step(name := "Export to Text File", bool(txt_path), banner_note=min_score):
        exported_urls = attempt(name, failures, export_jobs_to_text, matches, txt_path, min_score=args.min_score,
                                active_sinks=active_sinks) or []
    if step(name := "Write Notes to Obsidian", bool(vault), banner_note=min_score):
        obsidian_urls = attempt(name, failures, sync_jobs_to_obsidian, matches, vault, min_score=args.min_score,
                                active_sinks=active_sinks) or []
    notion_skip = " (--no-notion flag passed)" if args.no_notion else " (no Notion database_id configured)"
    if step(name := "Batch Sync to Notion", notion_active, notion_skip, min_score):
        synced = attempt(name, failures, sync_jobs_to_notion, matches, min_score=args.min_score,
                         active_sinks=active_sinks)
        if synced is not None:
            synced_urls = synced
            print(f"Successfully synced {len(synced_urls)} new prospect(s) to Notion.")
    return Delivered(exported_urls, obsidian_urls, synced_urls)


def write_reports(args, eval_results, delivered, vault, notion_active, failures):
    """The match store (what is new this run), HTML digest, Markdown summary and Notion / Obsidian run logs.
    Returns the digest's path, or None when it is off or could not be written."""
    exported = [*delivered.txt, *delivered.obsidian]
    store, now = track_matches(eval_results, delivered.notion, exported, delivered.obsidian)
    digest_path = html_digest_path(args)
    if step(name := "Write HTML Digest", bool(digest_path)):
        digest_path = attempt(name, failures, write_digest, eval_results, delivered.notion, exported, digest_path,
                              min_score=args.min_score, spend=eval_results.get("ai_spend"), store=store, now=now)
    if args.md_output:
        attempt("Write Markdown Summary", failures, write_markdown, eval_results, args.md_output)

    notion_log = notion_active and not args.no_notion_log
    obsidian_log = bool(vault) and not args.no_obsidian_log
    # Record the run once, so the shared run history gets one entry however many logs are written
    history = (record_run(eval_results, delivered.notion or delivered.obsidian, args.min_score)
               if notion_log or obsidian_log else None)
    if step(name := "Log Run Summary to Notion", notion_log):
        attempt(name, failures, log_run_summary_to_notion, eval_results, delivered.notion, min_score=args.min_score,
                history=history)
    if step(name := "Log Run Summary to Obsidian", obsidian_log):
        attempt(name, failures, log_run_summary_to_obsidian, eval_results, delivered.obsidian,
                min_score=args.min_score, history=history, vault_path=vault)
    return digest_path


def run(args):
    notion_active = not args.no_notion and bool(DEFAULT_DB_ID)
    check_state_files(*([] if args.skip_fetch else [WATCHLIST_PATH]), *([PENDING_PATH] if notion_active else []),
                      *([] if args.no_llm_review else [SPEND_PATH]))
    if not args.no_llm_review:
        Budget()  # an unreadable spending cap stops the run here, not after the fetch
    fetch_and_scrape(args)
    eval_results, health = evaluate_and_review(args)
    matches = eval_results["top_matches"]
    # Before direct links re-point job-board URLs: matches are attributed to a source by their fetched URL
    if health is not None:
        record_source_history(eval_results, args.min_score)
    # Glassdoor (resolve_direct_hosts) links on roles about to be written point at the employer's posting
    if resolve_direct_links(matches, args.min_score):
        print("Re-pointed job-board links at the employer's posting (see [direct links] above).")
    checked, confirmed = check_careers_pages(matches, args.min_score)
    if checked:
        print(f"Checked {checked} role(s) on the company's careers page: {confirmed} listed there.")

    vault = obsidian_vault(args)
    failures = eval_results["output_failures"] = []  # the same list, so the digest and the alert show them
    delivered = deliver(args, matches, text_export_path(args), vault, notion_active, failures)
    record_synced_roles(matches, delivered)
    if notion_active and tracker.TRACKER_DB_ID:
        record_application_stages()
    digest_path = write_reports(args, eval_results, delivered, vault, notion_active, failures)
    if not args.no_notify:
        notify_results(eval_results, delivered.notion, delivered.txt, health, notion_enabled=notion_active,
                       min_score=args.min_score, digest_path=digest_path, obsidian_urls=delivered.obsidian)
    if failures:
        print(f"\nPipeline finished, but {len(failures)} output(s) failed:")
        for failure in failures:
            print(f"  {failure}")
        sys.exit(1)
    print("\nPipeline complete.")


def main(argv=None):
    args = parse_args(argv)
    if args.check:
        from job_search_pipeline.commands.check import run_checks
        sys.exit(run_checks())
    if args.explain:
        from job_search_pipeline.commands.explain import explain
        sys.exit(explain(args.explain, title=args.title, company=args.company, location=args.location,
                         rescrape=args.rescrape))
    if args.calibrate:
        from job_search_pipeline.commands.calibrate import calibrate
        sys.exit(calibrate())
    if args.auto_calibrate:
        from job_search_pipeline.commands.calibrate import auto_calibrate
        sys.exit(auto_calibrate(output=args.calibrate_output, apply_in_place=args.apply,
                                 **({} if args.holdout is None else {"holdout": args.holdout})))
    if args.init_config is not None:
        from job_search_pipeline.commands.init_config import init_config
        sys.exit(init_config(args.init_config, output=args.init_output, force=args.force))
    if not os.path.exists(CONFIG_PATH):
        sys.exit(f"No config found at {CONFIG_PATH}. Run `uv run job-search setup` to create one, "
                 "then run `uv run job-search --check`.")
    try:
        with run_lock():
            run(args)
    except AlreadyRunning:
        # Not an error: cron and a manual run overlapping is expected, and the running one finishes the job
        print(f"Job search already running; skipping ({datetime.now():%Y-%m-%d %H:%M:%S}).")
        sys.exit(0)
    except Exception as e:
        if not args.no_notify:
            send_notification("Job Search Failed", f"Pipeline crashed: {e}. Check pipeline logs.",
                              priority=PRIORITY_HIGH)
        raise


if __name__ == "__main__":
    main()
