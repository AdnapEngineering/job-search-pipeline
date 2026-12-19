"""Dynamic Antigravity Workflow: Two-Stage Native Agent Fleet for Stage 4 Job Review.

Replaces single-turn CLI subprocess calls with a schema-validated two-pass agent fleet:
- Pass 1 (Triage Fleet, `flash` model): Screens uncached matches in parallel for hard blockers
  (`hard_reqs == 0`, `logistics_ok == False`, pay below floor, or hidden third-party posters).
- Pass 2 (Deep Rubric Fleet, `inherit` model): Grades survivors on the full 12-point rubric with
  verbatim `evidence_quote` verification, updates `data/review_cache.json` and `data/evaluated_jobs.json`,
  and refreshes `data/digest.html`.

Run via Antigravity `run_workflow`:
    run_workflow(
        ScriptPath="<repo>/workflows/tiered_review_workflow.py",
        Cwd="<repo>",
        Description="Run two-stage parallel agent fleet (Flash triage -> Deep rubric review) on evaluated matches",
    )

Optional `Args`:
    - "min_review_score" (int): minimum keyword score to review (defaults to config skills_and_scoring.min_review_score)
    - "max_jobs" (int): cap number of uncached jobs reviewed in this workflow run (default 25)
    - "triage_model" (str): model tier for Pass 1 ("flash_lite", "flash", "inherit"; default "flash")
    - "deep_model" (str): model tier for Pass 2 ("inherit", "pro", "flash"; default "inherit")
"""
import json
import os
import sys
from datetime import datetime

# The repo root: this file's parent folder, or the working directory when the runner gives no __file__
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if "__file__" in globals() else os.getcwd()
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from job_search_pipeline.ai.cache import (
    archive_postings,
    cache_entry,
    profile_hash,
    save_cache,
    url_key,
)
from job_search_pipeline.ai.cli import DEFAULT_MODEL, PROVIDER
from job_search_pipeline.ai.grading import (
    PROMPT,
    TRIAGE_PROMPT,
    build_prompt,
    parse_triage,
    parse_verdict,
)
from job_search_pipeline.core.config import CFG, atomic_write_json, get_path, load_json
from job_search_pipeline.direct_links import annotate_employer_locations
from job_search_pipeline.outputs.html_digest import (
    HTML_DIGEST_ENABLED,
    HTML_DIGEST_PATH,
    write_digest,
)
from job_search_pipeline.review import (
    apply_results,
    plan_reviews,
    profile_text,
    reason_for_notion,
)

WORKFLOW_ARGS = globals().get("args") or {}
phase = globals().get("phase")
log = globals().get("log")
agent = globals().get("agent")
parallel = globals().get("parallel")
EVALUATED_PATH = get_path("evaluated_jobs")
ENRICHED_PATH = get_path("enriched_jobs")
MIN_REVIEW_SCORE = int(WORKFLOW_ARGS.get("min_review_score") or CFG["skills_and_scoring"]["min_review_score"])
MIN_SYNC_SCORE = int(CFG["skills_and_scoring"]["min_sync_score"])
MAX_JOBS = int(WORKFLOW_ARGS.get("max_jobs") or 25)
TRIAGE_TIER = WORKFLOW_ARGS.get("triage_model") or "flash"
DEEP_TIER = WORKFLOW_ARGS.get("deep_model") or "inherit"

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "hard_reqs": {"type": "integer", "minimum": 0, "maximum": 4},
        "level": {"type": "integer", "minimum": 0, "maximum": 2},
        "logistics_ok": {"type": "boolean"},
        "third_party": {"type": "boolean"},
        "pay_min": {"type": ["number", "null"]},
        "pay_max": {"type": ["number", "null"]},
        "reason": {"type": "string"},
        "blockers": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["hard_reqs", "level", "logistics_ok", "third_party", "reason", "blockers"],
}

DEEP_RUBRIC_SCHEMA = {
    "type": "object",
    "properties": {
        "hard_reqs": {"type": "integer", "minimum": 0, "maximum": 4},
        "core_work": {"type": "integer", "minimum": 0, "maximum": 3},
        "evidence": {"type": "integer", "minimum": 0, "maximum": 3},
        "evidence_quote": {"type": "string"},
        "level": {"type": "integer", "minimum": 0, "maximum": 2},
        "logistics_ok": {"type": "boolean"},
        "third_party": {"type": "boolean"},
        "pay_min": {"type": ["number", "null"]},
        "pay_max": {"type": ["number", "null"]},
        "verdict": {"type": "string", "enum": ["apply", "stretch", "skip"]},
        "reason": {"type": "string"},
        "blockers": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "hard_reqs", "core_work", "evidence", "evidence_quote", "level",
        "logistics_ok", "third_party", "verdict", "reason", "blockers",
    ],
}

async def run_tiered_review():
    phase("1. Load Candidate Profile & Deduplicate Cache")
    eval_results = load_json(EVALUATED_PATH, default={}) or {}
    matches = eval_results.get("top_matches") or []
    profile = profile_text()
    phash = profile_hash(profile, DEFAULT_MODEL, PROVIDER)
    # evaluated_jobs.json is saved before the pipeline looks these up
    annotate_employer_locations(matches, MIN_REVIEW_SCORE)
    # The same plan as the pipeline's own review pass, so both reuse, drop and repeat the same cached reviews
    plan = plan_reviews(matches, ENRICHED_PATH, MIN_REVIEW_SCORE, phash, TRIAGE_TIER)
    cache, results, jd_by_url, salary_by_url = plan.cache, plan.results, plan.jd_by_url, plan.salary_by_url

    todo_valid = [j for j in plan.todo if len(jd_by_url.get(url_key(j)) or "") >= 200]
    deferred = {url_key(j) for j in todo_valid[MAX_JOBS:]}
    batch = todo_valid[:MAX_JOBS]

    log(f"Matches due: {len(plan.due)} | Cache hits: {plan.cache_hits} | Repost hits: {plan.repost_hits} | "
        f"To review now: {len(batch)} (deferred: {len(deferred)})")

    fresh = {}

    if batch:
        # Roles give a number, not the company or title: a posting's own text stays inside the prompt's fence
        phase(f"2. Pass-1 Triage Fleet ({TRIAGE_TIER})")
        triage_replies = await parallel(
            batch,
            lambda job: agent(
                build_prompt(TRIAGE_PROMPT, profile, job, jd_by_url.get(url_key(job)) or "",
                             salary_by_url.get(url_key(job))),
                schema=TRIAGE_SCHEMA,
                role=f"Triage · job {batch.index(job) + 1}",
                model=TRIAGE_TIER,
            ),
        )

        survivors = []
        triaged_out_count = 0
        for job, reply_obj in zip(batch, triage_replies, strict=True):
            key = url_key(job)
            early_skip, _ = parse_triage(json.dumps(reply_obj), salary_by_url.get(key))
            if early_skip is not None:
                fresh[key] = early_skip
                triaged_out_count += 1
            else:
                survivors.append(job)

        log(f"Pass-1 Triage complete: {triaged_out_count} filtered out early, {len(survivors)} advancing to Pass-2.")

        if survivors:
            phase(f"3. Pass-2 Deep Rubric Fleet ({DEEP_TIER})")
            deep_replies = await parallel(
                survivors,
                lambda job: agent(
                    build_prompt(PROMPT, profile, job, jd_by_url.get(url_key(job)) or "",
                                 salary_by_url.get(url_key(job))),
                    schema=DEEP_RUBRIC_SCHEMA,
                    role=f"Deep Review · job {batch.index(job) + 1}",
                    model=DEEP_TIER,
                ),
            )

            for job, reply_obj in zip(survivors, deep_replies, strict=True):
                key = url_key(job)
                jd = jd_by_url.get(key) or ""
                parsed = parse_verdict(json.dumps(reply_obj), jd, salary_by_url.get(key))
                if parsed:
                    fresh[key] = parsed

    phase("4. Persist Cache & Update Evaluated Matches")
    for job in batch:
        key = url_key(job)
        if key in fresh:
            cache[key] = cache_entry(phash, fresh[key], job, jd_by_url.get(key) or "", TRIAGE_TIER)

    results.update(fresh)
    save_cache(cache, phash, changed=bool(fresh or plan.cache_dirty), triage_model=TRIAGE_TIER)
    archive_postings(cache, ENRICHED_PATH)

    kept, skipped, _failed, _hidden = apply_results(matches, results, deferred, MIN_REVIEW_SCORE)
    for job in kept:
        if job.get("verdict") or job.get("review_failed"):
            job["keyword_reason"] = job.get("reason", "")
            job["reason"] = reason_for_notion(job)

    eval_results["top_matches"] = kept
    eval_results["ai_skipped"] = skipped
    atomic_write_json(EVALUATED_PATH, eval_results)

    if HTML_DIGEST_ENABLED:
        write_digest(eval_results, [], [], HTML_DIGEST_PATH, min_score=MIN_SYNC_SCORE)

    apply_matches = [j for j in kept if j.get("verdict") == "apply"]
    stretch_matches = [j for j in kept if j.get("verdict") == "stretch"]
    log(
        f"Fleet review complete ({datetime.now():%Y-%m-%d %H:%M}): "
        f"{len(apply_matches)} APPLY, {len(stretch_matches)} STRETCH, {len(skipped)} SKIP."
    )
    print(json.dumps({
        "reviewed": len(fresh),
        "cache_hits": plan.cache_hits,
        "repost_hits": plan.repost_hits,
        "apply_count": len(apply_matches),
        "stretch_count": len(stretch_matches),
        "skip_count": len(skipped),
        "top_apply": [
            {"company": j.get("company"), "title": j.get("title"), "score": j.get("score"), "url": j.get("url")}
            for j in apply_matches[:10]
        ],
    }, indent=2))


await run_tiered_review()  # noqa: F704
