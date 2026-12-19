"""Second-stage review of keyword-scored matches: asks an LLM via a CLI
to read each JD against `candidate_profile.md` and return apply / stretch / skip
with a structured rubric and reason.

When one job's review fails (timeout, CLI error, unparseable reply) or a budget cap defers it, the job
stays visible with review_failed=True but is held back from Notion, Obsidian and the text export, so it
is retried next run. Only when the whole stage cannot run (no CLI, no candidate_profile.md) do matches
keep their keyword scores, and the run says so loudly.
"""
import json
import logging
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime

from job_search_pipeline.ai.budget import (
    PASS_REVIEW,
    PASS_TRIAGE,
    Budget,
    load_spend,
    spend_line,
    spent_on,
    write_spend,
)
from job_search_pipeline.ai.cache import (
    MIN_JD_CHARS,
    archive_postings,
    cache_entry,
    find_repost,
    jd_matches,
    load_cache,
    location_matches,
    profile_hash,
    save_cache,
    url_key,
    usable,
)
from job_search_pipeline.ai.cli import (
    CLI_NAMES,
    DEFAULT_MODEL,
    PROVIDER,
    cli_path,
    cli_response,
    provider_config,
)
from job_search_pipeline.ai.grading import (
    HIDE_THIRD_PARTY,
    PROMPT,
    TRIAGE_PROMPT,
    build_prompt,
    jd_for_review,
    parse_triage,
    parse_verdict,
    rescored,
)
from job_search_pipeline.core.config import (
    CFG,
    ROOT_DIR,
    get_path,
    load_json,
)
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.core.types import due_for_review

log = logging.getLogger("job_search_pipeline.review")

_LLM_CFG = CFG["llm_review"]

PROFILE_PATH = get_path("candidate_profile")
WORKERS = int(_LLM_CFG["workers"])
THIRD_PARTY_LABEL = "[Third-party poster]"
REVIEW_FAILED_LABEL = "[AI review failed, held for retry]"
REVIEW_DEFERRED_LABEL = "[AI review deferred: budget cap reached, held for next run]"


EXAMPLE_PROFILE_PATH = os.path.join(ROOT_DIR, "candidate_profile.example.md")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->\n?", re.DOTALL)


def profile_text():
    """The profile as sent to the reviewer: HTML comments (notes to the person editing it) are left out."""
    with open(PROFILE_PATH, encoding="utf-8") as f:
        return _HTML_COMMENT_RE.sub("", f.read())


def profile_is_unedited():
    """True when the profile is still a copy of the example, which would grade postings against placeholders."""
    try:
        with open(PROFILE_PATH, encoding="utf-8") as f, open(EXAMPLE_PROFILE_PATH, encoding="utf-8") as g:
            return f.read().strip() == g.read().strip()
    except OSError:
        return False


def scoring_version():
    """Identifies the rubric, profile and model behind a Match %, or '' when the AI review can't run."""
    try:
        return profile_hash(profile_text(), DEFAULT_MODEL, PROVIDER)
    except OSError:
        return ""


TRIAGE_MODEL = (_LLM_CFG.get("triage_model") or "").strip()


def skip_message(provider):
    """Why the AI review did not run, for the notification and digest, or None when it can run."""
    if not cli_path(provider):
        return (f"AI review skipped: the {CLI_NAMES[provider]} CLI for provider {provider!r} was not found, so "
                "matches are ranked on keyword scores only. Install it, set its *_path in llm_review, or change "
                "llm_review.provider; `uv run job-search --check` shows what is missing.")
    if not os.path.exists(PROFILE_PATH):
        return (f"AI review skipped: {os.path.basename(PROFILE_PATH)} not found, so matches are ranked on keyword "
                "scores only. Copy candidate_profile.example.md to that path and fill it in.")
    if profile_is_unedited():
        return (f"AI review skipped: {os.path.basename(PROFILE_PATH)} is still the unedited example, so matches "
                "are ranked on keyword scores only. Fill it in with your own background.")
    return None


def _triage_one(executable, triage_model, profile, job, jd, salary=None, provider="agy", on_usage=None):
    """Run Pass-1 triage with `triage_model`; returns (early_skip_result_or_None, passed_triage_bool)."""
    jd = jd or ""
    if len(jd) < MIN_JD_CHARS:
        return None, False
    prompt = build_prompt(TRIAGE_PROMPT, profile, job, jd, salary)
    try:
        response_text, usage = cli_response(executable, provider, triage_model, prompt)
        if on_usage:
            on_usage(usage)
        early_skip, ok = parse_triage(response_text, salary)
        if not ok:
            log.warning(f"[AI review] unparseable triage reply for {job.get('company')}")
        return early_skip, ok
    except subprocess.TimeoutExpired:
        log.warning(f"[AI review] triage timeout for {job.get('company')}")
    except RuntimeError as error:
        log.warning(f"[AI review] {provider} triage {error} for {job.get('company')}")
    except (OSError, ValueError) as error:
        log.warning(f"[AI review] {provider} triage CLI error for {job.get('company')}: {type(error).__name__}")
    return None, False


def _review_one(executable, model, profile, job, jd, salary=None, provider="agy", on_usage=None):
    """Run one provider review; return the parsed verdict or None on a provider failure.
    on_usage(usage) is called for every reply the CLI completed, parseable or not, since each one was paid for."""
    jd = jd or ""
    if len(jd) < MIN_JD_CHARS:
        return None
    prompt = build_prompt(PROMPT, profile, job, jd, salary)
    try:
        response_text, usage = cli_response(executable, provider, model, prompt)
        if on_usage:
            on_usage(usage)
        parsed = parse_verdict(response_text, jd, salary)
        if not parsed:
            log.warning(f"[AI review] unparseable reply for {job.get('company')}")
        return parsed
    except subprocess.TimeoutExpired:
        log.warning(f"[AI review] timeout for {job.get('company')}")
    except RuntimeError as error:
        log.warning(f"[AI review] {provider} {error} for {job.get('company')}; "
                    "check CLI login and model configuration.")
    except (OSError, ValueError) as error:
        log.warning(f"[AI review] {provider} CLI error for {job.get('company')}: {type(error).__name__}; "
                    "check CLI installation, login, and model configuration.")
    return None


# With at least this many triage calls in a run all failing, the triage model itself is likely broken
TRIAGE_ALL_FAILED_MIN = 2


def _split_cached(due, cache, phash, triage_model="", jd_by_url=None):
    """({url key: rescored result} for jobs with a usable cached review, [jobs without one])."""
    results, misses, seen = {}, [], set()
    for job in due:
        key = url_key(job)
        hit = cache.get(key) if key else None
        if (key and usable(hit, phash, triage_model) and jd_matches(hit, (jd_by_url or {}).get(key))
                and location_matches(hit, job)):
            results[key] = rescored(hit["result"])
        elif not key or key not in seen:
            if key:
                seen.add(key)
            misses.append(job)
    return results, misses


def _load_review_inputs(jobs, enriched_path):
    """({url key: JD text for the prompt}, {url key: salary}) for `jobs`, read from the enriched file."""
    jd_by_url, salary_by_url = {}, {}
    if not jobs:
        return jd_by_url, salary_by_url
    keys = {url_key(j) for j in jobs}
    for j in load_json(enriched_path, default=[]) or []:
        key = url_key(j)
        if key not in keys:
            continue
        jd_by_url[key] = jd_for_review(j.get("description_full") or j.get("description_ai"), j.get("description_ai"))
        if j.get("salary"):
            salary_by_url[key] = j["salary"]
    return jd_by_url, salary_by_url


def _reuse_reposts(misses, jd_by_url, cache, phash, results, triage_model=""):
    """Copy the paid-for review of a repost under a new URL into `results` and `cache`; return the jobs left."""
    todo = []
    for job in misses:
        key = url_key(job)
        jd = jd_by_url.get(key) or ""
        source = find_repost(job, jd, cache, phash, triage_model) if key and len(jd) >= MIN_JD_CHARS else None
        if source:
            results[key] = rescored(cache[source]["result"])
            cache[key] = dict(cache[source], repost_of=source)
        else:
            todo.append(job)
    return todo


def _run_each(fn, jobs, on_done, stop):
    """Call fn(job) for each job on WORKERS threads, started in order, handing (job, outcome) to on_done on this
    thread as each call finishes. An error or interrupt sets `stop` and cancels the calls not yet started."""
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        futures = {pool.submit(fn, job): job for job in jobs}
        for future in as_completed(futures):
            on_done(futures[future], future.result())
    except BaseException:
        stop.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _survivors(todo, triage_outs, jd_by_url, triage_model):
    """The triaged jobs that go on to Pass 2, in input order so it still runs best-first: those that passed, and
    those whose triage reply was unreadable. Warns when every call failed, as the model itself is then suspect."""
    survivors = []
    tried = failed = 0
    for job in todo:
        out = triage_outs[id(job)]
        if out is _DEFERRED:
            continue
        early_skip, ok = out
        if len(jd_by_url.get(url_key(job)) or "") >= MIN_JD_CHARS:  # shorter JDs are never sent to triage
            tried += 1
            failed += not ok
        if early_skip is None:
            survivors.append(job)
    if tried >= TRIAGE_ALL_FAILED_MIN and failed == tried:
        log.warning(f"[AI review] every Pass-1 triage call failed ({failed}/{tried}), so each job got a "
                    f"full review instead. Check that llm_review.triage_model {triage_model!r} still works with "
                    f"the {CLI_NAMES.get(PROVIDER, PROVIDER)} CLI, or set it to \"\" to turn triage off.")
    return survivors


_DEFERRED = object()  # a worker's "a cap was reached" result; the main thread collects these


def _run_reviews(todo, executable, model, profile, jd_by_url, salary_by_url, budget, triage_model="",
                 on_result=None):
    """Review `todo` in parallel within the budget: ({url key: result} for the reviews that succeeded,
    {url keys deferred because a cap was reached}).
    When `triage_model` is set, runs a two-stage fleet: Pass 1 screens all jobs in parallel with
    `triage_model` for hard blockers, and Pass 2 runs deep grading with `model` only on survivors.
    on_result(job, result) is called on this thread as each result arrives, so the caller can keep it even if
    the run is interrupted later; an interrupt also stops any review not yet started."""
    deferred = set()
    prompt_chars = len(profile) + len(PROMPT)
    triage_chars = len(profile) + len(TRIAGE_PROMPT)
    stop = threading.Event()

    def within_budget(review, prompt_len, pass_name, pass_model):
        """A worker that reserves budget before the call and releases it after, even on error."""
        def run(job):
            if stop.is_set():
                return _DEFERRED
            key = url_key(job)
            jd = jd_by_url.get(key) or ""
            if len(jd) < MIN_JD_CHARS:  # `review` turns it down without a call, so it must not use up a cap
                return review(executable, pass_model, profile, job, jd)
            reservation = budget.reserve(prompt_len + len(jd), pass_name, pass_model)
            if reservation is None:
                return _DEFERRED
            try:
                return review(executable, pass_model, profile, job, jd, salary_by_url.get(key), PROVIDER,
                              on_usage=budget.recorder(pass_name, pass_model))
            except (KeyboardInterrupt, SystemExit):
                stop.set()  # before this worker can pick up the next job
                raise
            finally:
                budget.release(reservation)
        return run

    run_triage = within_budget(_triage_one, triage_chars, PASS_TRIAGE, triage_model)
    run_one = within_budget(_review_one, prompt_chars, PASS_REVIEW, model)

    results = {}

    def keep(job, result):
        results[url_key(job)] = result
        if on_result:
            on_result(job, result)

    survivors = list(todo)
    if triage_model and triage_model != model:
        triage_outs = {}

        def triaged(job, out):
            triage_outs[id(job)] = out
            if out is _DEFERRED:
                deferred.add(url_key(job))
            elif out[0] is not None:
                keep(job, out[0])  # a Pass-1 skip is final: keep it now

        _run_each(run_triage, todo, triaged, stop)
        survivors = _survivors(todo, triage_outs, jd_by_url, triage_model)

    def collect(job, out):
        if out is _DEFERRED:
            deferred.add(url_key(job))
        elif out:
            keep(job, out)

    _run_each(run_one, survivors, collect, stop)
    return results, deferred


def apply_results(matches, results, deferred, min_score):
    """(kept, skipped, failed count, hidden count): each match with its review applied, or held back."""
    kept, skipped, failed, hidden = [], [], 0, 0
    for job in matches:
        key = url_key(job)
        out = results.get(key)
        if out:
            job = dict(job, verdict=out["verdict"], ai_reason=out["reason"], blockers=out["blockers"],
                       components=out.get("components"), third_party=bool(out.get("third_party")))
            if out.get("score") is not None:
                job["keyword_score"], job["score"] = job.get("score", 0), out["score"]
        elif key in deferred:
            job = dict(job, review_failed=True, review_deferred=True)
        elif due_for_review(job, min_score):
            job = dict(job, review_failed=True)
            failed += 1
        hide = bool(out) and HIDE_THIRD_PARTY and job["third_party"] and out["verdict"] != "skip"
        hidden += hide
        (skipped if out and (out["verdict"] == "skip" or hide) else kept).append(job)
    # Match % moves in 8-point steps, so the keyword score orders the many ties within a step
    kept.sort(key=lambda j: (j.get("score", 0), j.get("keyword_score", 0)), reverse=True)
    return kept, skipped, failed, hidden


@dataclass
class ReviewPlan:
    """What a review pass has to do: the matches due one, the answers already paid for, and the jobs left."""
    due: list
    todo: list  # no usable review yet, roles with priority signals first, then by keyword score
    results: dict  # url key -> result reused from the cache
    cache: dict
    cache_dirty: bool  # the cache differs from the file even if nothing new is reviewed
    cache_hits: int
    repost_hits: int
    jd_by_url: dict
    salary_by_url: dict


def plan_reviews(matches, enriched_path, min_score, phash, triage_model=""):
    """The ReviewPlan for every match due a review (see due_for_review), reusing cached reviews of it or of a repost."""
    cache, dirty = load_cache(phash, triage_model)
    due = sorted((j for j in matches if due_for_review(j, min_score)),
                 key=lambda j: (bool(j.get("priority")), j.get("score", 0)), reverse=True)
    jd_by_url, salary_by_url = _load_review_inputs(due, enriched_path)
    results, misses = _split_cached(due, cache, phash, triage_model, jd_by_url)
    for job in misses:
        key = url_key(job)
        if key in cache and not (jd_matches(cache[key], jd_by_url.get(key)) and location_matches(cache[key], job)):
            del cache[key]
            dirty = True
    cache_hits = len(results)
    todo = _reuse_reposts(misses, jd_by_url, cache, phash, results, triage_model)
    repost_hits = len(misses) - len(todo)
    return ReviewPlan(due, todo, results, cache, dirty or repost_hits > 0, cache_hits, repost_hits, jd_by_url,
                      salary_by_url)


def _cannot_review(executable):
    """Log why the stage can't run; True when it can't."""
    missing_profile = not os.path.exists(PROFILE_PATH)
    if executable and not missing_profile and not profile_is_unedited():
        return False
    if executable:
        detail = ("not found; skipping AI review. Copy candidate_profile.example.md to that path and fill it in"
                  if missing_profile else
                  "is still the unedited example; skipping AI review. Fill it in with your own background")
        log.warning(f"[AI review] {PROFILE_PATH} {detail} to enable it.")
    return True


def _print_plan(plan, budget, model, triage_model):
    tier_note = f" (Pass-1 triage: {triage_model} -> Pass-2 deep: {model})" if triage_model else f" with {model}"
    print(f"[AI review] {plan.cache_hits} cached, "
          + (f"{plan.repost_hits} reposts of cached reviews, " if plan.repost_hits else "")
          + f"{len(plan.todo)} to review{tier_note} via {PROVIDER}."
          + (f" Caps: {', '.join(f'{v:g} {k}' for k, v in budget.caps().items())}." if budget.caps() else ""))


def review_matches(matches, enriched_path, min_score=55, stats=None, triage_model=None):
    """Review every match scoring >= min_score or with enough priority signals (these first, then by keyword score).
    Returns (kept, skipped).

    A match that was due a review and did not get one (timeout, CLI failure, unparseable reply, JD too
    short, or a budget cap reached) is kept with review_failed=True: it is shown but not synced or
    exported, and is retried next run. Pass a dict as `stats` to receive this pass's usage and spend."""
    executable = provider_config(PROVIDER)
    if _cannot_review(executable):
        if stats is not None:
            stats["skipped"] = skip_message(PROVIDER)
        return matches, []

    model, profile = DEFAULT_MODEL, profile_text()
    raw_triage = TRIAGE_MODEL if triage_model is None else triage_model.strip()
    triage_model = raw_triage if raw_triage != model else ""
    phash = profile_hash(profile, model, PROVIDER)
    plan = plan_reviews(matches, enriched_path, min_score, phash, triage_model)
    due, todo, results, cache = plan.due, plan.todo, plan.results, plan.cache

    today = datetime.now().strftime("%Y-%m-%d")
    budget = Budget(*spent_on(today, load_spend()))
    _print_plan(plan, budget, model, triage_model)

    fresh, deferred = {}, set()

    def keep_review(job, result):
        key = url_key(job)
        fresh[key] = result
        if key:
            cache[key] = cache_entry(phash, result, job, plan.jd_by_url.get(key) or "", triage_model)

    def spend_summary(failed):
        return {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M"), "date": today, "provider": PROVIDER, "model": model,
            "triage_model": triage_model,
            "reviewed": len(fresh), "failed": failed, "deferred": len(deferred), "cache_hits": plan.cache_hits,
            "repost_hits": plan.repost_hits, **budget.totals(),
        }

    finished = False
    try:
        if todo:
            _, deferred = _run_reviews(todo, executable, model, profile, plan.jd_by_url, plan.salary_by_url,
                                       budget, triage_model=triage_model, on_result=keep_review)
        finished = True
    finally:
        # Also on an error or Ctrl-C: the reviews that finished were paid for, so keep them and record the spend
        save_cache(cache, phash, changed=bool(fresh or plan.cache_dirty), triage_model=triage_model)
        if not finished and due:
            write_spend(spend_summary(failed=0))
    results.update(fresh)
    try:
        archive_postings(cache, enriched_path)
    except OSError as error:  # the archive only feeds --calibrate; never fail a run over it
        log.warning(f"[AI review] could not update the posting archive: {error}")

    kept, skipped, failed, hidden = apply_results(matches, results, deferred, min_score)
    summary = spend_summary(failed)
    if due:
        write_spend(summary)
    if stats is not None:
        stats.update(summary)
    print(f"[AI review] kept {len(kept)}, skipped {len(skipped)}"
          + (f" ({hidden} hidden as third-party posters)" if hidden else "")
          + (f", {failed} not reviewed (held back until a review succeeds)" if failed else "")
          + (f", {len(deferred)} deferred by the {budget.stopped_by} cap" if deferred else "") + ".")
    print(f"[AI review] {spend_line(summary).removeprefix('AI review: ')}")
    return kept, skipped


def reason_for_notion(job):
    """Text for the Notion 'Why It Matches' column: the AI verdict when there is one."""
    if not job.get("verdict"):
        if job.get("review_deferred"):
            return f"{REVIEW_DEFERRED_LABEL} {job.get('reason', '')}".strip()
        if job.get("review_failed"):
            return f"{REVIEW_FAILED_LABEL} {job.get('reason', '')}".strip()
        return job.get("reason", "")
    text = f"{THIRD_PARTY_LABEL} " if job.get("third_party") else ""
    text += f"{job['verdict'].upper()}: {job.get('ai_reason', '')}"
    if job.get("blockers"):
        text += f" Gaps: {'; '.join(job['blockers'])}."
    if job.get("keyword_score") is not None:
        text += f" (keyword score {job['keyword_score']}%)"
    return text[:1900]


if __name__ == "__main__":
    setup_logging()
    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)
    kept, skipped = review_matches(data["top_matches"], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 55)
    for j in kept + skipped:
        print(f"{j.get('verdict', '-'):8} {j.get('score', 0):>3}% (kw {j.get('keyword_score', '-')}) "
              f"{j['company']} | {j['title'][:50]} | {reason_for_notion(j)}")
