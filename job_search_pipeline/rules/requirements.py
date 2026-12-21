"""Stage 3 requirement rules: clearance, languages, specialties and adjacent roles, and the order all the hard rejects read
from the description are checked in."""
import re

from job_search_pipeline.core.config import (
    CFG,
)
from job_search_pipeline.rules.experience import high_yoe, senior_years_hit
from job_search_pipeline.rules.skills import avoided_tech_hit, conditional_require_miss
from job_search_pipeline.rules.wording import (
    SOFT_ASK_RE,
    in_soft_section,
    strip_markdown,
    under_soft_heading,
)

_EXP_CFG = CFG["experience"]
_SKILLS_CFG = CFG["skills_and_scoring"]

_REJECT_CLEARANCE = bool(_EXP_CFG["reject_clearance"])
_AVOID_KEYWORDS_PATTERN = re.compile(
    r'\b(public trust|security clearance|clearance required|active clearance|ts/sci|polygraph(?! protection)'
    r'|(?:top )?secret clearance|(?:dod|government|federal) clearance'
    r'|(?:obtain|maintain|hold)(?: and maintain)? (?:an? )?(?:active )?(?:u\.?s\.? )?(?:government |security |secret )?clearance)\b'
)
_CLEARANCE_NEGATION_RE = re.compile(r"\b(?:no|not|without|doesn't|does not)\b[^.\n]{0,25}$")
# "Security clearance type: none/not required": a form field saying there is no requirement. Also the sentence "a security
# clearance is not required", unless it only says when ("not required to apply")
_CLEARANCE_NONE_AFTER_RE = re.compile(
    r"^(?:\s+(?:type|status|level|requirements?|required|to start))*[\s*_:–-]*(?:none(?!theless)|not (?:required|applicable)|n/a\b|no\s*(?:\n|$))"
    r"|^\s+(?:is|are) not (?:required|needed|necessary)\b(?!\s+(?:to (?:apply|start|begin)|at|on|initially|before|until)\b)")
# Matched clearance wording to let through, e.g. ["public trust"] (a background check, not a clearance)
_CLEARANCE_IGNORE_TERMS = {t.lower() for t in (_EXP_CFG.get("clearance_ignore_terms") or [])}
# clearance_obtainable_ok: let through a clearance the candidate would obtain later ("willingness to pursue
# security clearance", "ability to obtain a secret clearance", "active clearance or the ability to obtain one"),
# while one that must already be held ("must hold an active TS/SCI") still rejects
_CLEARANCE_OBTAINABLE_OK = bool(_EXP_CFG.get("clearance_obtainable_ok"))
_CLEARANCE_OBTAIN_CUE_RE = re.compile(
    r"\b(?:willing(?:ness)?|pursue|obtain(?:ing)?|eligib(?:le|ility)|(?:able|ability) to (?:get|be granted))\b")
_CLEARANCE_OR_OBTAIN_RE = re.compile(
    r"^[^.\n]{0,30}\bor (?:the )?(?:ability|able|willing(?:ness)?|eligib(?:le|ility)) to (?:obtain|get|pursue)\b")


def _clearance_obtainable(text, m):
    """True when the clearance at match `m` is one to obtain later, not one already held."""
    before = text[max(0, m.start() - 80):m.start()]
    before = re.split(r"[.\n]", before)[-1]  # same sentence or bullet only
    return bool(_CLEARANCE_OBTAIN_CUE_RE.search(before + m.group(0))
                or _CLEARANCE_OR_OBTAIN_RE.search(text[m.end():m.end() + 80]))


def _clearance_hit(text):
    """The clearance wording that rules the job out, or ''."""
    if not _REJECT_CLEARANCE:
        return ''
    for m in _AVOID_KEYWORDS_PATTERN.finditer(text):
        if (m.group(0) not in _CLEARANCE_IGNORE_TERMS
                and not _CLEARANCE_NEGATION_RE.search(text[max(0, m.start() - 40):m.start()])
                and not _CLEARANCE_NONE_AFTER_RE.search(text[m.end():m.end() + 80])
                and not in_soft_section(text, m.start())  # "Ways to stand out: active clearance"
                and not (_CLEARANCE_OBTAINABLE_OK and _clearance_obtainable(text, m))):
            return m.group(0)
    return ''


_REJECT_FOREIGN_LANG = bool(_EXP_CFG["reject_foreign_language_req"])
FOREIGN_LANGUAGES = ('spanish', 'portuguese', 'french', 'german', 'polish', 'italian', 'dutch', 'mandarin',
                     'cantonese', 'japanese', 'korean', 'hebrew', 'arabic')
# A spoken_languages entry that names more than one of them
_LANGUAGE_FAMILIES = {'chinese': ('mandarin', 'cantonese')}
_SPOKEN = {s.strip().lower() for s in _EXP_CFG["spoken_languages"] if s.strip()}
_SPOKEN |= {lang for s in _SPOKEN for lang in _LANGUAGE_FAMILIES.get(s, ())}
_LANGS = '(?:' + '|'.join(FOREIGN_LANGUAGES) + ')'  # every language, to read lists ("Spanish or Portuguese")
# Only the languages the candidate doesn't speak make a requirement
_ASKED_LANGS = [lang for lang in FOREIGN_LANGUAGES if lang not in _SPOKEN]
_LANGUAGE_REQ_RE = re.compile(
    r'\b(?:' + '|'.join(_ASKED_LANGS) + r')\b[^.\n]{0,40}\b(?:required|native|fluent|fluency|conversational|proficien)'
    r'|\b(?:fluent|fluency|native|bilingual|proficien\w*)\b[^.\n]{0,30}\b(?:' + '|'.join(_ASKED_LANGS) + r')\b'
) if _ASKED_LANGS else None
_SPOKEN_RE = re.compile(r'\b(?:' + '|'.join(map(re.escape, sorted(_SPOKEN))) + r')\b') if _SPOKEN else None

_SPECIALTY_REJECT_RULES = [
    {
        "title_re": re.compile(rule["title_pattern"], re.IGNORECASE) if rule.get("title_pattern") else None,
        "yoe_re": re.compile(rule["jd_yoe_pattern"], re.IGNORECASE) if rule.get("jd_yoe_pattern") else None,
        "term_re": re.compile(rule["jd_term_pattern"], re.IGNORECASE) if rule.get("jd_term_pattern") else None,
        "min_mentions": int(rule.get("min_mentions", 3)),
    }
    for rule in (_SKILLS_CFG.get("specialty_reject_rules") or [])
]


_HARD_ASK_RE = re.compile(r'(?<!not )\b(?:required|must)\b')
_MORE_LANGS_RE = re.compile(r'(?:\s*(?:,|/|\bor\b|\band\b)+\s*(?:(?:or|and)\s+)?' + _LANGS + r'\b)*')
# "ideally, fluent in german" and "fluent in german, a plus": a clause that is only the soft wording
_SOFT_LEAD_RE = re.compile(r'^\W*(?:ideally|bonus|even better|nice to have|optional)\s*,\s*$')
_SOFT_TAIL_RE = re.compile(r'^\s*[,;]\s*(?:(?:and|but|is|are|which|though|this|would|be|not|required)\s+){0,4}'
                           + SOFT_ASK_RE.pattern + r'\s*(?:$|[,;)])')


def _soft_language_ask(text, m):
    """True when a language match is itself a soft ask ("Spanish fluency is a plus"), or sits under a nice-to-have
    heading. Soft wording about something else in the same sentence ("Spanish required, Salesforce preferred") or
    in a neighbouring bullet doesn't count, so this is narrower than is_soft_ask."""
    if under_soft_heading(text, m.start()):
        return True
    start = max(text.rfind(c, 0, m.start()) for c in '.\n') + 1
    end = min((i for c in '.\n' if (i := text.find(c, m.end())) >= 0), default=len(text))
    before, after = text[start:m.start()], text[m.end():end]
    after_langs = after[_MORE_LANGS_RE.match(after).end():]
    own, _, _ = after_langs.replace(';', ',').partition(',')
    clause = before.replace(';', ',').rpartition(',')[2] + m.group(0) + own
    if _HARD_ASK_RE.search(clause):
        return False
    return bool(SOFT_ASK_RE.search(clause) or _SOFT_LEAD_RE.search(before) or _SOFT_TAIL_RE.search(after_langs))


_OFF_CENTER_CFG = _SKILLS_CFG.get("off_center_role_check") or {}
_OFF_CENTER_ROLE_RE = (
    re.compile(_OFF_CENTER_CFG["role_statement_pattern"], re.IGNORECASE)
    if _OFF_CENTER_CFG.get("role_statement_pattern") else None
)
_OFF_CENTER_WORD_RE = (
    re.compile(_OFF_CENTER_CFG["off_center_words_pattern"], re.IGNORECASE)
    if _OFF_CENTER_CFG.get("off_center_words_pattern") else None
)
_TARGET_WORD_RE = (
    re.compile(_OFF_CENTER_CFG["target_words_pattern"], re.IGNORECASE)
    if _OFF_CENTER_CFG.get("target_words_pattern") else None
)
_OFF_CENTER_MIN_MENTIONS = int(_OFF_CENTER_CFG.get("min_mentions", 6))
_OFF_CENTER_RATIO = float(_OFF_CENTER_CFG.get("ratio", 1.5))


def _specialty_hit(title, desc, clean_desc):
    """Which specialty_reject_rules entry matched, or ''."""
    for i, rule in enumerate(_SPECIALTY_REJECT_RULES):
        if rule["title_re"] and (m := rule["title_re"].search(title)):
            return f'rule {i + 1} title_pattern matched "{m.group(0)}"'
        if rule["yoe_re"] and (m := rule["yoe_re"].search(desc)):
            return f'rule {i + 1} jd_yoe_pattern matched "{m.group(0)}"'
        if rule["term_re"]:
            n = len(rule["term_re"].findall(clean_desc))
            if n >= rule["min_mentions"]:
                return f'rule {i + 1} jd_term_pattern found {n} times (min_mentions {rule["min_mentions"]})'
    return ''


def _off_center_hit(clean_desc):
    """Detail when the JD describes an adjacent role (by statement or by word counts) rather than the target."""
    if _OFF_CENTER_ROLE_RE and (m := _OFF_CENTER_ROLE_RE.search(clean_desc)):
        return f'role statement "{m.group(0)}"'
    if _OFF_CENTER_WORD_RE and _TARGET_WORD_RE:
        n_off = len(_OFF_CENTER_WORD_RE.findall(clean_desc))
        n_target = len(_TARGET_WORD_RE.findall(clean_desc))
        if n_off >= _OFF_CENTER_MIN_MENTIONS and n_off >= _OFF_CENTER_RATIO * n_target:
            return f'{n_off} off-center words vs {n_target} target words (min {_OFF_CENTER_MIN_MENTIONS}, ratio {_OFF_CENTER_RATIO})'
    return ''


def _met_by_spoken_language(text, m):
    """True when the sentence of a language requirement also names one the candidate speaks ("fluent in Spanish or
    Mandarin" for a Mandarin speaker)."""
    if _SPOKEN_RE is None:
        return False
    start = max(text.rfind(c, 0, m.start()) for c in '.\n') + 1
    end = min((i for c in '.\n' if (i := text.find(c, m.end())) >= 0), default=len(text))
    return bool(_SPOKEN_RE.search(text, start, end))


def _language_hit(full_desc, title):
    if not _REJECT_FOREIGN_LANG or _LANGUAGE_REQ_RE is None:
        return ''
    m = (next((m for m in _LANGUAGE_REQ_RE.finditer(full_desc)
               if not _soft_language_ask(full_desc, m) and not _met_by_spoken_language(full_desc, m)), None)
         or next((m for m in _LANGUAGE_REQ_RE.finditer(title) if not _met_by_spoken_language(title, m)), None))
    return f'"{m.group(0)}"' if m else ''


def requirements_gates(title, desc, full_desc, stack, strong_title):
    """(rule, detail thunk) for each hard reject read from the JD, in the order they are checked. A thunk
    returns '' when the job passes, a detail string, or a (rule, detail) pair that names a narrower rule."""
    clean_desc = strip_markdown(full_desc)
    return (
        ("avoid_keywords", lambda: (t := avoided_tech_hit(desc)) and f'"{t}" asked as a requirement'),
        ("conditional_require_any", lambda: conditional_require_miss(stack, full_desc)),
        ("clearance", lambda: (c := _clearance_hit(desc) or _clearance_hit(title)) and f'"{c}"'),
        ("foreign_language", lambda: _language_hit(full_desc, title)),
        ("specialty_reject_rules", lambda: _specialty_hit(title, desc, clean_desc)),
        ("max_min_yoe", lambda: high_yoe(full_desc) or ''),
        ("off_center_role_check", lambda: '' if strong_title else _off_center_hit(clean_desc)),
        ("max_senior_role_years", lambda: senior_years_hit(full_desc)),
    )
