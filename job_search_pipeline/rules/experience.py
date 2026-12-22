"""Stage 3 years-of-experience rules: the years a posting asks for, told apart from the company's own history, figures for
another level and wishes."""
import re

from job_search_pipeline.core.config import (
    CFG,
)
from job_search_pipeline.rules.wording import in_soft_section, strip_markdown

_EXP_CFG = CFG["experience"]

_SENIOR_ROLE_YOE_RE = re.compile(r'\b(\d{1,2})\s*\+?\s*(?:years|yrs)\b[^.\n]{0,25}\b(?:senior|lead|staff)[- ]level\b')
MAX_SENIOR_ROLE_YEARS = int(_EXP_CFG["max_senior_role_years"])


_NUM = r'(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen)'
_YEARS = (_NUM + r'\s*(?:\+|plus|or more)?\s*(?:(?:-|–|—|to)\s*\d{1,2}\s*\+?\s*)?(?:years|yrs)\b')
_YOE_AFTER_RE = re.compile(r'\b' + _YEARS + r'(?!\s+ago)(?=[^.;\n]{0,60}experience)')
_YOE_BEFORE_RE = re.compile(r'(?:experience[^.\n]{0,25}?|at least\s+|minimum(?: of)?\s+)' + r'\b' + _YEARS)
_YOE_FIELD_TERMS = _EXP_CFG["yoe_field_terms_pattern"]
_YOE_IN_FIELD_RE = re.compile(
    r'\b' + _NUM + r'\s*(?:\+|plus)\s*(?:years|yrs)\s+(?:in|of|as an?|building|writing)\s+(?:[\w/-]+\s+){0,2}?'
    + _YOE_FIELD_TERMS
)
_WORD_NUMBERS = {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7, 'eight': 8,
    'nine': 9, 'ten': 10, 'eleven': 11, 'twelve': 12, 'fifteen': 15
}

MAX_MIN_YOE = int(_EXP_CFG["max_min_yoe"])
MAX_MIN_SECONDARY_YOE = int(_EXP_CFG["max_min_secondary_yoe"])

_SECONDARY_YOE_CTX = _EXP_CFG["secondary_yoe_context_pattern"]
_SECONDARY_YOE_CONTEXT_RE = re.compile(_SECONDARY_YOE_CTX, re.IGNORECASE) if _SECONDARY_YOE_CTX else None
_PRIMARY_YOE_CTX = _EXP_CFG["primary_yoe_context_pattern"]
_PRIMARY_YOE_CONTEXT_RE = re.compile(_PRIMARY_YOE_CTX, re.IGNORECASE) if _PRIMARY_YOE_CTX else None

_DEGREE_EQUIV_RE = re.compile(r'degree[^\n]{0,45}\b(?:or|equivalent)\b')


# "5-8+ years": the number a pattern captured may be the top of a range; the minimum is the bottom. Never across a
# line break: "a team of five\n- 8+ years" is a bullet, not a range.
_RANGE_LOW_BEFORE_RE = re.compile(r'\b' + _NUM + r'[^\S\n]*\+?[^\S\n]*(?:-|–|—|to)[^\S\n]*$')
# "5+ years for senior, 8+ years for staff" / "5+ years (lead consultant)": a figure for another level
_OTHER_LEVEL_AFTER_RE = re.compile(
    r'^\s*(?:of (?:[\w-]+ ){0,3}experience\s*)?(?:for|\(|as|at)\s*(?:an? |the )?'
    r'(?:staff|principal|lead|distinguished|architect|manager|director)\b'
)
# "8 years of relevant experience in lieu of degree": the other way in, for someone without the degree
_IN_LIEU_AFTER_RE = re.compile(r'^[^.;\n]{0,50}\bin (?:lieu|place) of\b')
# "for over 20 years", "over the past 10 years": the company's own history, unless the sentence is about the candidate
_LONG_SPAN_BEFORE_RE = re.compile(r'\b(?:(?P<for>for (?:over|more than|nearly|almost))|(?:the|these) (?:past|last))\s+$')
_OUR_YEARS_BEFORE_RE = re.compile(r'\bour\s+$')
_CANDIDATE_RE = re.compile(r'\b(?:you|candidates?|applicants?|must)\b')
_COMPANY_SUBJECT_RE = re.compile(r'\b(?:we|our|company|has|have been)\b')
# "(ideally 8+ years)", "preferably 10 years": a wish, not a minimum
_SOFT_YEARS_BEFORE_RE = re.compile(r'\b(?:ideally|preferably|preferred|bonus|a plus|nice to have)\b[\s:,(]*(?:with\s+)?$')


def _match_years(m, text=None):
    """Minimum years a YoE match asks for. Given the text, a range ("5-8+ years") counts as its bottom."""
    def number(n):
        return int(n) if n.isdigit() else _WORD_NUMBERS[n]
    years = number(m.group(1))
    if text is not None:
        low = _RANGE_LOW_BEFORE_RE.search(text[max(0, m.start(1) - 14):m.start(1)])
        if low:
            years = min(years, number(low.group(1)))
    return years


def _company_years(text, start, end):
    """True when the years at text[start:end] are the company's history ("we have served clinics for over 20 years"),
    not an ask ("you have written software for more than 10 years")."""
    before = re.split(r'[.!?;\n]', text[max(0, start - 200):start])[-1]
    if _OUR_YEARS_BEFORE_RE.search(before):
        return True
    span = _LONG_SPAN_BEFORE_RE.search(before)
    if not span or _CANDIDATE_RE.search(before):
        return False
    if _COMPANY_SUBJECT_RE.search(before):
        return True
    # The subject comes after: "for over 20 years, our ..." or "for more than 10 years you have ..."
    after = re.split(r'[.!?;\n]', text[end:end + 200])[0]
    company, candidate = _COMPANY_SUBJECT_RE.search(after), _CANDIDATE_RE.search(after)
    if candidate and not (company and company.start() < candidate.start()):
        return False
    return bool(company) or not span.group('for')


def _yoe_matches(text):
    """YoE asks that bind this role: skips degree-equivalency boilerplate, figures quoted for another
    level, and soft asks ("ideally 8+ years", or anything under a nice-to-have heading)."""
    raw = (list(_YOE_AFTER_RE.finditer(text)) + list(_YOE_BEFORE_RE.finditer(text))
           + list(_YOE_IN_FIELD_RE.finditer(text)))
    kept = []
    for m in raw:
        start = m.start(1)  # the number itself; _YOE_BEFORE_RE matches start earlier, at "experience"
        if _DEGREE_EQUIV_RE.search(text[max(0, m.start() - 60):m.start()]):
            continue
        if _OTHER_LEVEL_AFTER_RE.search(text[m.end():m.end() + 50]):
            continue
        if _IN_LIEU_AFTER_RE.search(text[m.end():m.end() + 70]):
            continue
        if _company_years(text, start, m.end()):
            continue
        if _SOFT_YEARS_BEFORE_RE.search(text[max(0, start - 30):start]) or in_soft_section(text, start):
            continue
        kept.append(m)
    return kept


def high_yoe(text):
    """('max_min_yoe' | 'max_min_secondary_yoe', detail) for the first years-of-experience ask over its limit,
    or None."""
    text = strip_markdown(text)
    for m in _yoe_matches(text):
        years = _match_years(m, text)
        phrase = m.group(0).strip()
        if years > MAX_MIN_YOE:
            return "max_min_yoe", f'"{phrase}": {years} years > max {MAX_MIN_YOE}'
        if _SECONDARY_YOE_CONTEXT_RE:
            # From the number on: the match itself can take in the words that say which kind ("5+ years building production
            # web" of "... web applications", "5+ years as a backend")
            context = re.split(r'[\n.;•]', text[m.start(1):m.end() + 100])[0]
            if (years > MAX_MIN_SECONDARY_YOE
                    and _SECONDARY_YOE_CONTEXT_RE.search(context)
                    and not (_PRIMARY_YOE_CONTEXT_RE and _PRIMARY_YOE_CONTEXT_RE.search(context))):
                return ("max_min_secondary_yoe",
                        f'"{context[:m.end() - m.start(1) + 60].strip()}": {years} years > max {MAX_MIN_SECONDARY_YOE}')
    return None


def max_min_yoe(text):
    text = strip_markdown(text)
    return max((_match_years(m, text) for m in _yoe_matches(text)), default=0)


def senior_years_hit(full_desc):
    m = next((m for m in _SENIOR_ROLE_YOE_RE.finditer(full_desc) if int(m.group(1)) > MAX_SENIOR_ROLE_YEARS), None)
    return f'"{m.group(0)}" > max {MAX_SENIOR_ROLE_YEARS}' if m else ''
