"""Stage 3: deterministic evaluation of enriched jobs.

Rejects postings whose title, location, JD logistics (onsite/hybrid/residency),
requirements (excluded skills, clearance, language, years of experience) or
focus rule them out, then scores the rest from config-driven keyword weights.
"""
import hashlib
import json
import os
import re
import sys

from job_search_pipeline.core.blocklist import display_company, role_key
from job_search_pipeline.core.config import (
    CFG,
    atomic_write_json,
    compile_alternation,
    get_path,
)
from job_search_pipeline.core.descriptions import EXPIRED, OK, description_of
from job_search_pipeline.core.pay import listed_pay_cap
from job_search_pipeline.core.places import (
    UNSPECIFIED_LOCATIONS,
    is_location_count,
)
from job_search_pipeline.core.posting_age import earliest, posted_on
from job_search_pipeline.core.urls import is_aggregator_url, parse_url
from job_search_pipeline.rules.location import (
    WORKPLACE_LINE_RE,
    jd_location_ok,
    jd_logistics_block,
    location_reject_reason,
)
from job_search_pipeline.rules.requirements import requirements_gates
from job_search_pipeline.rules.scoring import (
    STRONG_TITLE_POINTS,
    keyword_score,
    priority_note,
)
from job_search_pipeline.rules.skills import distinct_skills, excluded_skill_mentions
from job_search_pipeline.sources.filter import (
    STRONG_TARGET_RE,
    is_current,
    names_foreign_place,
    names_only_home_country,
    title_reject_reason,
)

_SKILLS_CFG = CFG["skills_and_scoring"]
_TITLES_CFG = CFG["titles"]
_EXP_CFG = CFG["experience"]

_MISSING_COMPANY_VALUES = {'', 'nan', 'none', 'null', 'unknown'}


_SENIOR_PATTERN = compile_alternation(_TITLES_CFG["exclude_seniority_patterns"])
STRONG_FLOOR = int(_SKILLS_CFG["strong_floor"])
SECONDARY_FLOOR = int(_SKILLS_CFG["secondary_floor"])


def _seniority_hit(title):
    m = _SENIOR_PATTERN.search(title) if _SENIOR_PATTERN else None
    return f'title word "{m.group(0)}"' if m else ''


# Why Stage 3 drops a posting: rule key -> what it means and the config behind it
DROP_RULES = {
    "expired": "Posting expired",
    "missing_company": "No company name (blind listing)",
    "seniority": "Seniority word in title (titles.exclude_seniority_patterns)",
    "title": "Title rules (titles.*)",
    "location": "Feed location neither remote nor local metro (location.*)",
    "foreign_url": "Description not fetched and the URL names a foreign place",
    "jd_location": "No feed location (or only the country) and the JD names no eligible remote or local work",
    "hard_exclude_skills": "Required skill in skills_and_scoring.hard_exclude_skills",
    "avoid_keywords": "Required tech in skills_and_scoring.avoid_keywords",
    "conditional_require_any": "skills_and_scoring.conditional_require_any",
    "clearance": "Security clearance (experience.reject_clearance)",
    "foreign_language": "Foreign language (experience.reject_foreign_language_req)",
    "specialty_reject_rules": "skills_and_scoring.specialty_reject_rules",
    "max_min_yoe": "Years asked over experience.max_min_yoe",
    "max_min_secondary_yoe": "Secondary-skill years over experience.max_min_secondary_yoe",
    "off_center_role_check": "Adjacent role (skills_and_scoring.off_center_role_check)",
    "max_senior_role_years": "Senior-level years over experience.max_senior_role_years",
    "secondary_floor": "Score under skills_and_scoring.secondary_floor",
    "jd_logistics": "Onsite / hybrid / residency wording in the JD (location.*)",
}


class _Rejected(Exception):
    def __init__(self, rule, detail, score=None):
        super().__init__(rule)
        self.rule, self.detail, self.score = rule, detail, score


def evaluate_job_traced(job, trace=None, breakdown=None):
    """(result, rejection). result is {'category', 'score', 'reason', 'priority'} or None when rejected; rejection is
    {"rejected_by": a DROP_RULES key, "detail": what matched}, plus "score" for a gate checked after scoring.
    With a `trace` list, every gate checked is appended as {"rule", "passed", "detail"}; with a `breakdown`
    list, the score's parts as (label, points)."""
    def gate(rule, detail, score=None):
        if isinstance(detail, tuple):  # a gate that names a narrower rule than the one it is listed under
            rule, detail = detail
        if trace is not None:
            trace.append({"rule": rule, "passed": not detail, "detail": detail or ""})
        if detail:
            raise _Rejected(rule, detail, score)

    try:
        return _evaluate(job, gate, breakdown), None
    except _Rejected as r:
        rejection = {"rejected_by": r.rule, "detail": r.detail}
        if r.score is not None:
            rejection["score"] = r.score
        return None, rejection


def _job_texts(job):
    """(title, requirements text, full JD, stack fallback, location), lower-cased, as the rules read them."""
    title = (job.get('title') or '').lower()
    desc = (job.get('description_ai') or '').lower()
    full_desc = (job.get('description_full') or desc).lower()
    # stack_detected is only a fallback for old rows saved without the full JD: skills are matched as whole
    # terms in the text itself, so a stack list built another way cannot add credit the JD does not support
    stack = [] if job.get('description_full') else [s.lower() for s in job.get('stack_detected', [])]
    return title, desc, full_desc, stack, (job.get('location') or '').lower()


def score_breakdown(job):
    """(keyword score, [(label, points)]) for a job whatever the hard rules say, e.g. to show what a dropped
    posting would have scored."""
    title, desc, full_desc, stack, _ = _job_texts(job)
    parts = []
    score, _, _ = keyword_score(title, desc, full_desc, stack, bool(STRONG_TARGET_RE.search(title)),
                                 [skill for skill, _ in excluded_skill_mentions(desc)], parts)
    return min(100, score), parts


def _evaluate(job, gate, breakdown):
    title, desc, full_desc, stack, loc = _job_texts(job)

    # 1. Dead postings and blind company listings
    fetched = description_of(job)
    gate("expired", (fetched.detail or 'posting closed') if fetched.status == EXPIRED else '')
    gate("missing_company", f"company is {job.get('company')!r}"
         if str(job.get('company') or '').strip().lower() in _MISSING_COMPANY_VALUES else '')

    # 2. Undesired seniority, roles, and locations. Excluded title words (soft ones only on a non-strong
    # title) are applied by title_reject_reason.
    strong_title = bool(STRONG_TARGET_RE.search(title))
    gate("seniority", _seniority_hit(title))
    gate("title", title_reject_reason(title))
    gate("location", location_reject_reason(job, title, loc))

    if fetched.status != OK or len(desc) < 100:
        # The URL path only: hosts such as job-boards.eu.greenhouse.io also list US roles
        url_words = re.sub(r'[-_/.]+', ' ', parse_url(job.get('url')).path.lower())
        gate("foreign_url", f"URL path names a foreign place: {url_words.strip()[:80]!r}"
             if names_foreign_place(url_words) else '')
        return {"category": "Manual Review", "score": 0, "reason": "Failed scrape / missing description"}

    # No feed location, or just the country: keep only when the JD itself says eligible remote or local metro
    country_only = names_only_home_country(loc)
    location_unknown = ((country_only or loc.strip() in UNSPECIFIED_LOCATIONS or is_location_count(loc))
                        and job.get('remote') is not True)
    gate("jd_location", ("feed location is only the country" if country_only else "no feed location")
         + ", and the JD states no US-remote or local-metro work"
         if location_unknown and not jd_location_ok(job.get('description_full') or job.get('description_ai') or '')
         else '')

    # 3. Hard rejects in requirements text
    excluded = list(excluded_skill_mentions(desc))
    required = distinct_skills([skill for skill, optional in excluded if not optional])
    gate("hard_exclude_skills", f"asks for {', '.join(required)}" if required else '')
    for rule, detail in requirements_gates(title, desc, full_desc, stack, strong_title):
        gate(rule, detail())

    # 4. Score calculation
    score, reasons, matched_strengths = keyword_score(
        title, desc, full_desc, stack, strong_title, [skill for skill, _ in excluded], breakdown)
    # Capped here as well as in the AI review: a role the cap rules out needs no review, and one that gets none (the
    # review is off, or can't run) must not go out on its keyword score alone
    pay_cap = listed_pay_cap(job.get('salary'))
    match_pct = min(100, score, pay_cap)
    if breakdown is not None and pay_cap < min(100, score):
        breakdown.append((f"Listed pay tops out under compensation.min_salary: capped at {pay_cap}%", pay_cap - score))
    priority = priority_note(title, full_desc)  # the AI review grades these whatever the keywords add up to
    gate("secondary_floor", f"score {match_pct}% < {SECONDARY_FLOOR}%"
         if match_pct < SECONDARY_FLOOR and not priority else '')
    category = "Strong" if match_pct >= STRONG_FLOOR else "Secondary"

    # 5. Onsite, hybrid or residency wording in the JD (checked last: it reads the most text)
    gate("jd_logistics", jd_logistics_block(job), score=match_pct)

    unique_reasons = list(dict.fromkeys(reasons))
    reason_str = ", ".join(unique_reasons) if unique_reasons else f"Matches skills: {', '.join(matched_strengths[:3])}"
    return {"category": category, "score": match_pct, "reason": reason_str, "priority": priority}


def _dedupe_key(entry):
    """Group key for duplicate roles: ('role', company|title), or ('url', url) when the company is unknown."""
    company = re.sub(r'[^a-z0-9]', '', str(entry.get("company") or "").lower())
    key = role_key(entry.get("company"), entry.get("title"))
    return ('role', key) if key and company != 'unknown' else ('url', entry["url"])


_JD_KEY_SKIP, _JD_KEY_LEN, _JD_KEY_MIN = 200, 800, 300


def jd_key(job):
    """'jd:<hash>|<title key>' identifying a posting by its JD text and title, so the same role posted under
    another company name (a brand vs its parent, an ATS slug, a reposter) still matches. '' for short JDs."""
    text = job.get('description_full') or job.get('description_ai') or ''
    # The workplace line is ours, not the posting's: a copy from a source without one must hash the same
    text = re.sub(r'[^a-z0-9]', '', WORKPLACE_LINE_RE.sub('', text).lower())
    title = role_key('x', job.get('title')).partition('|')[2]
    if len(text) < _JD_KEY_MIN or not title:
        return ''
    # Skip the opening, which is often a per-source header, when the JD is long enough to spare it
    body = text[_JD_KEY_SKIP:_JD_KEY_SKIP + _JD_KEY_LEN] if len(text) >= _JD_KEY_SKIP + _JD_KEY_MIN else text
    return f"jd:{hashlib.sha1(body.encode()).hexdigest()[:16]}|{title}"


def _same_posting(a, b):
    """Same JD text, and the same title or one title extending the other ("Core Engineer" / "Core Engineer New")."""
    (fp_a, _, title_a), (fp_b, _, title_b) = a.partition('|'), b.partition('|')
    return fp_a == fp_b and (title_a.startswith(title_b) or title_b.startswith(title_a))


def _dedupe_by_role(entries):
    """Keep one entry per role with the highest score, linking to the company's own ATS posting when any
    duplicate has one instead of an aggregator link. Entries are the same role when they share a
    company+title key, or the same JD text and title under different company names."""
    groups = {}
    for e in entries:
        groups.setdefault(_dedupe_key(e), []).append(e)
    merged = []  # (entries, their jd keys) per distinct role
    for dupes in groups.values():
        keys = {e["jd_key"] for e in dupes if e.get("jd_key")}
        home = next((g for g in merged if any(_same_posting(a, b) for a in keys for b in g[1])), None)
        if home is None:
            merged.append((list(dupes), keys))
        else:
            home[0].extend(dupes)
            home[1].update(keys)
    deduped = []
    for dupes, jd_keys in merged:
        best = dict(max(dupes, key=lambda e: e["score"]))
        # Every name this role was posted under, so blocklisting it also covers the other spellings
        role_keys = {role_key(e.get("company"), e.get("title")) for e in dupes}
        best["dup_keys"] = sorted((role_keys | jd_keys) - {""})
        direct = [e for e in dupes if not is_aggregator_url(e["url"])]
        if direct:
            best["url"] = max(direct, key=lambda e: e["score"])["url"]
        best["priority"] = next((e["priority"] for e in [best, *dupes] if e.get("priority")), "")
        if posted := earliest(*(e.get("posted") for e in dupes)):
            # One copy's date can be later than the day another copy was already seen
            best["posted"] = earliest(posted, *(e.get("first_seen") for e in dupes))
        deduped.append(best)
    return deduped


DROP_EXAMPLES = 3


def record_drop(drops, job, rejection):
    """Tally one rejection in `drops` (rule key -> {rule, label, stage, count, examples})."""
    rule = rejection["rejected_by"]
    entry = drops.setdefault(rule, {"rule": rule, "label": DROP_RULES.get(rule, rule), "stage": "Stage 3",
                                    "count": 0, "examples": []})
    entry["count"] += 1
    if len(entry["examples"]) < DROP_EXAMPLES:
        entry["examples"].append({"company": str(job.get("company") or "Unknown").strip(),
                                  "title": job.get("title") or "Unknown Role",
                                  "url": job.get("url", "#"), "detail": rejection["detail"]})


def drop_funnel(drops):
    """The tallied drops as a list, largest first."""
    return sorted(drops.values(), key=lambda d: d["count"], reverse=True)


def evaluation_summary(evaluated, matches, manual, drops):
    """Terminal lines whose counts add up to `evaluated`: every posting is a match, a manual review, a
    rule drop, or a copy of a role already counted (same company and title, another URL)."""
    dropped = sum(d["count"] for d in drops.values())
    merged = evaluated - matches - manual - dropped
    location = drops.get("jd_logistics", {}).get("count", 0)
    return [
        f"Evaluated: {evaluated:,} jobs",
        f"  Top matches: {matches:,}; manual reviews: {manual:,}"
        + (f"; {merged:,} duplicate {'copy' if merged == 1 else 'copies'} of these merged" if merged else ""),
        f"  Dropped by deterministic rules: {dropped:,}"
        + (f" ({location:,} for onsite, hybrid or ineligible location wording)" if location else ""),
    ]


def evaluate_jobs(input_path, output_path=None):
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")

    with open(input_path, encoding="utf-8") as f:
        jobs = json.load(f)

    jobs = [j for j in jobs if is_current(j)]
    jobs.sort(key=lambda x: x.get('first_seen', ''), reverse=True)

    evaluated_matches = []
    manual_reviews = []
    location_filtered = []
    title_near_misses = []
    drops = {}

    for j in jobs:
        res, rejection = evaluate_job_traced(j)
        if not res:
            record_drop(drops, j, rejection)
            if rejection["rejected_by"] == "jd_logistics":
                location_filtered.append({
                    "company": display_company(j.get("company")),
                    "title": j.get("title") or "Unknown Role",
                    "score": rejection["score"],
                    "url": j.get("url", "#"),
                    "phrase": rejection["detail"],
                })
            elif rejection["rejected_by"] == "title":
                # Title rules run before scoring, so a pattern that is too broad, or a title the search lacks, drops
                # fitting roles silently. A dropped title earns no title points, so it is listed when it would have
                # been a strong match with them: the score alone could never reach strong_floor in a search without
                # domain terms (base 20 + skills 40 = 60 < 75)
                score, _ = score_breakdown(j)
                if score + STRONG_TITLE_POINTS >= STRONG_FLOOR:
                    title_near_misses.append({
                        "company": display_company(j.get("company")),
                        "title": j.get("title") or "Unknown Role",
                        "score": score,
                        "url": j.get("url", "#"),
                        "detail": rejection["detail"],
                    })
            continue

        company = str(j.get("company") or "").strip()
        if company.lower() in _MISSING_COMPANY_VALUES:
            company = "Unknown"
        entry = {
            "company": display_company(company),
            "title": j.get("title") or "Unknown Role",
            "location": j.get("location") or "Not specified",
            "employer_location": j.get("employer_location") or "",
            "stack": ", ".join(j.get("stack_detected", []))[:40],
            "reason": res["reason"],
            "score": res["score"],
            "category": res["category"],
            "priority": res.get("priority", ""),
            "url": j.get("url", "#"),
            "first_seen": j.get("first_seen", ""),
            "posted": posted_on(j),
            "jd_key": jd_key(j),
        }

        if res["category"] == "Manual Review":
            manual_reviews.append(entry)
        else:
            evaluated_matches.append(entry)

    evaluated_matches = _dedupe_by_role(evaluated_matches)
    seen_roles = {_dedupe_key(e) for e in evaluated_matches}
    manual_reviews = [e for e in _dedupe_by_role(manual_reviews) if _dedupe_key(e) not in seen_roles]

    evaluated_matches.sort(key=lambda x: x["score"], reverse=True)

    unique_filtered = {}
    for e in location_filtered:
        unique_filtered.setdefault(_dedupe_key(e), e)
    location_filtered = [e for key, e in unique_filtered.items() if key not in seen_roles]

    unique_near = {}
    for e in sorted(title_near_misses, key=lambda e: e["score"], reverse=True):
        unique_near.setdefault(_dedupe_key(e), e)
    title_near_misses = [e for key, e in unique_near.items() if key not in seen_roles]

    result = {
        "total_evaluated": len(jobs),
        "top_matches": evaluated_matches,
        "manual_reviews": manual_reviews,
        "location_filtered": location_filtered,
        "title_near_misses": title_near_misses,
        "dropped_by_rule": drop_funnel(drops),
    }

    if output_path:
        atomic_write_json(output_path, result)
        print("\n".join(evaluation_summary(len(jobs), len(evaluated_matches), len(manual_reviews), drops)))

    return result


if __name__ == "__main__":
    in_file = sys.argv[1] if len(sys.argv) > 1 else get_path("enriched_jobs")
    out_file = sys.argv[2] if len(sys.argv) > 2 else get_path("evaluated_jobs")
    evaluate_jobs(in_file, out_file)
