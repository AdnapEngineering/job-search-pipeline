"""Second-stage review of keyword-scored matches: asks an LLM via a CLI
to read each JD against `candidate_profile.md` and return apply / stretch / skip
with a structured rubric and reason.

When one job's review fails (timeout, CLI error, unparseable reply) or a budget cap defers it, the job
stays visible with review_failed=True but is held back from Notion, Obsidian and the text export, so it
is retried next run. Only when the whole stage cannot run (no CLI, no candidate_profile.md) do matches
keep their keyword scores, and the run says so loudly.
"""
import difflib
import hashlib
import html as html_lib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from job_search_pipeline.core.blocklist import role_key
from job_search_pipeline.core.config import (
    CFG,
    ROOT_DIR,
    atomic_write_json,
    get_path,
    load_json,
    load_state,
)
from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.descriptions import OK, description_of
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.core.types import due_for_review
from job_search_pipeline.core.urls import normalize_url

log = logging.getLogger("job_search_pipeline.review")

_LLM_CFG = CFG["llm_review"]
_COMP_CFG = CFG["compensation"]
_BUDGET_CFG = _LLM_CFG.get("budget") or {}
_PRICING_CFG = _LLM_CFG.get("pricing") or {}

PROFILE_PATH = get_path("candidate_profile")
CACHE_PATH = get_path("review_cache")
ARCHIVE_PATH = get_path("reviewed_postings")
SPEND_PATH = get_path("llm_spend")
SPEND_KEEP_DAYS = 90
# A cached review is reused for a repost (new URL, same company and title) when the JD texts are this similar
REPOST_SIMILARITY = float(_LLM_CFG["repost_similarity"])
SIGNATURE_SIZE = 64
SHINGLE_WORDS = 5
# Output tokens assumed for a review before any has finished, when checking it against a cap
EST_OUTPUT_TOKENS = 600
CHARS_PER_TOKEN = 4

DEFAULT_AGY = "~/.local/bin/agy"
# Tried in this order when llm_review.provider is unset or "auto": agy first so existing review caches stay
# valid, then Claude Code, the most widely installed of the supported CLIs.
PROVIDERS = ("agy", "anthropic", "openai")
CLI_NAMES = {"agy": "agy", "anthropic": "claude", "openai": "codex"}
# Model used when llm_review.model is unset; "" lets Codex use the model from its own config
PROVIDER_MODELS = {"agy": "gemini-4-hydrogen-medium", "anthropic": "sonnet", "openai": ""}
TIMEOUT_SECONDS = int(_LLM_CFG["timeout_seconds"])
WORKERS = int(_LLM_CFG["workers"])
JD_CHARS = int(_LLM_CFG["jd_chars"])
JD_HEAD_CHARS = int(_LLM_CFG["jd_head_chars"])
MIN_JD_CHARS = 200  # a shorter description is never sent to the reviewer
VERDICTS = ("apply", "stretch", "skip")
THIRD_PARTY_LABEL = "[Third-party poster]"
REVIEW_FAILED_LABEL = "[AI review failed, held for retry]"
REVIEW_DEFERRED_LABEL = "[AI review deferred: budget cap reached, held for next run]"
REVIEW_VERSION = str(_LLM_CFG["review_version"])

COMPONENTS = _LLM_CFG["components"] or DEFAULTS["llm_review"]["components"]
MAX_TOTAL = sum(COMPONENTS.values())
BLOCKER_CAP = int(_LLM_CFG["blocker_cap"])
# Highest Match % for a role graded level 0 (under- or over-leveled for the candidate); 100 turns it off
LEVEL_MISMATCH_CAP = int(_LLM_CFG["level_mismatch_cap"])
# Highest Match % per core_work grade ({"0": 30, "1": 65}), so off-center work cannot reach APPLY on
# requirement and domain overlap alone; grades not listed are uncapped
CORE_WORK_CAPS = {int(k): int(v) for k, v in (_LLM_CFG.get("core_work_caps") or {}).items()}
# "apply" means "will be synced": unless set explicitly, the verdict line follows the sync threshold
APPLY_MIN = int(_LLM_CFG.get("apply_min_score") or CFG["skills_and_scoring"]["min_sync_score"])
STRETCH_MIN = int(_LLM_CFG["stretch_min_score"])
# With hide_third_party, postings the reviewer flags as agency/recruiter/aggregator are dropped like a skip verdict
HIDE_THIRD_PARTY = bool(_LLM_CFG["hide_third_party"])

MIN_SALARY = float(_COMP_CFG["min_salary"])
PAY_MIDPOINT_MAX_CAP = float(_COMP_CFG["pay_midpoint_max_cap"])
PAY_MIDPOINT_PENALTY = int(_COMP_CFG["pay_midpoint_penalty"])
# With pay_floor_taper_from set (below min_salary), a band topping out between the two is capped on a
# straight line from BLOCKER_CAP (at taper_from) to 100 (at min_salary) instead of dropping to the cap at once
PAY_FLOOR_TAPER_FROM = float(_COMP_CFG["pay_floor_taper_from"])
QUOTE_MATCH_RATIO = float(_LLM_CFG["quote_match_ratio"])
HOURS_PER_YEAR = 2080

# A partial rubric_descriptions keeps the built-in text for the components it leaves out
_RUBRIC = {**DEFAULTS["llm_review"]["rubric_descriptions"], **(_LLM_CFG["rubric_descriptions"] or {})}


def _literal(text):
    """Config text as it must appear in the prompt templates below, which go through str.format()."""
    return str(text).replace("{", "{{").replace("}", "}}")


_HARD_REQS_DESC = _literal(_RUBRIC["hard_reqs"])
_CORE_WORK_DESC = _literal(_RUBRIC["core_work"])
_EVIDENCE_DESC = _literal(_RUBRIC["evidence"])
_LEVEL_DESC = _literal(_RUBRIC["level"])
_CALIBRATION_LIST = _LLM_CFG.get("calibration_examples") or []
_CALIBRATION_BLOCK = (
    "\nCalibration (final Match % in brackets):\n" + "\n".join(f"- {_literal(c)}" for c in _CALIBRATION_LIST) + "\n"
    if _CALIBRATION_LIST else ""
)

PROMPT = (
    "You are screening one job posting for a candidate. Decide from the text below only. Do not use tools, "
    "browse, or read files.\n\n"
    "CANDIDATE PROFILE\n{profile}\n\n"
    "JOB\n"
    "Company: {company}\n"
    "Title: {title}\n"
    "Location: {location}\n"
    "Posted salary: {salary}\n"
    "Posting text:\n{jd}\n\n"
    "Grade the posting against the profile. Read the responsibilities, not just the title. Treat \"preferred\", "
    "\"bonus\", \"nice to have\" and \"familiarity\" items as soft; only \"required\", \"must\", and minimum-years items are hard.\n\n"
    f"hard_reqs (0-4): {_HARD_REQS_DESC}\n"
    f"core_work (0-3): {_CORE_WORK_DESC}\n"
    f"evidence (0-3): {_EVIDENCE_DESC}\n"
    "evidence_quote: one sentence copied word for word from the posting that best supports the evidence grade. "
    "An evidence 3 without a verbatim quote is graded 2.\n"
    f"level (0-2): {_LEVEL_DESC}\n"
    "pay_min, pay_max: the lowest and highest annual base salary figures in the posting, in dollars "
    "(null when the posting gives none; hourly rates times 2080). Do not count pay in hard_reqs or level: "
    "pay is scored separately.\n"
    "logistics_ok: false if the location, hybrid/onsite requirement, or work authorization rules the candidate out.\n"
    "third_party: true if the posting comes from a staffing agency, recruiter, consultancy placing people with "
    "its clients, or a job aggregator rather than from the employer itself. This does not change any grade.\n"
    f"{_CALIBRATION_BLOCK}\n"
    "Reply with one JSON object and nothing else, in this shape:\n"
    "{{\"hard_reqs\": 0, \"core_work\": 0, \"evidence\": 0, \"evidence_quote\": \"verbatim sentence from the posting\", "
    "\"level\": 0, \"logistics_ok\": true, \"third_party\": false, \"pay_min\": null, \"pay_max\": null, \"verdict\": \"apply|stretch|skip\", "
    "\"reason\": \"one plain sentence, under 160 characters, naming the deciding factor\", "
    "\"blockers\": [\"short phrases for each hard gap, empty if none\"]}}"
)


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


def profile_hash(profile, model, provider):
    """Cache key for full reviews. The triage model is left out on purpose: a full review reads the same
    with or without triage in front of it, so turning triage on or off keeps every paid-for review."""
    cache_input = profile + "|" + model + "|" + PROMPT + "|" + REVIEW_VERSION
    if provider != "agy":
        cache_input += "|cli|" + provider
    return hashlib.sha256(cache_input.encode()).hexdigest()[:16]


def scoring_version():
    """Identifies the rubric, profile and model behind a Match %, or '' when the AI review can't run."""
    try:
        return profile_hash(profile_text(), DEFAULT_MODEL, PROVIDER)
    except OSError:
        return ""


def _usable(hit, phash, triage_model=""):
    """True if a cache entry can stand in for a review now: same profile/prompt/model/provider, and for a
    Pass-1 triage skip, made by the triage model in use and still blocked by the current triage rules
    (turn triage off, change its model, or relax pay/third-party rules, and those postings get a fresh review)."""
    if not isinstance(hit, dict) or hit.get("profile") != phash:
        return False
    result = hit.get("result")
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        return False
    if result.get("triaged_out"):
        if not (triage_model and hit.get("triage") == triage_model):
            return False
        parts = result.get("components")
        if isinstance(parts, dict) and "hard_reqs" in parts:
            raw_pay = result.get("pay")
            pay = _band_from_pair(raw_pay[0], raw_pay[1]) if isinstance(raw_pay, (list, tuple)) and len(raw_pay) == 2 else None
            return bool(_triage_rules(parts["hard_reqs"], parts.get("logistics_ok") is not False,
                                      pay, bool(result.get("third_party"))))
    return True


def cli_path(provider):
    """The provider's CLI executable, or None if absent. Raises ValueError for an unknown provider."""
    if provider == "agy":
        return _find_agy()
    if provider in ("anthropic", "openai"):
        name = CLI_NAMES[provider]
        return shutil.which(os.path.expanduser(_LLM_CFG.get(f"{name}_path") or name))
    raise ValueError(f"Unknown llm_review.provider {provider!r}; choose auto, agy, anthropic, or openai.")


def resolve_provider(llm_cfg):
    """The configured provider, or for an unset/"auto" one the first installed CLI (Claude Code when none is)."""
    provider = (llm_cfg.get("provider") or "auto").strip().lower()
    if provider != "auto":
        return provider
    return next((p for p in PROVIDERS if cli_path(p)), "anthropic")


def resolve_model(llm_cfg, provider):
    return (llm_cfg.get("model") or "").strip() or PROVIDER_MODELS.get(provider, "")


def _find_agy():
    """Path to the agy CLI (config, then PATH, then the default install location), or None if absent."""
    path = os.path.expanduser(_LLM_CFG.get("agy_path") or shutil.which("agy") or DEFAULT_AGY)
    return path if os.path.exists(path) else None


PROVIDER = resolve_provider(_LLM_CFG)
DEFAULT_MODEL = resolve_model(_LLM_CFG, PROVIDER)
TRIAGE_MODEL = (_LLM_CFG.get("triage_model") or "").strip()

TRIAGE_PROMPT = (
    "You are running a fast Pass-1 triage on a job posting for a candidate. Decide from the text below only. "
    "Do not use tools, browse, or read files.\n\n"
    "CANDIDATE PROFILE\n{profile}\n\n"
    "JOB\n"
    "Company: {company}\n"
    "Title: {title}\n"
    "Location: {location}\n"
    "Posted salary: {salary}\n"
    "Posting text:\n{jd}\n\n"
    "Check only hard blockers:\n"
    f"hard_reqs (0-4): {_HARD_REQS_DESC}\n"
    f"level (0-2): {_LEVEL_DESC}\n"
    "logistics_ok: false if the location, hybrid/onsite requirement, or work authorization rules the candidate out.\n"
    "third_party: true if the posting comes from a staffing agency, recruiter, consultancy placing people with "
    "its clients, or a job aggregator rather than from the employer itself.\n"
    "pay_min, pay_max: the lowest and highest annual base salary figures in the posting, in dollars "
    "(null when the posting gives none; hourly rates times 2080).\n\n"
    "Reply with one JSON object and nothing else, in this shape:\n"
    "{{\"hard_reqs\": 0, \"level\": 0, \"logistics_ok\": true, \"third_party\": false, \"pay_min\": null, \"pay_max\": null, "
    "\"reason\": \"one plain sentence, under 160 characters, naming the deciding blocker if any\", "
    "\"blockers\": [\"short phrases for each hard gap, empty if none\"]}}"
)


def _norm_quote(text):
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def quote_in_jd(quote, jd):
    """True when the quote appears in the JD, allowing small edits."""
    q, j = _norm_quote(quote), _norm_quote(_strip_html(jd))
    if len(q) < 20:
        return False
    if q in j:
        return True
    m = difflib.SequenceMatcher(None, q, j, autojunk=False).find_longest_match(0, len(q), 0, len(j))
    return m.size >= QUOTE_MATCH_RATIO * len(q)


_PAY_STR_RE = re.compile(
    r"^\$?\s*([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*([kK])?"
    r"(?:\s*(?:/\s*|per\s+)?(hr|hour|hourly|yr|year|annual|annually|usd))?\s*$",
    re.IGNORECASE,
)
_PAY_BLOCKER_RE = re.compile(r"^pay (?:tops out at|midpoint) \$\d+k$")


def _raw_pay(v):
    """(positive finite float, 'hour'|'year'|None), or (None, None) when unparseable."""
    if isinstance(v, bool) or v is None:
        return None, None
    unit = None
    if isinstance(v, str):
        m = _PAY_STR_RE.match(v)
        if not m:
            return None, None
        n = float(m.group(1).replace(",", ""))
        if m.group(2):
            n *= 1000
            unit = "year"
        period = (m.group(3) or "").lower()
        if period in ("hr", "hour", "hourly"):
            unit = "hour"
        elif period in ("yr", "year", "annual", "annually"):
            unit = "year"
    else:
        try:
            n = float(v)
        except (TypeError, ValueError):
            return None, None
    if not math.isfinite(n) or n <= 0:
        return None, None
    return n, unit


def _band_from_pair(raw_min, raw_max):
    hi, hi_unit = _raw_pay(raw_max)
    if hi is None:
        return None
    lo, lo_unit = _raw_pay(raw_min)
    if lo is None:
        lo, lo_unit = hi, hi_unit
    if lo_unit is None and hi_unit is None:
        lo, hi = min(lo, hi), max(lo, hi)
        return (lo * HOURS_PER_YEAR, hi * HOURS_PER_YEAR) if hi < 1000 else (lo, hi)
    lo_unit, hi_unit = lo_unit or hi_unit, hi_unit or lo_unit
    if lo_unit == "hour" or (lo_unit is None and lo < 1000):
        lo *= HOURS_PER_YEAR
    if hi_unit == "hour" or (hi_unit is None and hi < 1000):
        hi *= HOURS_PER_YEAR
    return min(lo, hi), max(lo, hi)


def _pay_band(obj, salary):
    """(min, max) annual base pay: the feed's structured salary when present, else what the model read."""
    if isinstance(salary, dict):
        band = _band_from_pair(salary.get("min"), salary.get("max"))
        if band:
            return band
    return _band_from_pair(obj.get("pay_min"), obj.get("pay_max"))


def _below_pay_midpoint(pay):
    """Band midpoint under the salary floor, unless the top of the band reaches pay_midpoint_max_cap."""
    if MIN_SALARY <= 0 or not pay:
        return False
    return (pay[0] + pay[1]) / 2 < MIN_SALARY and (PAY_MIDPOINT_MAX_CAP <= 0 or pay[1] < PAY_MIDPOINT_MAX_CAP)


def _below_pay_floor(pay):
    return MIN_SALARY > 0 and bool(pay) and pay[1] < MIN_SALARY


def pay_floor_cap(pay):
    """Highest Match % a band topping out below min_salary may keep (100 when the floor does not apply)."""
    if not _below_pay_floor(pay):
        return 100
    if not 0 < PAY_FLOOR_TAPER_FROM < MIN_SALARY or pay[1] <= PAY_FLOOR_TAPER_FROM:
        return BLOCKER_CAP
    share = (pay[1] - PAY_FLOOR_TAPER_FROM) / (MIN_SALARY - PAY_FLOOR_TAPER_FROM)
    return round(BLOCKER_CAP + (100 - BLOCKER_CAP) * share)


def listed_pay_cap(salary):
    """pay_floor_cap for the pay a source lists ({"min", "max"}), or 100 when it gives no top."""
    return pay_floor_cap(_pay_band({}, salary))


def extract_json(text, prefer_key=None):
    """The JSON object in a model reply, tolerating code fences and stray prose; None when there isn't one."""
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    objs = []
    i = text.find("{")
    while i >= 0:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            objs.append(obj)
            i = text.find("{", end)
        else:
            i = text.find("{", i + 1)
    if not objs:
        return None
    if prefer_key:
        return next((o for o in reversed(objs) if prefer_key in o), objs[-1])
    return objs[-1]


def _grade(v, top, default=None):
    if v is None:
        return default
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, float) and not math.isfinite(v):
            return None
        return max(0, min(top, int(v)))
    except (TypeError, ValueError, OverflowError):
        return None


def _bool_flag(v, default):
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return default


def _blockers(obj, pay, midpoint=False):
    """The model's blocker phrases, trimmed, plus a pay line when the band is under the floor (or midpoint)."""
    raw = obj.get("blockers")
    blockers = [str(b).strip()[:60] for b in (raw or [])
                if b is not None and str(b).strip() and not _PAY_BLOCKER_RE.match(str(b).strip())][:6] \
        if isinstance(raw, list) else []
    if _below_pay_floor(pay):
        blockers.append(f"pay tops out at ${pay[1] / 1000:.0f}k")
    elif midpoint and _below_pay_midpoint(pay):
        blockers.append(f"pay midpoint ${(pay[0] + pay[1]) / 2000:.0f}k")
    return blockers


def parse_verdict(text, jd="", salary=None):
    """Grade the model's reply: Python clamps the rubric, checks the quote and decides the score."""
    obj = extract_json(text, "hard_reqs")
    if obj is None:
        return None
    parts = {}
    for name, top in COMPONENTS.items():
        graded = _grade(obj.get(name), top)
        if graded is None:
            return None
        parts[name] = graded
    quote = str(obj.get("evidence_quote") or "").strip()
    quote_ok = quote_in_jd(quote, jd)
    if parts["evidence"] == COMPONENTS["evidence"] and not quote_ok:
        parts["evidence"] -= 1
    logistics_ok = _bool_flag(obj.get("logistics_ok"), True)
    pay = _pay_band(obj, salary)
    score, verdict = score_components(parts, logistics_ok, pay)
    blockers = _blockers(obj, pay, midpoint=True)
    return {
        "verdict": verdict,
        "score": score,
        "components": dict(parts, logistics_ok=logistics_ok),
        "evidence_quote": quote[:300] if quote_ok else "",
        "third_party": _bool_flag(obj.get("third_party"), False),
        "pay": list(pay) if pay else None,
        "reason": str(obj.get("reason") or "").strip()[:200],
        "blockers": blockers,
    }


def score_components(parts, logistics_ok=None, pay=None):
    """Match % and verdict from the graded rubric. The verdict follows the score, not the model's own label."""
    if logistics_ok is None:
        logistics_ok = parts.get("logistics_ok") is not False
    clamped = {name: max(0, min(top, int(parts[name]))) for name, top in COMPONENTS.items()}
    score = round(100 * sum(clamped.values()) / MAX_TOTAL)
    if _below_pay_midpoint(pay):
        score = max(0, score - PAY_MIDPOINT_PENALTY)
    if clamped["hard_reqs"] == 0 or not logistics_ok:
        score = min(score, BLOCKER_CAP)
    if clamped.get("level") == 0:
        score = min(score, LEVEL_MISMATCH_CAP)
    if clamped.get("core_work") in CORE_WORK_CAPS:
        score = min(score, CORE_WORK_CAPS[clamped["core_work"]])
    score = min(score, pay_floor_cap(pay))
    verdict = "apply" if score >= APPLY_MIN else "stretch" if score >= STRETCH_MIN else "skip"
    return score, verdict


def _strip_html(text):
    if not text:
        return ""
    if "<" not in text and "&lt;" not in text:
        return text
    text = html_lib.unescape(text)
    try:
        return BeautifulSoup(text, "html.parser").get_text("\n")
    except Exception:
        return re.sub(r"<[^>]+>", " ", text)


def jd_for_review(full, requirements=""):
    """The JD opening (what the role is) plus the requirements section, HTML stripped, within JD_CHARS."""
    full = re.sub(r"\n\s*\n+", "\n\n", _strip_html(full or "")).strip()
    requirements = _strip_html(requirements or "").strip()
    if len(full) <= JD_CHARS:
        return full
    if not requirements or requirements[:200] in full[:JD_HEAD_CHARS]:
        return full[:JD_CHARS]
    return full[:JD_HEAD_CHARS] + "\n\n[...]\n\n" + requirements[:JD_CHARS - JD_HEAD_CHARS - 10]


def location_text(job):
    """The Location line of a prompt: the job board's label, plus the employer's own posting location when
    direct_links found one, so the reviewer can see a mislabeled board location (a role the employer posts
    for Israel that Glassdoor files under "Illinois, USA")."""
    board = (job.get("location") or "").strip()
    employer = (job.get("employer_location") or "").strip()
    if not employer:
        return board
    return (f"{employer} (from the employer's own job posting; trust this over the job board's label)"
            + (f"; job board label: {board}" if board else ""))


def _salary_text(salary):
    band = _pay_band({}, salary)
    if band:
        return f"${int(band[0]):,} - ${int(band[1]):,}"
    low = _band_from_pair(None, salary.get("min")) if isinstance(salary, dict) else None
    if low:
        return f"from ${int(low[0]):,}, no top given in the feed"
    return "not given in the feed; read it from the posting text"


def build_prompt(template, profile, job, jd, salary=None):
    """PROMPT or TRIAGE_PROMPT filled in for one job."""
    return template.format(profile=profile, company=job.get("company") or "Unknown", title=job.get("title") or "",
                           location=location_text(job), salary=_salary_text(salary), jd=jd)


def _provider_config(provider):
    """Resolve the configured provider's CLI executable, printing a warning when it is missing."""
    executable = cli_path(provider)
    if not executable:
        log.warning(f"[AI review] {CLI_NAMES[provider]} CLI not found; skipping AI review.")
    return executable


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


def _int(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _usage(provider, source):
    """Token counts (and the CLI's own cost, when it reports one) from a reply envelope or Codex event:
    {"input": uncached input, "cached": cached input, "output": output incl. thinking, "usd": float|None}."""
    u = source.get("usage") if isinstance(source, dict) else None
    if not isinstance(u, dict):
        return None
    if provider == "anthropic":
        uncached = _int(u.get("input_tokens")) + _int(u.get("cache_creation_input_tokens"))
        cached = _int(u.get("cache_read_input_tokens"))
        output = _int(u.get("output_tokens"))
        cost = source.get("total_cost_usd")
        usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    else:  # agy and Codex count cached tokens inside input_tokens
        cached = _int(u.get("cache_read_tokens") if provider == "agy" else u.get("cached_input_tokens"))
        uncached = max(0, _int(u.get("input_tokens")) - cached)
        output = _int(u.get("output_tokens")) + _int(u.get("thinking_tokens") or u.get("reasoning_output_tokens"))
        usd = None
    return {"input": uncached, "cached": cached, "output": output, "usd": usd}


def _rates(provider=None, model=None):
    """The pricing block for one call, most specific first: llm_review.pricing.<model> (so the Pass-1 triage
    model and the Pass-2 review model can carry their own rates), then llm_review.pricing.<provider>, then
    flat rates in llm_review.pricing itself (applied to whichever provider is configured)."""
    provider = provider or PROVIDER
    for key in (model, provider):
        nested = _PRICING_CFG.get(key) if key else None
        if isinstance(nested, dict):
            return nested
    return _PRICING_CFG


def priced_usd(usage, provider=None, model=None):
    """Cost of `usage` at the configured rates (USD per million tokens), or None when unpriced."""
    rates = _rates(provider, model)
    rate_in = rates.get("input_per_mtok")
    rate_out = rates.get("output_per_mtok")
    if rate_in is None or rate_out is None:
        return None
    rate_cached = rates.get("cached_input_per_mtok", rate_in)
    return (usage["input"] * float(rate_in) + usage["cached"] * float(rate_cached)
            + usage["output"] * float(rate_out)) / 1_000_000


def cli_response(executable, provider, model, prompt, timeout=None):
    """Run a CLI in an empty directory; returns (final response text, usage dict or None)."""
    if provider == "agy":
        command = [executable, "-p", prompt, "--model", model, "--output-format", "json"]
        stdin = None
    elif provider == "anthropic":
        command = [executable, "-p", "--model", model, "--output-format", "json",
                   "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                   "--no-session-persistence", "--settings", '{"disableAllHooks":true}']
        stdin = prompt
    elif provider == "openai":
        command = [executable, "exec", *(["--model", model] if model else []), "--json", "--ephemeral",
                   "--sandbox", "read-only", "--skip-git-repo-check", "-"]
        stdin = prompt
    else:
        raise ValueError("unsupported CLI provider")
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(command, input=stdin, capture_output=True, text=True,
                                timeout=timeout or TIMEOUT_SECONDS, cwd=cwd, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"CLI exited with code {result.returncode}")
    if provider == "openai":
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if not all(isinstance(event, dict) for event in events):
            raise ValueError("invalid Codex event")
        if any(event.get("type") in ("error", "turn.failed") for event in events):
            raise RuntimeError("Codex turn failed")
        if not events or events[-1].get("type") != "turn.completed":
            raise ValueError("Codex turn did not complete")
        messages = [event["item"].get("text") for event in events
                    if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
                    and event["item"].get("type") == "agent_message"]
        response = messages[-1] if messages else None
        usage = _usage(provider, events[-1])
    else:
        envelope = json.loads(result.stdout)
        if not isinstance(envelope, dict):
            raise ValueError("invalid CLI response")
        usage = _usage(provider, envelope)
        if provider == "agy":
            if envelope.get("status") != "SUCCESS":
                raise RuntimeError("agy reported failure")
            response = envelope.get("response")
        else:
            if envelope.get("type") != "result" or envelope.get("is_error") is not False:
                raise RuntimeError("Claude reported failure")
            response = envelope.get("result")
    if not isinstance(response, str):
        # ValueError, not TypeError: init_config and calibrate catch ValueError for a bad CLI reply
        raise ValueError("CLI returned no text")  # noqa: TRY004
    return response, usage


def _triage_rules(hard_reqs, logistics_ok, pay, third_party):
    pay_blocked = _below_pay_floor(pay) and pay_floor_cap(pay) < STRETCH_MIN
    return [label for label, fired in (
        ("missing a hard requirement", hard_reqs == 0),
        ("location or onsite", not logistics_ok),
        ("pay below the floor", pay_blocked),
        ("third-party poster (hidden)", HIDE_THIRD_PARTY and third_party),
    ) if fired]


def parse_triage(text, salary=None):
    """Parse Pass-1 triage JSON; returns (blocked_verdict_dict_or_None, parsed_ok_bool).
    When the posting has a hard blocker (hard_reqs == 0, logistics_ok is False, pay below floor, or hidden
    third-party), returns a full skip verdict dict so Pass 2 is skipped. When the posting passes Pass 1,
    returns (None, True) so Pass 2 grades the full 12-point rubric."""
    obj = extract_json(text, "hard_reqs")
    if obj is None:
        return None, False
    hard_reqs = _grade(obj.get("hard_reqs"), COMPONENTS["hard_reqs"])
    level = _grade(obj.get("level"), COMPONENTS["level"], default=COMPONENTS["level"])
    if hard_reqs is None or level is None:
        return None, False
    logistics_ok = _bool_flag(obj.get("logistics_ok"), True)
    third_party = _bool_flag(obj.get("third_party"), False)
    pay = _pay_band(obj, salary)
    rules = _triage_rules(hard_reqs, logistics_ok, pay, third_party)
    if not rules:
        return None, True
    parts = {"hard_reqs": hard_reqs, "core_work": 0, "evidence": 0, "level": level}
    score, _verdict = score_components(parts, logistics_ok, pay)
    blockers = _blockers(obj, pay)
    return {
        "verdict": "skip",
        "score": min(score, BLOCKER_CAP),
        "components": dict(parts, logistics_ok=logistics_ok),
        "evidence_quote": "",
        "third_party": third_party,
        "pay": list(pay) if pay else None,
        # The rule that fired comes first: the model's own reason may point somewhere else
        "reason": (f"Pass-1 triage: {', '.join(rules)}. " + str(obj.get("reason") or "").strip()[:200]).strip(),
        "triage_rules": rules,
        "blockers": blockers,
        "triaged_out": True,
    }, True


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


def rescored(result):
    """A cached result with its Match % and verdict recomputed, so threshold and pay-rule changes in
    config.json apply to reviews already paid for (the model's grades themselves are unchanged)."""
    parts = result.get("components")
    if not isinstance(parts, dict) or any(name not in parts for name in COMPONENTS):
        return result
    raw_pay = result.get("pay")
    pay = _band_from_pair(raw_pay[0], raw_pay[1]) if isinstance(raw_pay, (list, tuple)) and len(raw_pay) == 2 else None
    score, verdict = score_components(parts, parts.get("logistics_ok") is not False, pay)
    triaged = bool(result.get("triaged_out"))
    updated = dict(result, score=min(score, BLOCKER_CAP) if triaged else score,
                   verdict="skip" if triaged else verdict)
    if "blockers" in result:
        updated["blockers"] = _blockers(result, pay, midpoint=not triaged)
    return updated


def _jd_hash(jd):
    norm = _norm_quote(_strip_html(jd or ""))
    return hashlib.sha256(norm.encode()).hexdigest()[:16] if norm else ""


def jd_signature(jd):
    """Bottom-k sketch of the JD's 5-word shingles: a few dozen numbers that estimate how much of two
    JDs' text is shared, so a repost with small edits still matches its earlier review."""
    words = _norm_quote(_strip_html(jd or "")).split()
    shingles = {" ".join(words[i:i + SHINGLE_WORDS]) for i in range(max(1, len(words) - SHINGLE_WORDS + 1))}
    # 52-bit hashes stay exact as JSON numbers
    hashes = {int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big") >> 12
              for s in shingles if s}
    return sorted(hashes)[:SIGNATURE_SIZE]


def signature_similarity(a, b):
    """Estimated Jaccard similarity (0-1) of the two JDs a and b were taken from."""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    union = sorted(sa | sb)[:SIGNATURE_SIZE]
    return sum(1 for h in union if h in sa and h in sb) / len(union)


def _find_repost(job, jd, cache, phash, triage_model=""):
    """Key of a current-profile cached review of the same posting under another URL, or None:
    the same JD text, or the same company|title with JD text at least REPOST_SIMILARITY alike."""
    own_key = url_key(job)
    h, role = _jd_hash(jd), role_key(job.get("company"), job.get("title"))
    sig = None
    for key, hit in cache.items():
        if key == own_key or not _usable(hit, phash, triage_model) or not _location_matches(hit, job):
            continue
        if h and hit.get("jd") == h:
            return key
        if role and hit.get("role") == role and hit.get("sig"):
            sig = sig if sig is not None else jd_signature(jd)
            if signature_similarity(sig, hit["sig"]) >= REPOST_SIMILARITY:
                return key
    return None


def _cap(name, cast=float):
    """One llm_review.budget cap (0 = no cap). Raises ValueError for a value that isn't a number: reading "$5" as 0
    would turn the spending cap off."""
    value = _BUDGET_CFG.get(name) or 0
    try:
        return max(0, cast(value))
    except (TypeError, ValueError):
        raise ValueError(f"llm_review.budget.{name} must be a number (0 = no cap), not {value!r}") from None


def load_spend():
    """The spend ledger. A damaged one raises DamagedStateFile: read as empty, it would reset the daily caps."""
    entries = load_state(SPEND_PATH, [])
    return entries if isinstance(entries, list) else []


def spent_on(day, entries):
    """(usd, tokens) the AI review used on `day` (YYYY-MM-DD, local time), from the spend ledger."""
    todays = [e for e in entries if isinstance(e, dict) and e.get("date") == day]
    return (sum(float(e.get("usd") or 0) for e in todays),
            sum(_int(e.get("input_tokens")) + _int(e.get("cached_tokens")) + _int(e.get("output_tokens"))
                for e in todays))


PASS_TRIAGE, PASS_REVIEW = "triage", "review"
# With at least this many triage calls in a run all failing, the triage model itself is likely broken
TRIAGE_ALL_FAILED_MIN = 2


def _new_tally(model):
    return {"model": model or "", "calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
            "usd": 0.0, "usd_estimated": False, "usd_unknown": False}


def _tally_tokens(t):
    return t["input_tokens"] + t["cached_tokens"] + t["output_tokens"]


class Budget:
    """Running spend for the AI review, checked against the llm_review.budget caps (0 = no cap).

    Each call reserves its estimated cost before it starts and settles to the real usage after, so
    calls running in parallel cannot jointly pass a cap. The first cap reached stops the run; the
    remaining jobs (lower keyword scores, since reviews run best-first) wait for the next run.
    Usage is tallied per pass (triage, review), each priced at its own model's rates."""

    def __init__(self, today_usd=0.0, today_tokens=0):
        self.max_reviews = _cap("max_reviews_per_run", int)
        self.max_usd_run, self.max_usd_day = _cap("max_usd_per_run"), _cap("max_usd_per_day")
        self.max_tokens_run, self.max_tokens_day = _cap("max_tokens_per_run", int), _cap("max_tokens_per_day", int)
        self.today_usd, self.today_tokens = today_usd, today_tokens
        self.passes = {}  # stage -> tally
        self.started = self.reserved_tokens = 0
        self.reserved_usd = 0.0
        self.stopped_by = ""
        self._lock = threading.Lock()

    def _total(self, field):
        return sum(t[field] for t in self.passes.values())

    @property
    def tokens(self):
        return sum(_tally_tokens(t) for t in self.passes.values())

    def caps(self):
        named = {"reviews/run": self.max_reviews, "USD/run": self.max_usd_run, "USD/day": self.max_usd_day,
                 "tokens/run": self.max_tokens_run, "tokens/day": self.max_tokens_day}
        return {k: v for k, v in named.items() if v}

    def _estimate(self, prompt_chars, stage, model):
        # Average over this pass's replies when it has any: triage replies are far shorter than reviews
        tally = self.passes.get(stage)
        if tally and tally["calls"]:
            calls, output, usd_sum = tally["calls"], tally["output_tokens"], tally["usd"]
        else:
            calls, output, usd_sum = self._total("calls"), self._total("output_tokens"), self._total("usd")
        out = int(output / calls) if calls else EST_OUTPUT_TOKENS
        tokens = prompt_chars // CHARS_PER_TOKEN + out
        usd = priced_usd({"input": tokens - out, "cached": 0, "output": out}, model=model)
        if usd is None:  # no pricing set: assume the average reported cost so far
            usd = usd_sum / calls if calls else 0.0
        return tokens, usd

    def reserve(self, prompt_chars, stage=PASS_REVIEW, model=None):
        """The (tokens, usd) reserved for one `stage` call to `model`, or None once a cap would be passed."""
        with self._lock:
            if self.stopped_by:
                return None
            tokens, usd = self._estimate(prompt_chars, stage, model)
            run_tokens = self.tokens + self.reserved_tokens + tokens
            run_usd = self._total("usd") + self.reserved_usd + usd
            checks = (
                # A triage call is not a review: only Pass-2 calls count against reviews/run
                ("reviews/run", self.max_reviews if stage == PASS_REVIEW else 0, self.started + 1),
                ("tokens/run", self.max_tokens_run, run_tokens),
                ("tokens/day", self.max_tokens_day, self.today_tokens + run_tokens),
                ("USD/run", self.max_usd_run, run_usd),
                ("USD/day", self.max_usd_day, self.today_usd + run_usd),
            )
            for name, cap, value in checks:
                if cap and value > cap:
                    self.stopped_by = name
                    return None
            if stage == PASS_REVIEW:
                self.started += 1
            self.reserved_tokens += tokens
            self.reserved_usd += usd
            return tokens, usd

    def release(self, reservation):
        with self._lock:
            self.reserved_tokens -= reservation[0]
            self.reserved_usd -= reservation[1]

    def record(self, usage, stage=PASS_REVIEW, model=None):
        """Add one completed `stage` reply's usage from `model` (None when the CLI reported none)."""
        with self._lock:
            tally = self.passes.setdefault(stage, _new_tally(model))
            tally["calls"] += 1
            if not usage:
                tally["usd_unknown"] = True
                return
            tally["input_tokens"] += usage["input"]
            tally["cached_tokens"] += usage["cached"]
            tally["output_tokens"] += usage["output"]
            usd = usage.get("usd")
            if usd is None:
                usd = priced_usd(usage, model=model)
                if usd is None:
                    tally["usd_unknown"] = True
                    return
                tally["usd_estimated"] = True
            tally["usd"] += usd

    def recorder(self, stage, model):
        """An on_usage callback that records each reply under `stage` and `model`."""
        return lambda usage: self.record(usage, stage, model)

    def totals(self):
        """This run's usage, spend and caps, plus the day's running totals, as summary fields."""
        usd, tokens = float(self._total("usd")), self.tokens
        return {
            "input_tokens": self._total("input_tokens"), "cached_tokens": self._total("cached_tokens"),
            "output_tokens": self._total("output_tokens"), "tokens": tokens, "usd": round(usd, 4),
            "usd_estimated": any(t["usd_estimated"] for t in self.passes.values()),
            "usd_unknown": any(t["usd_unknown"] for t in self.passes.values()),
            "stopped_by": self.stopped_by, "caps": self.caps(),
            "today_usd": round(self.today_usd + usd, 4), "today_tokens": self.today_tokens + tokens,
            "passes": {stage: dict(t, usd=round(t["usd"], 4), tokens=_tally_tokens(t))
                       for stage, t in self.passes.items()},
        }


def _write_spend(stats):
    """Append this pass to the spend ledger, dropping entries older than SPEND_KEEP_DAYS."""
    cutoff = (datetime.now() - timedelta(days=SPEND_KEEP_DAYS)).strftime("%Y-%m-%d")
    entries = [e for e in load_spend() if isinstance(e, dict) and str(e.get("date", "")) >= cutoff]
    entry = {k: stats[k] for k in (
        "time", "date", "provider", "model", "reviewed", "failed", "deferred", "cache_hits", "repost_hits",
        "input_tokens", "cached_tokens", "output_tokens", "usd", "usd_estimated", "usd_unknown")}
    if stats.get("triage_model"):
        entry["triage_model"] = stats["triage_model"]
    if stats.get("passes"):  # per-stage (Pass-1 triage / Pass-2 review) tokens and cost
        entry["passes"] = stats["passes"]
    entries.append(entry)
    atomic_write_json(SPEND_PATH, entries, indent=1)


def spend_line(stats):
    """One-line summary of an AI review pass's spend, for logs and notifications."""
    if not stats:
        return ""
    if stats["usd_unknown"] and not stats["usd"]:
        cost = f"{stats['tokens']:,} tokens"
    else:
        cost = f"{'~' if stats['usd_estimated'] or stats['usd_unknown'] else ''}${stats['usd']:.2f} ({stats['tokens']:,} tokens)"
    text = (f"AI review: {stats['reviewed'] + stats['failed']} call(s), {cost}; "
            f"{stats['cache_hits'] + stats['repost_hits']} reused from cache"
            + (f" ({stats['repost_hits']} reposts)" if stats["repost_hits"] else ""))
    if stats["deferred"]:
        text += f"; {stats['deferred']} deferred by the {stats['stopped_by']} cap"
    return text + "."


def url_key(job):
    return normalize_url(job.get("url", ""))


def _jd_matches(hit, jd):
    """True unless both the cache entry and current input have reviewable JDs that no longer match."""
    if not jd or len(jd) < MIN_JD_CHARS or not hit.get("jd"):
        return True
    if hit["jd"] == _jd_hash(jd):
        return True
    return bool(hit.get("sig")) and signature_similarity(jd_signature(jd), hit["sig"]) >= REPOST_SIMILARITY


def _location_matches(hit, job):
    """False when the job now carries an employer posting location its cached review was not graded with."""
    employer = job.get("employer_location") or ""
    return not employer or hit.get("employer_location", "") == employer


def _split_cached(due, cache, phash, triage_model="", jd_by_url=None):
    """({url key: rescored result} for jobs with a usable cached review, [jobs without one])."""
    results, misses, seen = {}, [], set()
    for job in due:
        key = url_key(job)
        hit = cache.get(key) if key else None
        if (key and _usable(hit, phash, triage_model) and _jd_matches(hit, (jd_by_url or {}).get(key))
                and _location_matches(hit, job)):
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
        source = _find_repost(job, jd, cache, phash, triage_model) if key and len(jd) >= MIN_JD_CHARS else None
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


def cache_entry(phash, result, job, jd, triage_model=""):
    """The cache record for one review; a Pass-1 triage skip also records the triage model that made it."""
    entry = {"profile": phash, "result": result, "role": role_key(job.get("company"), job.get("title")),
             "jd": _jd_hash(jd), "sig": jd_signature(jd)}
    if result.get("triaged_out"):
        entry["triage"] = triage_model
    if job.get("employer_location"):
        entry["employer_location"] = job["employer_location"]
    return entry


def archive_postings(cache, enriched_path, archive_path=None, limit=None):
    """Keep a copy of each reviewed posting in data/reviewed_postings.json, keyed like the review cache.

    filtered/enriched_jobs.json only hold the last `sources.lookback_days` of postings, so without this a
    review outlives its posting text within days and `--calibrate` can no longer replay the rules on it.
    Entries follow the cache (a pruned review drops its posting) and the newest `limit` are kept
    (llm_review.posting_archive_max; 0 turns archiving off). Returns the number of postings archived.
    """
    archive_path = archive_path or ARCHIVE_PATH
    limit = int(_LLM_CFG.get("posting_archive_max", 1000)) if limit is None else limit
    if limit <= 0:
        return 0
    archive = load_json(archive_path, default={})
    archive = archive if isinstance(archive, dict) else {}
    before = dict(archive)
    for job in load_json(enriched_path, default=[]) or []:
        key = url_key(job) if isinstance(job, dict) else ""
        if key and key in cache and key not in archive and job.get("description_full") \
                and description_of(job).status == OK:
            archive[key] = {k: v for k, v in job.items() if k != "score"}
    archive = {k: v for k, v in archive.items() if k in cache and isinstance(v, dict)}
    if len(archive) > limit:
        newest = sorted(archive, key=lambda k: archive[k].get("first_seen") or "", reverse=True)[:limit]
        archive = {k: archive[k] for k in newest}
    if archive != before:
        atomic_write_json(archive_path, archive)
    return len(archive)


def save_cache(cache, phash, changed, triage_model=""):
    """Drop entries that can never be read again (another profile, prompt, model or provider, or a triage
    skip from a triage model no longer in use or that the current triage rules no longer block), and write the cache when anything changed."""
    stale = [key for key, hit in cache.items() if not _usable(hit, phash, triage_model)]
    if not (changed or stale):
        return
    for key in stale:
        del cache[key]
    atomic_write_json(CACHE_PATH, cache, indent=1)
    if stale:
        print(f"[AI review] pruned {len(stale)} cached review(s) from an older profile or prompt.")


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


def _load_cache(phash, triage_model):
    """(the review cache keyed by canonical URL, whether any key had to be changed)."""
    raw_cache = load_json(CACHE_PATH, default={})
    raw_cache = raw_cache if isinstance(raw_cache, dict) else {}
    cache, changed = {}, False
    for raw_key, hit in raw_cache.items():
        norm_key = normalize_url(raw_key) or raw_key
        if norm_key != raw_key:
            changed = True
        if norm_key not in cache or _usable(hit, phash, triage_model):
            cache[norm_key] = hit
    return cache, changed


def plan_reviews(matches, enriched_path, min_score, phash, triage_model=""):
    """The ReviewPlan for every match due a review (see due_for_review), reusing cached reviews of it or of a repost."""
    cache, dirty = _load_cache(phash, triage_model)
    due = sorted((j for j in matches if due_for_review(j, min_score)),
                 key=lambda j: (bool(j.get("priority")), j.get("score", 0)), reverse=True)
    jd_by_url, salary_by_url = _load_review_inputs(due, enriched_path)
    results, misses = _split_cached(due, cache, phash, triage_model, jd_by_url)
    for job in misses:
        key = url_key(job)
        if key in cache and not (_jd_matches(cache[key], jd_by_url.get(key)) and _location_matches(cache[key], job)):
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
    executable = _provider_config(PROVIDER)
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
            _write_spend(spend_summary(failed=0))
    results.update(fresh)
    try:
        archive_postings(cache, enriched_path)
    except OSError as error:  # the archive only feeds --calibrate; never fail a run over it
        log.warning(f"[AI review] could not update the posting archive: {error}")

    kept, skipped, failed, hidden = apply_results(matches, results, deferred, min_score)
    summary = spend_summary(failed)
    if due:
        _write_spend(summary)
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
