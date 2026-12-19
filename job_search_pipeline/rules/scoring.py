"""The Stage 3 keyword score: title credit, skills, domain terms and penalties, and the priority signals."""
import re
from typing import NamedTuple

from job_search_pipeline.core.config import (
    CFG,
    compile_alternation,
)
from job_search_pipeline.rules.experience import MAX_MIN_YOE, max_min_yoe
from job_search_pipeline.rules.skills import (
    CORE_STRENGTHS,
    FOCUS_KEYWORDS,
    PENALIZED_KEYWORDS,
    distinct_skills,
    has_focus,
    mentions,
    penalized_mention,
)
from job_search_pipeline.rules.wording import has_hard_ask, strip_markdown
from job_search_pipeline.sources.filter import (
    STRONG_TARGET_RE,
)

_EXP_CFG = CFG["experience"]
_SKILLS_CFG = CFG["skills_and_scoring"]
_TITLES_CFG = CFG["titles"]

# Synonyms that name one concept ("accessibility" / "wcag"): a group earns its best member's weight once
_FOCUS_GROUP_OF = {
    kw.lower(): i
    for i, group in enumerate(_SKILLS_CFG.get("focus_keyword_groups") or [])
    for kw in group
}


_PRIMARY_ROLE_GROUPS = [
    {
        "label": g.get("label", "Target Role"),
        "re": re.compile(g["pattern"], re.IGNORECASE),
        "points": int(g.get("points", 20)),
    }
    for g in (_TITLES_CFG.get("primary_role_groups") or [])
    if g.get("pattern")
]

GENERIC_TITLE_BODY_SIGNALS = int(_TITLES_CFG["generic_body_signal_min"])
_GENERIC_ROLE_PATTERN = compile_alternation(_TITLES_CFG["generic_role_patterns"])
_GENERIC_REQUIRED_SKILLS = [s.lower() for s in (_TITLES_CFG.get("generic_role_required_skills") or [])]
_GENERIC_BODY_SIGNAL_RES = [
    re.compile(p, re.IGNORECASE) for p in (_TITLES_CFG.get("generic_body_signal_patterns") or []) if p
]
SOFT_SKILL_PENALTY = int(_SKILLS_CFG["soft_skill_penalty"])
SOFT_SKILL_PENALTY_CAP = int(_SKILLS_CFG["soft_skill_penalty_cap"])
TOP_YOE_PENALTY = int(_EXP_CFG["top_yoe_penalty"])

BASE_SCORE = int(_SKILLS_CFG["base_score"])
CORE_STRENGTH_POINTS = int(_SKILLS_CFG["core_strength_points"])
# Per-skill overrides of core_strength_points, so the primary stack outweighs peripheral skills
CORE_STRENGTH_WEIGHTS = {k.lower(): int(v) for k, v in (_SKILLS_CFG.get("core_strength_weights") or {}).items()}
CORE_STRENGTHS_CAP = int(_SKILLS_CFG["core_strengths_cap"])
DOMAIN_SCORE_CAP = int(_SKILLS_CFG["domain_score_cap"])
_PRIORITY_CFG = _SKILLS_CFG["priority_signals"]
PRIORITY_LABEL = _PRIORITY_CFG.get("label") or "Priority"
PRIORITY_RES = [re.compile(p, re.IGNORECASE) for p in _PRIORITY_CFG.get("patterns") or []]
PRIORITY_MIN_HITS = max(1, int(_PRIORITY_CFG.get("min_hits") or 3))


_HARD_ASK_PENALTIES = [
    {
        "label": item["label"],
        "re": re.compile(item["pattern"], re.IGNORECASE),
        "penalty": int(item.get("penalty", 10)),
        "ignore_multi_level": bool(item.get("ignore_multi_level", False)),
    }
    for item in (_SKILLS_CFG.get("hard_ask_penalties") or [])
    if item.get("pattern") and item.get("label")
]
_MULTI_LEVEL_RE = re.compile(r'\ball levels\b|\b(?:through|to) (?:tech )?lead\b', re.IGNORECASE)


STRONG_TITLE_POINTS = 20
GENERIC_TITLE_POINTS = 10


class _TitleCredit(NamedTuple):
    points: int = 0
    reason: str = ''
    term: str = ''


def role_group(title):
    """The label of the first titles.primary_role_groups entry `title` matches, or ''."""
    return next((grp["label"] for grp in _PRIMARY_ROLE_GROUPS if grp["re"].search(title or "")), "")


def _title_credit(title, strong_title, stack, full_desc):
    """Points for how directly the title (or, for generic titles, the JD body) names the target role."""
    for grp in _PRIMARY_ROLE_GROUPS:
        if grp["re"].search(title):
            return _TitleCredit(grp["points"], grp["label"])
    if strong_title:
        term = STRONG_TARGET_RE.search(title).group(0)
        return _TitleCredit(STRONG_TITLE_POINTS, term.title(), term=term)
    if (_GENERIC_ROLE_PATTERN and _GENERIC_ROLE_PATTERN.search(title)
            and (not _GENERIC_REQUIRED_SKILLS or any(mentions(s, stack, full_desc) for s in _GENERIC_REQUIRED_SKILLS))):
        body_signals = sum(len(r.findall(full_desc)) for r in _GENERIC_BODY_SIGNAL_RES)
        if body_signals >= GENERIC_TITLE_BODY_SIGNALS:
            return _TitleCredit(STRONG_TITLE_POINTS, "Target Role (per JD)")
        return _TitleCredit(GENERIC_TITLE_POINTS, "Generic Title w/ Core Stack")
    return _TitleCredit()


def keyword_score(title, desc, full_desc, stack, strong_title, optional_skills, breakdown=None):
    """(score, reasons, matched core strengths) from title credit, skills, domain terms and penalties.
    With a `breakdown` list, each part of the score is appended to it as (label, points)."""
    parts = breakdown if breakdown is not None else []
    credit = _title_credit(title, strong_title, stack, full_desc)
    score = BASE_SCORE + credit.points
    reasons = [credit.reason] if credit.reason else []
    parts.append(("Base score (skills_and_scoring.base_score)", BASE_SCORE))
    parts.append((f"Title credit: {credit.reason}" if credit.reason else "Title credit: none", credit.points))

    matched_strengths = [s for s in CORE_STRENGTHS if mentions(s, stack, full_desc)]
    weights = {s: CORE_STRENGTH_WEIGHTS.get(s, CORE_STRENGTH_POINTS) for s in matched_strengths}
    strength_points = min(CORE_STRENGTHS_CAP, sum(weights.values()))
    score += strength_points
    parts.append((f"Core strengths (cap {CORE_STRENGTHS_CAP}): "
                  + (", ".join(f"{s} +{w}" for s, w in weights.items()) or "none"), strength_points))

    group_points, group_terms = {}, {}
    for kw, pts in FOCUS_KEYWORDS.items():
        in_title = has_focus(kw, title) and not (credit.term and kw in credit.term)
        if has_focus(kw, full_desc) or in_title:
            group = _FOCUS_GROUP_OF.get(kw, kw)
            if group not in group_points:
                reasons.append(kw.title())
            group_terms.setdefault(group, []).append(kw)
            group_points[group] = max(pts, group_points.get(group, 0))
    domain_points = min(DOMAIN_SCORE_CAP, sum(group_points.values()))
    score += domain_points
    parts.append((f"Domain terms (cap {DOMAIN_SCORE_CAP}): "
                  + (", ".join(f"{'/'.join(group_terms[g])} +{p}" for g, p in group_points.items()) or "none"),
                  domain_points))

    optional_skills = distinct_skills(optional_skills)
    if optional_skills:
        penalty = min(SOFT_SKILL_PENALTY_CAP, SOFT_SKILL_PENALTY * len(optional_skills))
        score -= penalty
        reasons.append(f"{', '.join(s.upper() for s in optional_skills)} optional")
        parts.append((f"Excluded skills offered as optional: {', '.join(optional_skills)}", -penalty))

    for kw, pen in PENALIZED_KEYWORDS.items():
        if penalized_mention(kw, stack, full_desc):
            score -= pen
            reasons.append(f"{kw.title()} mentioned")
            parts.append((f"penalized_keywords: {kw}", -pen))

    clean_desc = strip_markdown(full_desc)
    clean_req_desc = strip_markdown(desc)
    for item in _HARD_ASK_PENALTIES:
        if not has_hard_ask(item["re"], clean_req_desc):
            continue
        if item["ignore_multi_level"] and (_MULTI_LEVEL_RE.search(title) or _MULTI_LEVEL_RE.search(clean_desc)):
            continue
        score -= item["penalty"]
        reasons.append(item["label"])
        parts.append((f"hard_ask_penalties: {item['label']}", -item["penalty"]))

    if max_min_yoe(clean_desc) >= MAX_MIN_YOE:
        score -= TOP_YOE_PENALTY
        reasons.append(f"{MAX_MIN_YOE}+ yrs asked")
        parts.append((f"Asks {MAX_MIN_YOE}+ years (experience.top_yoe_penalty)", -TOP_YOE_PENALTY))

    return score, reasons, matched_strengths


def priority_note(title, full_desc):
    """"Growth: a/b testing, funnel, signup" when enough different skills_and_scoring.priority_signals patterns match
    the posting, else ''. Some roles describe the work you want most without naming the skills the score counts."""
    hits = [m.group(0).strip().lower() for m in (p.search(f"{title}\n{full_desc}") for p in PRIORITY_RES) if m]
    return f"{PRIORITY_LABEL}: {', '.join(dict.fromkeys(hits))}" if len(hits) >= PRIORITY_MIN_HITS else ""
