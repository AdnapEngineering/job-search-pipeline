"""End-to-end orchestrator: fetch, scrape, evaluate, AI review, .txt export / Obsidian / Notion sync, summary and notification."""
import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import UTC, datetime

import requests

from job_search_pipeline.core import source_history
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
from job_search_pipeline.core.locks import AlreadyRunning, run_lock
from job_search_pipeline.core.urls import normalize_url
from job_search_pipeline.direct_links import (
    annotate_employer_locations,
    resolve_direct_links,
)
from job_search_pipeline.evaluate import evaluate_jobs, generate_markdown
from job_search_pipeline.outputs.html_digest import (
    DIGEST_STORE_PATH,
    HTML_DIGEST_ENABLED,
    HTML_DIGEST_PATH,
    HTML_DIGEST_URL,
    update_store,
    write_digest,
)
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
    PROVIDER,
    reason_for_notion,
    review_matches,
    spend_line,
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
_SOURCE_LABELS = [(k, label) for k, label in source_history.SOURCE_LABELS if k != "github_feed"]
PRIORITY_LOW = 2
PRIORITY_DEFAULT = 3
PRIORITY_HIGH = 4
NOTIFY_TOP_MATCHES = 5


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
    return warnings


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
            print(f"[Notification] HTTP {res.status_code} from {notify_url}")
    except requests.RequestException as e:
        log.warning(f"[Notification] Failed to send notification: {e}")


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
  first-run                a first search: no Notion, AI review or notification
  rescore                  re-score the postings already fetched, after a skills or scoring edit
  dismiss URL ...          never show these roles (or their reposts) again; --undo reverses
  applied URL ...          dismiss them and remember the company as applied to; --undo reverses
  watch URL ...            check a company's own job board on every run; no URL lists them, --remove NAME stops
  sources [--runs N]       rows, matches and blocks per source over the last runs (default 14)
  notion-setup             create the Notion database (--parent PAGE) or check the one you have (--check)

first-run and rescore accept the flags below too, e.g. `job-search rescore --min-score 70`."""


def build_parser():
    default_min_score = int(_SKILLS_CFG["min_sync_score"])
    default_review_score = int(_SKILLS_CFG["min_review_score"])

    parser = argparse.ArgumentParser(prog="job-search",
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


def track_matches(eval_results, synced_urls, exported_urls):
    """Merge this run's matches into the match store (the digest's, kept even with the page off) and flag each
    match `new` when no earlier run had it (a repost of a stored role is not new), or an output took it this
    run. Returns (store, now)."""
    before = load_json(DIGEST_STORE_PATH, default={})
    before = set(before) if isinstance(before, dict) else set()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    store = update_store(eval_results, synced_urls, exported_urls, now=now)
    sent = {normalize_url(u) for u in [*synced_urls, *exported_urls]}
    for job in eval_results.get("top_matches", []):
        if job.get("url"):
            key = normalize_url(job["url"])
            rec = store.get(key) or {}
            job["new"] = key in sent or (key not in before and not rec.get("previous_urls"))
    return store, now


def notify_results(eval_results, synced_urls, exported_urls, health, notion_enabled, min_score=80, digest_path=None,
                   obsidian_urls=()):
    top_matches = eval_results["top_matches"]
    tally = match_tally(top_matches, min_score)
    # Matches not flagged by track_matches (a caller that skips it) count as new, as before
    new = [j for j in top_matches if j.get("new", True)]
    new_at = match_tally(new, min_score)["at_threshold"]
    manual_reviews = eval_results.get("manual_reviews", [])
    ai_skipped = eval_results.get("ai_skipped", [])
    location_filtered = eval_results.get("location_filtered", [])
    warnings = health["warnings"] if health else []
    review_skipped = eval_results.get("ai_review_skipped")

    lines = [f"{len(top_matches)} open match(es), {tally['at_threshold']} at {min_score}%+"
             + (f" ({len(synced_urls)} synced to Notion)." if notion_enabled else ".")]
    if top_matches and len(new) < len(top_matches):
        lines.append(f"{len(new)} new since the last run; {len(top_matches) - len(new)} still open from earlier runs."
                     if new else "Nothing new since the last run.")
    if obsidian_urls:
        lines.append(f"{len(obsidian_urls)} new note(s) added to Obsidian.")
    if exported_urls:
        lines.append(f"{len(exported_urls)} new match(es) exported to text file.")
    deferred = sum(1 for j in top_matches if j.get("review_deferred"))
    if tally["held"] - deferred:
        lines.append(f"{tally['held'] - deferred} held back: AI review failed, will retry next run.")
    if deferred:
        lines.append(f"{deferred} held back: AI review budget cap reached, will review next run.")
    if tally["third_party"]:
        lines.append(f"{tally['third_party']} from third-party posters (agency/recruiter/aggregator).")
    if manual_reviews:
        lines.append(f"{len(manual_reviews)} manual review(s) needed.")
    if ai_skipped:
        lines.append(f"{len(ai_skipped)} filtered out by AI review.")
    if location_filtered:
        lines.append(f"{len(location_filtered)} dropped for onsite/hybrid/ineligible location wording.")
    if eval_results.get("ai_spend"):
        lines.append(spend_line(eval_results["ai_spend"]))
    if digest_path and not HTML_DIGEST_URL:
        lines.append(f"Digest: {digest_path}")
    if warnings or review_skipped:
        lines.append("")
        lines.extend(f"⚠️ {w}" for w in [*([review_skipped] if review_skipped else []), *warnings])
    if new:
        lines.extend(["", "Top Matches:" if len(new) == len(top_matches) else "New Matches:"])
        for job in new[:NOTIFY_TOP_MATCHES]:
            flag = " [third-party]" if job.get("third_party") else ""
            lines.append(f"• {job.get('company', 'Unknown')} — {job.get('title', 'Role')} ({job.get('score', 0)}%){flag}")

    # Headers must stay ASCII: requests encodes them as latin-1
    if not top_matches:
        title = "Job Search Complete: No Matches"
    elif new_at:
        title = f"Job Search: {new_at} New Match(es) at {min_score}%+"
    elif tally["at_threshold"]:
        title = f"Job Search: No New Matches at {min_score}%+ ({tally['at_threshold']} still open)"
    else:
        title = f"Job Search: No New Matches at {min_score}%+ ({len(top_matches)} below)"
    if review_skipped:
        title += " (AI review skipped)"
    if warnings:
        title += " (source warning)"
    # Nothing new and nothing wrong: still sent, so a silent run is noticed, but at low priority (no sound on ntfy)
    priority = PRIORITY_HIGH if warnings or review_skipped else PRIORITY_DEFAULT if new else PRIORITY_LOW
    send_notification(title, "\n".join(lines), priority=priority, click=HTML_DIGEST_URL if digest_path else "")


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


FEW_MATCHES = 5


def few_matches_hint(eval_results):
    """Lines saying why postings were dropped, for a run with fewer than FEW_MATCHES matches; else []."""
    if len(eval_results["top_matches"]) >= FEW_MATCHES:
        return []
    drops = eval_results.get("dropped_by_rule") or []
    lines = ["Few matches. The rules that dropped the most postings that had a matching title:"] if drops else []
    for d in drops[:3]:
        lines.append(f"  {d['count']:,} × {d.get('label') or d['rule']}")
        ex = (d.get("examples") or [None])[0]
        if ex:
            lines.append(f"      e.g. {ex.get('company')} · {ex.get('title')}: {ex.get('url')}")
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


def run(args):
    notion_active = not args.no_notion and bool(DEFAULT_DB_ID)
    check_state_files(*([] if args.skip_fetch else [WATCHLIST_PATH]), *([PENDING_PATH] if notion_active else []))
    # 1. Fetch and filter (a separate process; writes FILTERED_JOBS)
    if step("Fetch & Filter", not args.skip_fetch, banner=False):
        run_stage_script(args, "Fetch & Filter", [sys.executable, "-m", "job_search_pipeline.sources.filter"])

    # 2. Scrape job descriptions (a separate process; writes ENRICHED_JOBS)
    if step("Batch Scrape JDs", not args.skip_scrape, banner=False):
        run_stage_script(args, "Batch Scrape JDs", [sys.executable, "-m", "job_search_pipeline.scrape", FILTERED_JOBS, ENRICHED_JOBS])

    # 3. Rules and keyword score
    print_banner("Evaluate Matches")
    started = time.monotonic()
    eval_results = evaluate_jobs(ENRICHED_JOBS, EVALUATED_JOBS)
    print(f"  Evaluate Matches: completed in {time.monotonic() - started:.0f}s")
    eval_results.setdefault("top_matches", [])
    health = None if args.skip_fetch else record_source_health(eval_results)
    drop_blocklisted(eval_results)

    # 4. AI review against candidate_profile.md
    if step("AI Review", not args.no_llm_review, " (--no-llm-review flag passed)", banner=False):
        # Job boards can mislabel the location; the employer's own posting is the reviewer's tiebreaker
        if found := annotate_employer_locations(eval_results["top_matches"], args.review_min_score):
            print(f"Read the employer's own posting location for {found} job-board match(es).")
        ai_review(eval_results, args.review_min_score, triage_model=args.triage_model)
    matches = eval_results["top_matches"]
    print_match_summary(eval_results, args.min_score)
    # Before direct links re-point job-board URLs: matches are attributed to a source by their fetched URL
    if health is not None:
        record_source_history(eval_results, args.min_score)

    # Glassdoor (resolve_direct_hosts) links on roles about to be written point at the employer's posting
    if resolve_direct_links(matches, args.min_score):
        print("Re-pointed job-board links at the employer's posting (see [direct links] above).")

    # 5. Export to .txt / Obsidian / Notion. Each output skips what it already wrote, and a role is
    # blocklisted once every active output has it, so one that fails on one output is retried there next
    # run without being written again to the others.
    txt_path, vault = text_export_path(args), obsidian_vault(args)
    active_sinks = {name for name, on in (("txt", txt_path), ("obsidian", vault), ("notion", notion_active)) if on}
    min_score = f" (Min Score: {args.min_score}%)"
    exported_urls, obsidian_urls, synced_urls = [], [], []

    if step("Export to Text File", bool(txt_path), banner_note=min_score):
        exported_urls = export_jobs_to_text(matches, txt_path, min_score=args.min_score,
                                            active_sinks=active_sinks)
    if step("Write Notes to Obsidian", bool(vault), banner_note=min_score):
        obsidian_urls = sync_jobs_to_obsidian(matches, vault, min_score=args.min_score,
                                              active_sinks=active_sinks)
    notion_skip = " (--no-notion flag passed)" if args.no_notion else " (no Notion database_id configured)"
    if step("Batch Sync to Notion", notion_active, notion_skip, min_score):
        synced_urls = sync_jobs_to_notion(matches, min_score=args.min_score, active_sinks=active_sinks)
        print(f"Successfully synced {len(synced_urls)} new prospect(s) to Notion.")

    # 6. Match store (what is new this run), HTML digest, Markdown summary and Notion / Obsidian run logs
    store, now = track_matches(eval_results, synced_urls, [*exported_urls, *obsidian_urls])
    digest_path = html_digest_path(args)
    if step("Write HTML Digest", bool(digest_path)):
        write_digest(eval_results, synced_urls, [*exported_urls, *obsidian_urls], digest_path, min_score=args.min_score,
                     spend=eval_results.get("ai_spend"), store=store, now=now)
    if args.md_output:
        write_markdown(eval_results, args.md_output)

    notion_log = notion_active and not args.no_notion_log
    obsidian_log = bool(vault) and not args.no_obsidian_log
    # Record the run once, so the shared run history gets one entry however many logs are written
    history = record_run(eval_results, synced_urls or obsidian_urls, args.min_score) if notion_log or obsidian_log else None
    if step("Log Run Summary to Notion", notion_log):
        log_run_summary_to_notion(eval_results, synced_urls, min_score=args.min_score, history=history)
    if step("Log Run Summary to Obsidian", obsidian_log):
        log_run_summary_to_obsidian(eval_results, obsidian_urls, min_score=args.min_score, history=history,
                                    vault_path=vault)

    # 7. Push notification
    if not args.no_notify:
        notify_results(eval_results, synced_urls, exported_urls, health, notion_enabled=notion_active,
                       min_score=args.min_score, digest_path=digest_path, obsidian_urls=obsidian_urls)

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
