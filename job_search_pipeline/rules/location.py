"""Stage 3 location rules: where a job may be done, from its location field and the description's remote, onsite,
hybrid, state and time zone wording."""
import re

from job_search_pipeline.core.config import (
    CFG,
)
from job_search_pipeline.core.places import (
    UNSPECIFIED_LOCATIONS,
    US_STATES,
    is_location_count,
)
from job_search_pipeline.rules.wording import strip_markdown
from job_search_pipeline.sources.filter import (
    FOREIGN_CITY_RE,
    FOREIGN_PLACES,
    FOREIGN_RE,
    US_PATTERN,
    is_abroad,
    is_local_metro,
    is_only_abroad,
    is_remote,
    names_foreign_place,
    names_home_country,
    names_only_home_country,
)

_LOC_CFG = CFG["location"]

_JD_LOCAL_METRO_PATTERN = _LOC_CFG["jd_local_metro_pattern"]
_JD_LOCAL_METRO_RE = re.compile(_JD_LOCAL_METRO_PATTERN, re.IGNORECASE) if _JD_LOCAL_METRO_PATTERN else None

_US_TOKEN = _LOC_CFG["country_token_pattern"]
JD_US_REMOTE_RE = re.compile(
    # (?!\w), not \b: there is no word boundary after the last dot of "U.S."
    r'(?i:remote(?:ly)?)[^.\n]{0,50}\b' + _US_TOKEN + r'(?!\w)'
    r'|\b' + _US_TOKEN + r'(?!\w)[- ,(\]]{0,3}(?i:(?:based[- ])?remote)'
    r'|(?i:anywhere in the (?:u\.?s\.?|united states))'
)
_JD_GENERIC_REMOTE_RE = re.compile(
    r'\b(?:fully|100%|completely|entirely) remote\b|\bremote[- ]first\b|\bremote(?:ly)?\b'
    r'|\b(?:full[- ]?time|fully|100%) telework\b|\btelework (?:is )?(?:available|eligible|position|role)\b', re.IGNORECASE
)
# Foreign residency wording ("remote within Canada", "based in Australia"): places from location.foreign_places
_FOREIGN_PLACES = '|'.join(FOREIGN_PLACES)
_JD_FOREIGN_REMOTE_RE = re.compile(
    r'\b(?:remote(?:ly)?|based)\s+(?:(?:with)?in|from)\s+(?:the\s+)?(?:' + _FOREIGN_PLACES + r')\b'
    r'|\banywhere (?:with)?in\s+(?:the\s+)?(?:' + _FOREIGN_PLACES + r')\b'
    r'|\b(?:located|based|reside|residing|living)\s+in\s+(?:[\w .]{0,30},\s*)?(?:the\s+)?(?:'
    + _FOREIGN_PLACES + r')\b'
    # "available for candidates in Latin America", "based in one of our hub countries (UK, Spain)", unless the same
    # sentence also names the home country
    r'|(?:\b(?:available|open|limited|restricted) (?:only )?(?:for|to) (?:candidates|applicants) '
    r'(?:(?:based|located|residing|living) )?in (?:the )?'
    r'|\bbased in one of our [\w ]{0,30}countries \()(?:' + _FOREIGN_PLACES + r')\b(?![^.\n]{0,80}\b' + _US_TOKEN + r'(?!\w))',
    re.IGNORECASE
)
JD_HYBRID_ONSITE_RE = re.compile(
    r'\bhybrid (?:work(?:place)? )?(?:schedule|role|position|model|setting|environment|flexibility|arrangement)'
    r'|\blocal to (?:our|the) [\w .,]{1,40} office'
    r'|\b\d+ days? (?:a |per )?(?:week )?(?:in|on)[- ]?(?:site|office|person)'
    r'|\bon[- ]?site (?:role|position|requirement|required)|\bmust (?:be able to )?(?:commute|relocate)'
    r'|\bin[- ]office (?:role|position)', re.IGNORECASE
)


# "unable to consider applications from candidates based in France": an exclusion, not a requirement
_FOREIGN_EXCLUSION_BEFORE_RE = re.compile(
    r"\b(?:unable to|cannot|can't|can not|won't|will not|do not|don't|not able to)\b[^.\n]{0,60}$"
    r"|\b(?:except|excluding|other than|outside(?: of)?)\b[^.\n]{0,30}$", re.IGNORECASE
)


# "If you are located in the European Economic Area, you have the right to access your personal data"
_PRIVACY_NOTICE_RE = re.compile(
    r'\b(?:personal (?:data|information)|data (?:protection|privacy)|privacy (?:policy|notice|statement|laws?|rights?)|gdpr)\b',
    re.IGNORECASE
)
_SENTENCE_END_RE = re.compile(r'[.\n]')
# The home country as a place, not as in "US hours" or "US-based clients". Case matters: "us" is also a pronoun.
_HOME_PLACE = (r'\b(?P<home>' + _US_TOKEN + r')(?!\w)(?![- ](?i:based|time|hours|business|eastern|central|mountain|pacific|east|west'
               r'|compan|client|customer|team))')
_HOME_PLACE_RE = re.compile(_HOME_PLACE)
_LIST_JOIN = r'(?:\s*[,/&]\s*(?:(?:and/or|and|or)\s+)?|\s+(?:and/or|and|or)\s+)(?:the\s+)?'
# The rest of a list of places that has the home country in it: "(based in Mexico), Canada, or the United States"
_HOME_LISTED_AFTER_RE = re.compile(
    r'(?:' + _LIST_JOIN + r'[A-Z][\w.]*(?: [A-Z][\w.]*){0,2}){0,6}?' + _LIST_JOIN + _HOME_PLACE)


def _in_privacy_notice(text, m):
    """True when the sentence around the match is about personal data, not about where the job may be done."""
    start = max(text.rfind('.', 0, m.start()), text.rfind('\n', 0, m.start())) + 1
    end = _SENTENCE_END_RE.search(text, m.end())
    return bool(_PRIVACY_NOTICE_RE.search(text, start, end.start() if end else len(text)))


def _listed_with_home(text, m):
    """True when the list of places the match starts ("based in Mexico") has the home country in it too."""
    home = _HOME_PLACE_RE.search(m.group(0)) or _HOME_LISTED_AFTER_RE.match(text, m.end())
    return bool(home and names_home_country(home['home'].lower().replace('.', '')))


def foreign_remote_match(text):
    """First remote/residency phrase that names only foreign places, or None. One stated as an exclusion, listed beside
    the home country ("based in Mexico or the United States") or part of a privacy notice doesn't count."""
    for m in _JD_FOREIGN_REMOTE_RE.finditer(text):
        if not (_FOREIGN_EXCLUSION_BEFORE_RE.search(text[max(0, m.start() - 90):m.start()])
                or _listed_with_home(text, m) or _in_privacy_notice(text, m)):
            return m
    return None


# The line scrape.workplace_note adds from the employer's own workplace field
WORKPLACE_LINE_RE = re.compile(r'^Workplace: (Remote|Hybrid|On-site)\b', re.MULTILINE)


# "#LI-Remote": the tag recruiters add so LinkedIn files the posting under the right workplace type
_LI_WORKPLACE_RE = re.compile(r'#LI-(remote|hybrid|on-?site)\b', re.IGNORECASE)


def _stated_workplace(text):
    """'remote', 'hybrid' or 'onsite' when the employer set it as a field or tag, else '' (also when tags disagree)."""
    line = WORKPLACE_LINE_RE.search(text)
    found = {line.group(1)} if line else set(_LI_WORKPLACE_RE.findall(text))
    kinds = {f.lower().replace('-', '') for f in found}
    return kinds.pop() if len(kinds) == 1 else ''


def jd_location_ok(text):
    """For jobs with no feed location, or only the home country: accept only if the JD itself says eligible remote
    or local metro. A workplace type the employer set outranks remote or hybrid wording elsewhere in the text."""
    if _JD_LOCAL_METRO_RE and _JD_LOCAL_METRO_RE.search(text):
        return True
    workplace = _stated_workplace(text)
    if workplace and workplace != 'remote':
        return False
    if JD_US_REMOTE_RE.search(text):
        return True
    if foreign_remote_match(text):
        return False
    if workplace:
        return True
    if JD_HYBRID_ONSITE_RE.search(text):
        return False
    return bool(_JD_GENERIC_REMOTE_RE.search(text))


_N = r'(?:\d|one|two|three|four|five)'
_DAYS_A_WEEK = _N + r'(?:\s*(?:-|to)\s*' + _N + r')?\s+(?:full\s+)?days?\s+(?:a|per|each|every)\s+week'
_IN_PLACE = r'(?:on[- ]?site|in[- ]office|in[- ]person|in the office|at (?:the|our) office)'
_JD_HARD_ONSITE_RE = re.compile(
    r'\b(?:100\s?%|fully|entirely|exclusively)\s+' + _IN_PLACE +
    r'|\brequires? (?:you |employees )?to (?:be|work) ' + _IN_PLACE +
    r"|\b(?:remote|hybrid)(?: (?:and|or|and/or) (?:remote|hybrid))? (?:work )?(?:will not|won't|cannot|can't|is not|isn't)"
    r' (?:be )?(?:considered|available|an option|offered|possible|supported)'
    r'|\bno remote\b|\bnot (?:a remote|eligible for remote|open to remote|remote[- ]eligible)\b'
    r'|\bmust (?:be able to )?(?:commute|relocate)\b'
    r'|\bmust (?:reside|live) within (?:approximately |about |roughly )?(?:an? )?(?:\d|commut|driving|reasonable)'
    r'|\brelocation (?:to [\w ,]{2,30} )?is required\b', re.IGNORECASE
)
_JD_SOFT_ONSITE_RE = re.compile(
    r'\b' + _IN_PLACE + r'\s+(?:role|position|job|requirement|only|presence is required)\b'
    r'|\b(?:this|the) (?:role|position|job) (?:is|will be) (?:an? )?(?:fully )?(?:on[- ]?site|in[- ]office|in[- ]person|hybrid)\b'
    r'|\b' + _DAYS_A_WEEK + r'\s+(?:in|at|from|on)[- ](?:the |our |an? )?(?:office|site|hq|headquarters|studio|campus)'
    r'|\b' + _IN_PLACE + r',?\s+(?:at least\s+)?' + _DAYS_A_WEEK +
    r'|\bhybrid (?:work(?:place)? |office |in-office )?(?:schedule|role|position|model|arrangement|approach|policy|requirement)\b',
    re.IGNORECASE
)
_JD_OPTIONS_RE = re.compile(
    r'\bor (?:fully |100% )?remote(?:ly)?\b|\bremote(?:ly)?,? (?:or|and) (?:hybrid|on-?site)'
    r'|\bremote,\s*hybrid\b', re.IGNORECASE
)
_JD_NEGATED_BEFORE_RE = re.compile(r"\b(?:not|no|never|isn't|without)\s+(?:an?\s+|the\s+)?$", re.IGNORECASE)
# "Lunch, snacks & coffee (in-office only)": who gets a perk, not where the job is. Only "... only" wording reads that
# way: "benefits (fully onsite in Dallas)" is about the job.
_JD_PERK_BEFORE_RE = re.compile(
    r'\b(?:lunch(?:es)?|snacks?|coffee|meals?|commuter|parking|gym|fitness|perks?|benefits?|stipend)\b[^.\n()]{0,40}\(\s*$', re.IGNORECASE)
# "This role is remote, but preference is for a hybrid arrangement"
_JD_REMOTE_PREFERENCE_RE = re.compile(r'\bis (?:fully )?remote\b[^.\n]{0,20}\bprefer\w*\b[^.\n]{0,30}$', re.IGNORECASE)
_JD_OPTIONAL_RE = re.compile(r'\boptional\b', re.IGNORECASE)
_INDEED_WORK_LOCATION_RE = re.compile(r'\bwork location:\s*((?:in person|hybrid remote in|on the road)[^\n]{0,50})', re.IGNORECASE)
_JD_LOCATION_LINE_RE = re.compile(r'\blocations?\s*:\s*([^\n|]{2,60})', re.IGNORECASE)
_OFFICE_LOCATIONS_RE = re.compile(r'\b(?:office|offices|other|our|hub|headquarters)\s*$', re.IGNORECASE)
_LOCATION_LINE_END_RE = re.compile(r'\s{2,}|\s+(?:type|job type|department|team|employment|salary|compensation|about|reports)\b', re.IGNORECASE)
# A location line naming hybrid/onsite work ("Location: Durham, NC (Hybrid - 2 weeks onsite)"), unless remote is
# offered first or as an alternative ("Remote (US) or hybrid in NYC")
_LOCATION_ARRANGEMENT_RE = re.compile(r'\b(?:hybrid|on[- ]?site|in[- ]office|in[- ]person)\b')


def _onsite_passage(text, patterns):
    """First passage matching one of `patterns` that is not negated, optional, or one of several options."""
    for pattern in patterns:
        for m in pattern.finditer(text):
            window = text[max(0, m.start() - 80):m.end() + 80]
            if (_JD_OPTIONS_RE.search(window) or _JD_OPTIONAL_RE.search(window)
                    or _JD_NEGATED_BEFORE_RE.search(text[max(0, m.start() - 15):m.start()])
                    or (m.group(0).lower().endswith('only')
                        and _JD_PERK_BEFORE_RE.search(text[max(0, m.start() - 80):m.start()]))
                    or _JD_REMOTE_PREFERENCE_RE.search(text[max(0, m.start() - 80):m.start()])):
                continue
            return text[max(0, m.start() - 40):m.end() + 40].replace('\n', ' ').strip()
    return ''


def hard_onsite_passage(text):
    """JD passage that flatly requires onsite work or relocation ('' when there is none). Safe to drop on
    without reading further, unlike hybrid-policy or office-perk wording, which needs the full stage-3 check."""
    return _onsite_passage(strip_markdown(text or ''), (_JD_HARD_ONSITE_RE,))


_STATE_NAME_TO_ABBR = {name: abbr for abbr, name in US_STATES.items()}
_STATE_NAMES = '|'.join(sorted(_STATE_NAME_TO_ABBR, key=len, reverse=True))
# Abbreviations are matched upper-case only: "in", "or", "me", "ok" and "hi" are words too
_STATE_TOKEN = r'(?:(?i:' + _STATE_NAMES + r')|' + '|'.join(a.upper() for a in US_STATES) + r')(?![\w.])'
_STATE_LIST = _STATE_TOKEN + r'(?:\s*(?:,|/|&|,?\s*(?i:or|and))\s*' + _STATE_TOKEN + r')*'
_STATE_TOKEN_RE = re.compile(_STATE_TOKEN)
# The candidate's own state(s) and time zone(s). Both rules below are off until these are configured.
_HOME_STATES = {_STATE_NAME_TO_ABBR.get(s.lower(), s.lower()) for s in (_LOC_CFG.get("home_states") or [])}
_HOME_TIMEZONES = {t.lower() for t in (_LOC_CFG.get("home_timezones") or [])}
# "Remote - CA", "Remote in Texas", "(Remote, NC only)" in a title or a feed location
_REMOTE_STATE_RE = re.compile(r'(?i:\bremote)\s*(?:(?i:in|within)\s+|[-–—:,]\s*)(' + _STATE_LIST + r')\s*(?:(?i:only)\b|[)\]]|$)')
# "must reside in MA, IN, or TX", "candidates must be located in one of the following states: ..."
_RESIDENCY_STATES_RE = re.compile(
    r'(?i:\b(?:must|required to|need to|needs to|have to|only (?:hire|consider)s? candidates (?:who|that)'
    r'|(?<!not )(?:open|limited|restricted) to (?:\w+ ){0,2}(?:applicants|candidates) (?:who|that)))'
    r'[^.\n]{0,40}?(?i:\b(?:resid\w+|live|living|located|based)\s+(?:with)?in)\s+'
    r'(?i:(?:one of )?(?:the )?(?:following )?(?:states?|locations?)\s*(?:of\s+)?:?\s*)?(' + _STATE_LIST + r')'
)
_TZ_ABBR_TO_NAME = {
    'est': 'eastern', 'edt': 'eastern', 'et': 'eastern',
    'cst': 'central', 'cdt': 'central', 'ct': 'central',
    'mst': 'mountain', 'mdt': 'mountain', 'mt': 'mountain',
    'pst': 'pacific', 'pdt': 'pacific', 'pt': 'pacific',
}
# Abbreviations match upper case only, so "pt" or "mt" inside ordinary text is not read as a zone
_TZ_ABBRS = r'(?-i:(?:' + '|'.join(sorted((a.upper() for a in _TZ_ABBR_TO_NAME), key=len, reverse=True)) + r')\b)'
_TZ_NAMES = r'(?:eastern|central|mountain|pacific|' + _TZ_ABBRS + r')'
_TZ_LIST = _TZ_NAMES + r'(?:\s*(?:,|/|,?\s*(?:or|and))\s*' + _TZ_NAMES + r')*'
# Residency only: "must be located in the Eastern or Central time zone", "remote restricted to Central or
# Eastern time", "must be based in EST", "restricted to the ET or CT time zones". Working-hours wording
# ("candidates from the US only (EST time zone)", "work EST hours") is left alone: it sets hours, not residence.
_RESIDENCY_TZ_RE = re.compile(
    r'\b(?:(?:located|based|resid\w+|live|living)\s+(?:with)?in|(?:can|must|should|to) be (?:with)?in|restricted to|limited to)\s+(?:the\s+)?'
    r'(?:(' + _TZ_LIST + r')\s+(?:standard\s+)?time(?:\s*zones?)?\b'
    r'|(' + _TZ_ABBRS + r'(?:\s*(?:,|/|,?\s*(?:or|and))\s*' + _TZ_ABBRS + r')*)(?!\s+(?:hours|business))\b)', re.IGNORECASE
)
_TZ_NAME_RE = re.compile(_TZ_NAMES, re.IGNORECASE)


def _tz_zones(listed):
    """Canonical zone names ('eastern', ...) from a matched list of zone names and abbreviations."""
    return {_TZ_ABBR_TO_NAME.get(z.lower(), z.lower()) for z in _TZ_NAME_RE.findall(listed)}


_TZ_CONNECTOR = r'\s*(?:,|/|&|,?\s*(?:or|and))\s*'
# MT and CT are also Montana and Connecticut. A state-code match followed by "time (zone)" or listed with a
# zone-only abbreviation ("MT or PT") is a time zone list, so the state rule leaves it to the time zone rule.
_TZ_ONLY_ABBRS = r'(?-i:(?:' + '|'.join(sorted((a.upper() for a in _TZ_ABBR_TO_NAME if a not in US_STATES),
                                               key=len, reverse=True)) + r')\b)'
_TZ_AFTER_STATES_RE = re.compile(
    r'(?:\s+(?:standard\s+)?time\b|(?:' + _TZ_CONNECTOR + r'[A-Z]{2}\b)*' + _TZ_CONNECTOR + _TZ_ONLY_ABBRS + r')', re.IGNORECASE
)
# Further zones after a time zone match: "in MT time zone or PT time zone", "in the Eastern time zone or Pacific"
_TZ_CONTINUATION_RE = re.compile(
    _TZ_CONNECTOR + r'(?:the\s+)?(' + _TZ_NAMES + r')(?:\s+(?:standard\s+)?time(?:\s*zones?)?\b)?', re.IGNORECASE
)


def _residency_tz_zones(text, m):
    """Zones named by a time zone residency match, plus any listed right after it."""
    zones, end = _tz_zones(m.group(1) or m.group(2)), m.end()
    while (more := _TZ_CONTINUATION_RE.match(text, end)):
        zones |= _tz_zones(more.group(1))
        end = more.end()
    return zones


_REMOTE_ALTERNATIVE_RE = re.compile(r'\bremote(?:ly)?\b|\b(?:anywhere|elsewhere)\b', re.IGNORECASE)


def _other_states_only(state_list):
    """True when a matched list of states names none of the candidate's home states."""
    states = {_STATE_NAME_TO_ABBR.get(s.lower(), s.lower()) for s in _STATE_TOKEN_RE.findall(state_list)}
    return bool(states) and not (states & _HOME_STATES)


# Labels of the sites fetched through jobspy (sources/linkedin_indeed.JOBSPY_SITE_LABELS), whose location
# field is rewritten
_JOBSPY_ATS = ('linkedin', 'indeed', 'glassdoor', 'ziprecruiter', 'google jobs')


def remote_restriction(job, text):
    """Wording that limits a remote role to states or time zones the candidate is not in, or ''.
    These are stated outright in the title, feed location or JD, so they need no AI review."""
    if _HOME_STATES:
        fields = [job.get('title') or '']
        # jobspy locations are rewritten by sources/linkedin_indeed.py ("Remote (City, ST)"), not a restriction
        if (job.get('ats') or '').lower() not in _JOBSPY_ATS:
            fields.append(job.get('location') or '')
        for field in fields:
            m = _REMOTE_STATE_RE.search(field)
            if m and _other_states_only(m.group(1)):
                return m.group(0).strip(' )]')
        for m in _RESIDENCY_STATES_RE.finditer(text):
            # "...located in Texas or work remotely" offers a way out; leave those to the AI review
            if _TZ_AFTER_STATES_RE.match(text, m.end()):
                continue
            if _other_states_only(m.group(1)) and not _REMOTE_ALTERNATIVE_RE.search(text[m.end():m.end() + 60]):
                return m.group(0).replace('\n', ' ').strip()[:140]
    if _HOME_TIMEZONES:
        for m in _RESIDENCY_TZ_RE.finditer(text):
            zones = _residency_tz_zones(text, m)
            if zones and not (zones & _HOME_TIMEZONES):
                return m.group(0).replace('\n', ' ').strip()
    return ''


def jd_logistics_block(job):
    """Return the JD passage that rules the job out on location/work-arrangement, or '' when eligible."""
    loc = job.get('location') or ''
    if is_local_metro(loc):
        return ''
    text = strip_markdown(job.get('description_full') or job.get('description_ai') or '')

    m = _INDEED_WORK_LOCATION_RE.search(text)
    if m and not is_local_metro(m.group(1)):
        return m.group(0).strip()

    us_remote_stated = bool(JD_US_REMOTE_RE.search(text))
    for m in _JD_LOCATION_LINE_RE.finditer(text):
        if us_remote_stated or _OFFICE_LOCATIONS_RE.search(text[max(0, m.start() - 12):m.start()]):
            continue
        value = _LOCATION_LINE_END_RE.split(m.group(1))[0].lower()
        foreign = FOREIGN_RE.search(value) or FOREIGN_CITY_RE.search(value)
        if foreign and not (US_PATTERN.search(value) or 'anywhere' in value or is_local_metro(value)):
            return m.group(0).strip()[:120]
        arrangement = _LOCATION_ARRANGEMENT_RE.search(value)
        if (arrangement and not is_local_metro(value) and 'remote' not in value[:arrangement.start()]
                and not _JD_OPTIONS_RE.search(value)):
            return m.group(0).strip()[:120]

    if _JD_LOCAL_METRO_RE and _JD_LOCAL_METRO_RE.search(text):
        return ''

    inferred = (job.get('ats') or '').lower() in _JOBSPY_ATS
    trusted_remote = not inferred and (job.get('remote') is True or 'remote' in loc.lower())
    patterns = (_JD_HARD_ONSITE_RE,) if trusted_remote else (_JD_HARD_ONSITE_RE, _JD_SOFT_ONSITE_RE)
    passage = _onsite_passage(text, patterns)
    if passage:
        return passage

    m = foreign_remote_match(text)
    if m and not JD_US_REMOTE_RE.search(text):
        return m.group(0)
    return remote_restriction(job, text)


_TITLE_BRACKET_RE = re.compile(r'[(\[]([^)\]]*)[)\]]')


def location_reject_reason(job, title, loc):
    """Non-allowed country in location/title, or a named location that is neither remote nor local metro."""
    employer = job.get('employer_location') or ''
    if is_only_abroad(employer):
        return f'the employer\'s own posting gives its location as "{employer}", not the home country'
    foreign = FOREIGN_RE.search(loc) or FOREIGN_RE.search(title)
    if foreign and not names_home_country(loc):
        return f'names "{foreign.group(0)}" (location.foreign_places) and not the home country'
    if is_abroad(loc):
        return f'"{loc}" names a city in location.foreign_cities and not the home country'
    # jobspy fills in "Remote, USA" from the search itself, so "(Mexico)" in the title says more
    bracketed = _TITLE_BRACKET_RE.findall(title) if (job.get('ats') or '').lower() in _JOBSPY_ATS else []
    if abroad := next((b for b in bracketed if names_foreign_place(b)), None):
        return f'title says "({abroad})" (location.foreign_places)'
    remote_or_local = (job.get('remote') is True or is_remote(loc) or is_local_metro(loc))
    if not (loc.strip() in UNSPECIFIED_LOCATIONS or is_location_count(loc) or names_only_home_country(loc)
            or remote_or_local):
        return f'"{loc}" is neither remote nor in location.local_metro_patterns'
    return ''
