"""The configured skills and terms, and how a posting asks for them: required, optional, waived or one of several."""
import re

from job_search_pipeline.core.config import (
    CFG,
    compile_alternation,
    term_regex,
)
from job_search_pipeline.rules.wording import is_soft_ask, match_window

_SKILLS_CFG = CFG["skills_and_scoring"]
_TITLES_CFG = CFG["titles"]

CORE_STRENGTHS = [s.lower() for s in (_SKILLS_CFG.get("core_strengths") or [])]
HARD_EXCLUDE_SKILLS = [s.lower() for s in (_SKILLS_CFG.get("hard_exclude_skills") or [])]
AVOID_TECH = [s.lower() for s in (_SKILLS_CFG.get("avoid_keywords") or [])]
PENALIZED_KEYWORDS = {k.lower(): int(v) for k, v in (_SKILLS_CFG.get("penalized_keywords") or {}).items()}
FOCUS_KEYWORDS = {k.lower(): int(v) for k, v in (_SKILLS_CFG.get("focus_keywords") or {}).items()}
CONDITIONAL_REQUIRE = _SKILLS_CFG.get("conditional_require_any") or {}
_CONDITIONAL_IF_PRESENT = [s.lower() for s in (CONDITIONAL_REQUIRE.get("if_present") or [])]
_CONDITIONAL_REQUIRE_ANY = [s.lower() for s in (CONDITIONAL_REQUIRE.get("require_any_of") or [])]


_ALL_TERMS = set(
    CORE_STRENGTHS
    + HARD_EXCLUDE_SKILLS
    + AVOID_TECH
    + list(PENALIZED_KEYWORDS.keys())
    + _CONDITIONAL_IF_PRESENT
    + _CONDITIONAL_REQUIRE_ANY
    + [s.lower() for s in (_TITLES_CFG.get("generic_role_required_skills") or [])]
)
_TERM_RES = {t: term_regex(t) for t in _ALL_TERMS}
_FOCUS_TERM_RES = {kw: term_regex(kw, allow_suffix=True) for kw in FOCUS_KEYWORDS}


def _term(term):
    pat = _TERM_RES.get(term)
    if pat is None:
        pat = _TERM_RES[term] = term_regex(term)
    return pat


def _has(term, text):
    return bool(_term(term).search(text))


def has_focus(term, text):
    pat = _FOCUS_TERM_RES.get(term)
    if pat is None:
        pat = _FOCUS_TERM_RES[term] = term_regex(term, allow_suffix=True)
    return bool(pat.search(text))


def mentions(term, stack, text):
    """True when the term was detected in the scraped stack or appears as a whole term in text."""
    return term in stack or _has(term, text)


_ALT_LANG_RE = re.compile(r'\b(or|and/or)\b|/')
# "one programming language, such as Ruby, Java and Go", "modern languages (e.g. Java, Ruby)": the text up to a skill inside such a list. The list ends with
# its sentence or where a new ask starts ("any cloud such as AWS, must know Ruby").
_EXAMPLE_LIST_BEFORE_RE = re.compile(
    r'\b(?:one|any|other|languages?|frameworks?)\b[^.\n]{0,50}\b(?:such as|e\.g\.|(?:languages?|frameworks?|librar(?:y|ies)|tools?|stacks?),?\s+like)'
    r'(?P<listed>(?:(?!\b(?:must|need|required?|requires|you)\b)(?:[^.\n]|\.(?=\w))){0,80})$')
_SENTENCE_REST_RE = re.compile(r'(?:[^.\n]|\.(?=\w))*')
_ACCEPTED_ALT_SKILLS = _SKILLS_CFG.get("accepted_alternative_skills") or CORE_STRENGTHS
_ACCEPTED_LANG_RE = compile_alternation([re.escape(s) for s in _ACCEPTED_ALT_SKILLS])
_REST_RE = re.compile(r'\brest(?:ful)?\b')
_REST_ALTERNATIVE_TERMS = ('soap', 'xml-rpc')


def _offered_as_alternative(window, alt_re=_ALT_LANG_RE):
    return bool(alt_re.search(window) and _ACCEPTED_LANG_RE and _ACCEPTED_LANG_RE.search(window))


def _in_example_list(text, m):
    """True when the match is one example of several that include an accepted skill ("one language, such as ...")."""
    before = _EXAMPLE_LIST_BEFORE_RE.search(text[max(0, m.start() - 160):m.start()])
    if not before or not _ACCEPTED_LANG_RE:
        return False
    rest = _SENTENCE_REST_RE.match(text, m.end(), m.end() + 80).group(0)
    return bool(_ACCEPTED_LANG_RE.search(before.group('listed')) or _ACCEPTED_LANG_RE.search(rest))


# "We don't require you to have experience in our stack": what the team uses, not what it asks for
_STACK_WAIVED_RE = re.compile(
    r"\b(?:don['\u2019]?t|do not) (?:require|expect) (?:you to have )?(?:any |prior |previous )?(?:experience|knowledge) "
    r"(?:in|with|of) (?:our|this) (?:\w+ )?stack\b")
_SKILL_WAIVED_AFTER_RE = re.compile(
    r"^ (?:experience|knowledge)(?: with it)? (?:is|are|isn['\u2019]t) (?:not )?(?:strictly )?(?:required|necessary|needed)\b")
_NOT_RE = re.compile(r"\bnot\b|n['\u2019]t\b")
# "engineers switched from other languages like Swift and Kotlin", "desire to work with the following: Node, Kotlin"
_BACKGROUND_OR_WISH_BEFORE_RE = re.compile(
    r"\b(?:(?:switched|transitioned|moved|came|coming) (?:over )?from"
    r"|(?:desire|willing(?:ness)?|excited|interest(?:ed)?) (?:to work|in working) with)\b[^.\n]{0,80}$")


# "PHP reading proficiency, helpful, not required", "Ruby (our core stack), or the ability to ramp up on it fast"
_SKILL_OPTIONAL_AFTER_RE = re.compile(
    r"^(?:[^.,;\n]{0,50}\bhelpful,? (?:but |and )?not (?:strictly )?required\b"
    r"|[^.;\n]{0,60}\bor (?:the |an )?(?:ability|willingness) to (?:ramp up|get up to speed|learn (?:it|them)|pick (?:it|them) up)\b)")


def _waived_skills(desc, skills):
    """The skills a posting says experience isn't needed in ("previous Elixir experience is not required")."""
    if _STACK_WAIVED_RE.search(desc):
        return set(skills)
    return {s for s in skills for m in _TERM_RES[s].finditer(desc)
            if (after := _SKILL_WAIVED_AFTER_RE.search(desc[m.end():m.end() + 60])) and _NOT_RE.search(after.group(0))}


def excluded_skill_mentions(desc):
    """Yield (skill, optional) for each hard-exclude skill mention. A mention is optional when it is a
    soft ask, waived, said to be learnable on the job, or offered as an alternative to an accepted skill ("Skill A or
    Skill B")."""
    waived = _waived_skills(desc, HARD_EXCLUDE_SKILLS)
    for skill in HARD_EXCLUDE_SKILLS:
        for m in _TERM_RES[skill].finditer(desc):
            yield skill, (skill in waived
                          or _BACKGROUND_OR_WISH_BEFORE_RE.search(desc[max(0, m.start() - 120):m.start()]) is not None
                          or _SKILL_OPTIONAL_AFTER_RE.search(desc[m.end():m.end() + 100]) is not None
                          or _offered_as_alternative(match_window(desc, m)) or _in_example_list(desc, m)
                          or is_soft_ask(desc, m))


def distinct_skills(skills):
    """Skills with aliases folded: "ruby" is dropped when "ruby on rails" is listed, ".net" for "asp.net"."""
    skills = list(dict.fromkeys(skills))
    return [s for s in skills if not any(s != other and s in other for other in skills)]


# A framework list ("React, Vue, Angular, etc.") names alternatives even without an "or"
_LIST_ALT_RE = re.compile(r'\b(or|and/or|etc|such as|similar)\b|/')


def penalized_mention(kw, stack, text):
    """True when kw is asked for itself, not only offered beside an accepted skill or as a soft ask."""
    if kw in stack:
        return True
    return any(not (_offered_as_alternative(match_window(text, m), _LIST_ALT_RE) or is_soft_ask(text, m))
               for m in _term(kw).finditer(text))


def avoided_tech_hit(desc):
    """The first avoid_keywords term asked for outright (not a soft ask), or ''."""
    for term in AVOID_TECH:
        for m in _TERM_RES[term].finditer(desc):
            rest_offered = term in _REST_ALTERNATIVE_TERMS and _REST_RE.search(match_window(desc, m))
            if not (is_soft_ask(desc, m) or rest_offered):
                return term
    return ''


def conditional_require_miss(stack, full_desc):
    """Detail when a trigger skill is present but none of the skills it must come with are, else ''."""
    if not (_CONDITIONAL_IF_PRESENT and _CONDITIONAL_REQUIRE_ANY):
        return ''
    trigger = next((s for s in _CONDITIONAL_IF_PRESENT if mentions(s, stack, full_desc)), None)
    if trigger and not any(mentions(s, stack, full_desc) for s in _CONDITIONAL_REQUIRE_ANY):
        return f'mentions "{trigger}" but none of {", ".join(_CONDITIONAL_REQUIRE_ANY)}'
    return ''
