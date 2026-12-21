"""Dependency-free setup for a first US-based search: interactive, or driven by flags (for scripts and agents).

`--add-titles`, `--add-skills`, `--add-nearby` and `--whole-state` extend an existing config instead, keeping every
derived field (search terms, title patterns, local-metro patterns) in step, so tuning never means editing
escaped regexes by hand.
"""
import argparse
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap

from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.env import ROOT_DIR, load_env_files
from job_search_pipeline.core.places import US_CITIES
from job_search_pipeline.core.places import US_STATES as POSTING_STATES

# Upper-case here, as people type them. Puerto Rico is a place to search from, though the rules that read postings
# leave it out: "PR" in a title is as likely public relations
US_STATES = {**{code.upper(): name for code, name in POSTING_STATES.items()}, "PR": "puerto rico"}
# Postal codes, so "Round Rock, TX" typed into the comma-separated nearby list does not add "TX" as a local city
US_STATE_CODES = set(US_STATES)
US_STATE_NAMES = {*US_STATES.values(), "usa", "us", "united states"}

# What may sit between a title's words in a posting: "Software Engineer Full Stack" also matches
# "Software Engineer, Full Stack", "Software Engineer - Full Stack" and "Software Engineer (Full Stack)"
_WORD_GAP = r"[\s,:/|()\u2013\u2014-]+"

# Title words postings spell three ways ("Full Stack", "Full-Stack", "Fullstack"): each matches all three
_COMPOUND_RE = re.compile(r"\b(full)[\s-]?(stack)\b|\b(front|back)[\s-]?(end)\b")
_COMPOUND_PATTERNS = {"fullstack": r"full[\s-]?stack", "frontend": r"front[\s-]?end", "backend": r"back[\s-]?end"}
# A "*" between title words stands for up to this many words: "Principal * Engineer" also finds "Principal
# Engineer" and "Principal Catheter Manufacturing Engineer". Never added on its own: "Product Manager" must not
# find "Product Marketing Manager".
WILDCARD = "*"
WILDCARD_WORDS = 3
_ANY_WORDS = "(?:" + _WORD_GAP + r"[^\s,:/|()–—-]+){0," + str(WILDCARD_WORDS) + "}"
GOOD_SKILL_COUNT = 6
FIRST_SEARCH = "uv run job-search first-run"


def _flexible(text):
    """Lower-case regex for `text`: words joined by spaces or punctuation (_WORD_GAP), compound words in any
    common spelling, and a "*" between words standing for up to WILDCARD_WORDS more words."""
    text = _COMPOUND_RE.sub(lambda m: "".join(g for g in m.groups() if g), text.lower())
    pattern, wildcard = "", False
    for word in text.split():
        if word == WILDCARD:
            wildcard = bool(pattern)  # a leading "*" stands for nothing: a title already finds longer ones
            continue
        piece = _COMPOUND_PATTERNS.get(word, re.escape(word))
        pattern = piece if not pattern else pattern + (_ANY_WORDS if wildcard else "") + _WORD_GAP + piece
        wildcard = False
    return pattern


def search_term(title):
    """A title as job sites are searched for it: without its "*" wildcards, which their own search can't read."""
    return " ".join(word for word in title.split() if word != WILDCARD)


def _phrase(text):
    """A lower-case regex for `text` as a whole phrase: not inside a longer word, even when it starts or ends
    with punctuation (".NET Developer", "C++ Developer")."""
    return r"(?<!\w)" + _flexible(text) + r"(?!\w)"


def _strong_phrase(text):
    """The phrase for strong_target_patterns, which the pipeline wraps in \\b...\\b: a \\b cannot sit beside an
    edge character such as the "." in ".NET", so a multi-word title drops its edge punctuation."""
    trimmed = re.sub(r"^\W+|\W+$", "", text)
    return _flexible(trimmed) if " " in trimmed else re.escape(text.lower())


def _hn_pattern(patterns):
    return "(" + "|".join(patterns) + ")"


def _metro_pattern(patterns):
    return r"\b(?:" + "|".join(patterns) + r")\b"


def _split(text):
    """Comma-separated text as a list, trimmed, with case-insensitive duplicates dropped."""
    values = []
    seen = set()
    for item in text.split(","):
        item = item.strip()
        if item and item.casefold() not in seen:
            values.append(item)
            seen.add(item.casefold())
    return values


def _whole_number(text, default):
    """A whole number of 0 or more ("$80,000" allowed), `default` when blank, or None when invalid."""
    value = text.strip().replace(",", "").replace("$", "")
    if not value:
        return default
    return int(value) if value.isascii() and value.isdigit() else None


def _valid_city(city):
    return not city or bool(city.split(",", 1)[0].strip())


def non_us_warning(city):
    """A warning when `city` names a state or country that is not a US one, else None."""
    if "," not in city:
        return None
    region = city.split(",", 1)[1].strip()
    if not region or region.upper() in US_STATE_CODES or region.lower() in US_STATE_NAMES:
        return None
    return (f"\"{region}\" is not a US state. Setup builds US searches (US Indeed, US remote "
            "rules), so results may be poor; see docs/configuration.md#location-rules to search elsewhere.")


def state_code(region):
    """The postal code for a state written as a code or a name ("OR", "Oregon"), else None."""
    region = (region or "").strip()
    if region.upper() in US_STATES:
        return region.upper()
    return next((code for code, name in US_STATES.items() if name == region.lower()), None)


# A metro area written as one name ("Minneapolis-St. Paul", "Dallas/Fort Worth"): postings name one of its cities
_METRO_SEPARATOR_RE = re.compile(r"\s*(?:/|–|—|\s-\s)\s*")


def city_names(city):
    """The place names in the city answer, without its state. A metro area ("Minneapolis-St. Paul, MN", "Dallas/Fort
    Worth, TX") is one name per city, since postings name only one of them and the whole name would match none. A bare
    hyphen splits only after a large city's name, so a hyphenated city ("Winston-Salem") stays whole."""
    names = []
    for name in _METRO_SEPARATOR_RE.split(city.split(",", 1)[0]):
        parts = [p.strip() for p in name.split("-")]
        names += parts if len(parts) > 1 and parts[0].lower() in US_CITIES else [name.strip()]
    return [n for n in names if n]


# First words postings abbreviate in some places and not others: "St. Paul", "St Paul" and "Saint Paul" are one city
_PLACE_PREFIXES = {
    **dict.fromkeys(("st", "saint"), r"(?:st\.?|saint)"),
    **dict.fromkeys(("ft", "fort"), r"(?:ft\.?|fort)"),
    **dict.fromkeys(("mt", "mount"), r"(?:mt\.?|mount)"),
}


def place_pattern(name):
    """Lower-case regex for a place name; a first word of St./Saint, Ft./Fort or Mt./Mount matches every spelling."""
    first, _, rest = name.lower().strip().partition(" ")
    prefix = _PLACE_PREFIXES.get(first.rstrip("."))
    return prefix + re.escape(" " + rest.strip()) if prefix and rest.strip() else re.escape(name.lower().strip())


def local_places(city, nearby):
    """[(name, state code or None)] for the city (each city of a metro area) and each nearby name. A state typed after
    a nearby name ("Vancouver, WA" splits into "Vancouver", "WA") is that name's state; the rest share the city's."""
    home = state_code(city.split(",", 1)[1]) if "," in city else None
    places = [(name, home) for name in city_names(city)]
    home_count = len(places)
    for name in nearby:
        code = state_code(name)
        if code and code == name.strip().upper():
            if len(places) > home_count:
                places[-1] = (places[-1][0], code)
            continue
        places.append((name, home))
    return places


# A state's postal code where a posting's location gives it: "Fridley, MN", "MN - Fridley", "US-MN-Minneapolis",
# "Fridley, MN 55432". Never after a plain space, since IN, OR, ME and OK are words too ("Remote in US").
_STATE_CODE_BEFORE = r"(?:(?<=,)|(?<=, )|(?<=-)|(?<=- )|(?<=;)|(?<=; )|(?<=\()|(?<=\| )|^)"
_STATE_CODE_AFTER = r"(?=\s*(?:$|[,;|()/-]|\d{5}\b|usa?\b|united\b))"
# State names that are also part of another place's name: West Virginia, Washington, D.C.
_STATE_NAME_GUARDS = {"VA": r"(?<!west )"}
_STATE_NAME_TAILS = {"WA": r"(?!,?\s*d\.?c\b)"}


def state_patterns(code):
    """local_metro_patterns entries that make every posting in the state `code` local, by its name or postal code."""
    name = US_STATES[code].replace(" ", r"\s+")
    return [_STATE_NAME_GUARDS.get(code, "") + name + _STATE_NAME_TAILS.get(code, ""),
            _STATE_CODE_BEFORE + code.lower() + _STATE_CODE_AFTER]


def other_state_patterns(places):
    """local_metro_exclude_patterns entries so a local name doesn't match a namesake in another state: one per state,
    names without one are skipped. For Portland, OR they set aside "Portland, ME", "Portland Maine" and "Portland-Maine",
    a longer name in another state ("Portland Heights, TX"; Rochester, MN must skip "Rochester Hills, MI"), and the
    state first, as some job boards write it ("ME - Portland", "US-ME-Portland")."""
    by_state = {}
    for name, code in places:
        if code:
            by_state.setdefault(code, []).append(place_pattern(name))
    patterns = []
    for code, names in by_state.items():
        others = [c.lower() for c in US_STATES if c != code]
        others += [n.replace(" ", r"\s+") for c, n in US_STATES.items() if c != code]
        name, state = "|".join(names), "|".join(sorted(others, key=len, reverse=True))
        # In "Seattle, WA, Portland, OR" the state before the name is the last city's
        home = "|".join((code.lower(), US_STATES[code].replace(" ", r"\s+")))
        at_home = f"(?!\\s*[,-]?\\s*(?:{home})\\b)"
        patterns.append(f"(?:(?:{name})\\s*[,-]?\\s*(?:{state})"
                        f"|(?:{name})(?!\\s+(?:or|and)\\b)(?:[\\s-]+\\w+){{1,2}}\\s*[,-]\\s*(?:{state})"
                        f"|(?:{state})\\s*[,-]\\s*(?:{name}){at_home})")
    return patterns


PROMPT = "   > "
MAX_WIDTH = 88


def _width():
    return max(40, min(shutil.get_terminal_size((80, 24)).columns, MAX_WIDTH) - 1)


def _say(text, indent=0):
    """Print `text` wrapped to the terminal (at most MAX_WIDTH), every line indented by `indent` spaces."""
    pad = " " * indent
    print(textwrap.fill(text, _width(), initial_indent=pad, subsequent_indent=pad))


def _question(title, *notes, step=None):
    """A question: a blank line, the numbered title, then its notes indented under it."""
    print()
    label = f"{step}. " if step else "   "
    print(textwrap.fill(title, _width(), initial_indent=label, subsequent_indent="   "))
    for note in notes:
        _say(note, indent=3)


def _list(minimum=1):
    while True:
        values = _split(input(PROMPT))
        if len(values) >= minimum:
            return values
        _say(f"Please enter at least {minimum}, separated by commas.", indent=3)


def _number(default):
    while True:
        value = _whole_number(input(PROMPT), default)
        if value is not None:
            return value
        _say("Please enter a whole number of 0 or more, or press Enter to skip.", indent=3)


def home_state(city):
    """The postal code of the state in the city answer ("Austin, TX", "Austin, Texas"), or None."""
    return state_code(city.split(",", 1)[1]) if "," in city else None


def _unique(values):
    return list(dict.fromkeys(values))


def make_config(titles, skills, city, nearby, salary, years, languages=(), whole_state=False):
    """Translate plain text answers into the existing configuration format."""
    patterns = [_phrase(title) for title in titles]
    searches = [["indeed", "Remote", "", 40]]
    location = {}
    if city:
        places = local_places(city, nearby)
        local_patterns = _unique(place_pattern(name) for name, _ in places)
        state = home_state(city)
        if whole_state and state:
            local_patterns += state_patterns(state)
        location = {
            "local_display_name": city,
            "local_metro_patterns": local_patterns,
            "jd_local_metro_pattern": _metro_pattern(local_patterns),
        }
        excludes = other_state_patterns(places)
        if excludes:
            location["local_metro_exclude_patterns"] = excludes
        # A job site searches near one place: the metro area's first city, not a name no posting uses
        names = city_names(city)
        region = city.split(",", 1)[1].strip() if "," in city else ""
        searches += [["indeed", city if len(names) == 1 else ", ".join(filter(None, [names[0], region])), "", 20]]
    experience = {"max_min_yoe": years}
    if languages:
        experience["spoken_languages"] = [language.lower() for language in languages]
    return {
        "sources": {"search_terms": _unique(search_term(title) for title in titles), "searches": searches},
        "location": location,
        "titles": {
            "target_patterns": patterns,
            "strong_target_patterns": [_strong_phrase(title) for title in titles],
            "exclude_seniority_patterns": [],
            "hn_role_pattern": _hn_pattern(patterns),
        },
        "skills_and_scoring": {
            "core_strengths": [skill.lower() for skill in skills],
            "detect_stack_keywords": skills,
            "min_sync_score": 55,
        },
        "compensation": {"min_salary": salary},
        "experience": experience,
    }


def _state_title(code):
    return US_STATES[code].title() if code else ""


def summary(titles, skills, city, nearby, salary, years, languages=(), whole_state=False):
    """The answers in plain words, for the confirmation before saving."""
    where = "remote only"
    if city:
        names = city_names(city)
        places = [*(names if len(names) > 1 else []), *nearby]
        where = f"remote, plus local jobs in {city}" + (f" ({', '.join(places)})" if places else "")
        where += f", and anywhere in {_state_title(home_state(city))}" if whole_state and home_state(city) else ""
    return "\n".join([
        f"  Titles:    {', '.join(titles)}",
        f"  Skills:    {', '.join(skills)}",
        f"  Where:     {where}",
        f"  Min pay:   {f'${salary:,}' if salary else 'no minimum'}",
        f"  Max years: {years if years != 99 else 'no limit'}",
        f"  Languages: {', '.join(['English', *languages])}",
    ])


def _ask_once():
    _question("Job titles you want, separated by commas",
              "Write them as postings do. A title also finds longer ones (\"Product Manager\" finds \"Senior "
              "Product Manager\"), and \"Full Stack\", \"Front End\" and \"Back End\" match every spelling. "
              "Leave out commas inside a title: \"Software Engineer Full Stack\" also finds \"Software Engineer, "
              "Full Stack\" and \"Software Engineer - Full Stack\". A * between words stands for up to "
              f"{WILDCARD_WORDS} more: \"Principal * Engineer\" also finds \"Principal Mechanical Design Engineer\".",
              "Example: Product Manager, Project Manager", step=1)
    titles = _list()
    _question("Your skills, separated by commas (at least 3)",
              "Tools, methods and domains as postings write them. They drive the match score.",
              "Example: planning, communication, budgeting", step=2)
    skills = _list(minimum=3)
    if len(skills) < GOOD_SKILL_COUNT:
        _question(f"Any more skills? {GOOD_SKILL_COUNT}-10 specific ones find far more good matches than 3.",
                  "Press Enter to skip.")
        skills += [s for s in _list(minimum=0) if s.casefold() not in {k.casefold() for k in skills}]
    _question("US city and state for local jobs",
              "Press Enter to search remote jobs only.", "Example: Austin, TX", step=3)
    while True:
        city = input(PROMPT).strip()
        if _valid_city(city):
            break
        _say("Please start with a city name, e.g. Austin, TX.", indent=3)
    warning = non_us_warning(city)
    if warning:
        _say(f"Note: {warning}", indent=3)
    nearby = []
    if city:
        _question("Nearby cities that also count as local",
                  "Cities in your state need no state. For one in another state, put its state after it. Each name "
                  "then ignores same-named cities in other states. Press Enter for none.",
                  "Example: Round Rock, Cedar Park, Texarkana, AR")
        nearby = _list(minimum=0)
    whole_state = False
    if home_state(city):
        _question(f"Count jobs anywhere in {_state_title(home_state(city))} as local? [y/N]",
                  "Say yes if you would commute or move anywhere in the state: postings name suburbs and towns "
                  "you might not think to list.")
        whole_state = input(PROMPT).strip().lower() in ("y", "yes")
    _question("Minimum annual salary in USD", "Press Enter for no minimum.", step=4)
    salary = _number(0)
    _question("Most years of experience a job may ask for", "Press Enter for no limit.", step=5)
    years = _number(99)
    _question("Languages other than English you can work in, separated by commas",
              "Jobs that require another language are left out; ones that require these are kept. Press Enter "
              "for none.", "Example: Spanish, Mandarin", step=6)
    languages = _list(minimum=0)
    return titles, skills, city, nearby, salary, years, languages, whole_state


def _ask():
    """The setup answers from interactive prompts, confirmed by the person, or None when cancelled."""
    print("Job search setup")
    print("================")
    _say("Your answers stay on this computer. When you search, your job titles and location are sent to the "
         "job sites. This setup is for US-based searches: remote jobs, plus local ones if you give a city. "
         "Press Ctrl+C to stop at any time.")
    try:
        while True:
            answers = _ask_once()
            print("\nYour search")
            print(summary(*answers))
            print()
            if input("Save this search? [Y/n] ").strip().lower() in ("", "y", "yes"):
                return answers
            print("\nLet's go through the questions again.")
    except (EOFError, KeyboardInterrupt):
        return None


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="job-search setup",
        description="Create a starter config.json. With no flags it asks questions; with --titles and --skills it "
                    "runs without prompts (for scripts and AI agents). It never replaces an existing config. "
                    "--add-titles, --add-skills, --add-nearby and --whole-state on their own extend an existing "
                    "config instead.",
    )
    parser.add_argument("--titles", help='job titles, comma-separated (e.g. "Product Manager, Project Manager"); '
                                         f'a * between words stands for up to {WILDCARD_WORDS} more words')
    parser.add_argument("--skills", help="at least 3 skills, comma-separated")
    parser.add_argument("--city", default="", help='US city and state for local jobs (e.g. "Austin, TX"); '
                                                   "omit for remote only")
    parser.add_argument("--nearby", default="", help="nearby city names without the state, comma-separated")
    parser.add_argument("--min-salary", default="", help="minimum annual salary in USD (omit for no minimum)")
    parser.add_argument("--max-years", default="", help="most years of experience a job may require "
                                                        "(omit for no limit)")
    parser.add_argument("--languages", default="", help="languages other than English you can work in, "
                                                        "comma-separated; jobs requiring them are kept")
    parser.add_argument("--whole-state", action="store_true",
                        help="count jobs anywhere in --city's state as local (on its own: add that to an existing "
                             "config)")
    update = parser.add_argument_group("extend an existing config")
    update.add_argument("--add-titles", help="job titles to add to the search, comma-separated")
    update.add_argument("--add-skills", help="skills to add to the score, comma-separated")
    update.add_argument("--add-nearby", help="nearby city names to count as local, comma-separated")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the config that would be written and write nothing")
    return parser, parser.parse_args(argv)


def _answers_from_flags(parser, args):
    """The setup answers from flags, validated the way the interactive prompts validate them."""
    titles, skills = _split(args.titles or ""), _split(args.skills or "")
    city = args.city.strip()
    salary, years = _whole_number(args.min_salary, 0), _whole_number(args.max_years, 99)
    if not titles:
        parser.error("--titles needs at least one job title")
    if len(skills) < 3:
        parser.error("--skills needs at least 3 skills, separated by commas")
    if not _valid_city(city):
        parser.error('--city must start with a city name, e.g. "Austin, TX"')
    if salary is None or years is None:
        parser.error("--min-salary and --max-years take a whole number of 0 or more")
    if args.whole_state and not home_state(city):
        parser.error('--whole-state needs --city with a US state, e.g. "Austin, TX"')
    if args.nearby and not city:
        print("Note: --nearby is ignored without --city.", file=sys.stderr)
    return (titles, skills, city, _split(args.nearby) if city else [], salary, years, _split(args.languages),
            args.whole_state)


def config_path():
    """The config the pipeline will read, resolved exactly as core/config.py does (no ~ expansion)."""
    return os.path.abspath(os.environ.get("JOB_PIPELINE_CONFIG") or os.path.join(ROOT_DIR, "config.json"))


def save_config(path, config):
    """Write `config` to `path` atomically, first copying an existing file to `<path>.bak`. Returns the backup
    path, or None when there was nothing to back up."""
    backup = None
    if os.path.exists(path):
        backup = path + ".bak"
        shutil.copy2(path, backup)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return backup


def _current(config, section, key):
    """A setting from `config`, or its built-in default when the config leaves it out."""
    value = (config.get(section) or {}).get(key)
    return json.loads(json.dumps(DEFAULTS.get(section, {}).get(key))) if value is None else value


def _append(values, new, key=str.casefold):
    seen = {key(v) for v in values}
    added = [v for v in new if key(v) not in seen]
    return [*values, *added], added


def _update_jd_pattern(location, old_patterns, added, notes):
    """Rebuild jd_local_metro_pattern from local_metro_patterns, unless it was hand-written (then a note)."""
    jd = location.get("jd_local_metro_pattern")
    if jd is None or jd == _metro_pattern(old_patterns):
        location["jd_local_metro_pattern"] = _metro_pattern(location["local_metro_patterns"])
    elif added:
        notes.append("location.jd_local_metro_pattern is hand-written, so it was left alone; add the new "
                     "places to it yourself.")


def extend_config(config, titles=(), skills=(), nearby=(), whole_state=False):
    """(updated copy of `config`, notes): `titles`, `skills` and `nearby` added to every field derived from them, and
    with `whole_state` every posting in the local city's state counted as local. A hand-written hn_role_pattern or
    jd_local_metro_pattern is left alone, with a note."""
    config = json.loads(json.dumps(config))
    notes = []
    if titles:
        sources, title_cfg = config.setdefault("sources", {}), config.setdefault("titles", {})
        old_patterns = _current(config, "titles", "target_patterns")
        sources["search_terms"], _ = _append(_current(config, "sources", "search_terms"),
                                             _unique(search_term(t) for t in titles))
        new = [t for t in titles if _phrase(t) not in old_patterns]
        title_cfg["target_patterns"] = [*old_patterns, *[_phrase(t) for t in new]]
        title_cfg["strong_target_patterns"], _ = _append(_current(config, "titles", "strong_target_patterns"),
                                                         [_strong_phrase(t) for t in new], key=str)
        hn = (config.get("titles") or {}).get("hn_role_pattern")
        if hn is None or hn == _hn_pattern(old_patterns):
            title_cfg["hn_role_pattern"] = _hn_pattern(title_cfg["target_patterns"])
        elif new:
            notes.append("titles.hn_role_pattern is hand-written, so it was left alone; add the new titles to it "
                         "yourself if you want them found in Hacker News's \"Who is hiring?\" thread.")
        notes.append(f"Added titles: {', '.join(new) or 'none (all already there)'}")
    if skills:
        scoring = config.setdefault("skills_and_scoring", {})
        scoring["core_strengths"], added = _append(_current(config, "skills_and_scoring", "core_strengths"),
                                                   [s.lower() for s in skills])
        scoring["detect_stack_keywords"], _ = _append(
            _current(config, "skills_and_scoring", "detect_stack_keywords"), skills)
        notes.append(f"Added skills: {', '.join(added) or 'none (all already there)'}")
    if nearby:
        location = config.setdefault("location", {})
        if not location.get("local_display_name"):
            raise ValueError("this config has no local city (location.local_display_name), so there is nothing "
                             "to add nearby cities to; set it up with --city first")
        old_patterns = _current(config, "location", "local_metro_patterns")
        display = location["local_display_name"]
        places = local_places(display, nearby)[len(city_names(display)):]
        location["local_metro_patterns"], added = _append(
            old_patterns, _unique(place_pattern(name) for name, _ in places), key=str)
        new_places = [(name, code) for name, code in places if place_pattern(name) in added]
        location["local_metro_exclude_patterns"], _ = _append(
            _current(config, "location", "local_metro_exclude_patterns"), other_state_patterns(new_places), key=str)
        _update_jd_pattern(location, old_patterns, added, notes)
        notes.append(f"Added nearby cities: {', '.join(name for name, _ in new_places) or 'none'}")
    if whole_state:
        location = config.setdefault("location", {})
        state = home_state(location.get("local_display_name") or "")
        if not state:
            raise ValueError("this config's local city (location.local_display_name) names no US state, so there is "
                             'no state to count as local; set it up with --city "City, ST" first')
        old_patterns = _current(config, "location", "local_metro_patterns")
        location["local_metro_patterns"], added = _append(old_patterns, state_patterns(state), key=str)
        _update_jd_pattern(location, old_patterns, added, notes)
        notes.append(f"Jobs anywhere in {_state_title(state)} count as local"
                     + ("" if added else " (already the case)"))
    return config, notes


def _extend(parser, args, path):
    """--add-titles / --add-skills / --add-nearby on the existing config. Returns an exit code."""
    if args.titles is not None or args.skills is not None:
        parser.error("use --add-titles/--add-skills/--add-nearby without --titles/--skills")
    if not os.path.exists(path):
        print(f"No config at {path} yet. Run `uv run job-search setup` first; the --add-* flags extend an "
              "existing one.")
        return 1
    from job_search_pipeline.core.locks import state_lock
    # The sync saves its Callout id to the same file. A dry run writes nothing, not even the lock file
    with contextlib.nullcontext() if args.dry_run else state_lock():
        try:
            with open(path, encoding="utf-8") as f:
                config = json.load(f)
        except (OSError, ValueError) as e:
            print(f"Could not read {path}: {e}", file=sys.stderr)
            return 1
        try:
            updated, notes = extend_config(config, _split(args.add_titles or ""), _split(args.add_skills or ""),
                                           _split(args.add_nearby or ""), args.whole_state)
        except ValueError as e:
            parser.error(str(e))
        for note in notes:
            print(note)
        if args.dry_run:
            print(json.dumps(updated, indent=2, ensure_ascii=False))
            return 0
        if updated == config:
            print("Nothing to change.")
            return 0
        backup = save_config(path, updated)
    print(f"\nSaved {path} (previous version in {os.path.basename(backup)}).")
    print("Title and city changes need a full search to take effect; skill changes can be re-scored in seconds "
          "with `uv run job-search rescore`.")
    return 0


def _next_steps(skills):
    tip = f" You gave {len(skills)} skills; {GOOD_SKILL_COUNT}-10 work best." if len(skills) < GOOD_SKILL_COUNT else ""
    return "\n".join([
        "",
        "Next steps",
        "  1. Check the setup:",
        "       uv run job-search --check",
        "  2. Run your first search (it takes several minutes):",
        f"       {FIRST_SEARCH}",
        "  3. Open data/digest.html in your browser.",
        "",
        f"Few matches? Add more title spellings or skills.{tip}",
        '  uv run job-search setup --add-titles "Title One, Title Two"',
        '  uv run job-search setup --add-skills "Skill One, Skill Two"',
    ])


def main(argv=None):
    parser, args = _parse_args(sys.argv[1:] if argv is None else argv)
    from_flags = args.titles is not None or args.skills is not None
    extending = (any(v is not None for v in (args.add_titles, args.add_skills, args.add_nearby))
                 or (args.whole_state and not from_flags))
    if extending:
        load_env_files()
        return _extend(parser, args, config_path())
    answers = _answers_from_flags(parser, args) if from_flags else None
    if args.dry_run and not from_flags:
        parser.error("--dry-run needs --titles and --skills (or an --add-* flag)")
    if from_flags:
        warning = non_us_warning(answers[2])
        if warning:
            print(f"Note: {warning}", file=sys.stderr)
    if args.dry_run:
        print(json.dumps(make_config(*answers), indent=2, ensure_ascii=False))
        return 0

    load_env_files()
    path = config_path()
    if os.path.exists(path):
        print(f"Setup stopped: {path} already exists. Your settings were not changed.")
        print("To add titles, skills or nearby cities to it, use `uv run job-search setup --add-titles ...` "
              "(or --add-skills / --add-nearby / --whole-state). To start over, move it aside first.")
        return 1

    if answers is None:
        answers = _ask()
        if answers is None:
            print("\nSetup cancelled. No settings were written.")
            return 1

    config = make_config(*answers)
    try:
        with open(path, "x", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except FileExistsError:
        print(f"Setup stopped: {path} already exists. Your settings were not changed.")
        return 1
    except OSError as e:
        print(f"Could not write {path}: {e}", file=sys.stderr)
        return 1
    print(f"\nSaved your search to {path}.")
    print(_next_steps(answers[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
