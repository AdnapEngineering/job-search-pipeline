"""Dependency-free setup for a first US-based search: interactive, or driven by flags (for scripts and agents).

`--add-titles`, `--add-skills` and `--add-nearby` extend an existing config instead, keeping every
derived field (search terms, title patterns, local-metro patterns) in step, so tuning never means editing
escaped regexes by hand.
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import textwrap

from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.env import ROOT_DIR, load_env_files

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia",
    "HI": "hawaii", "ID": "idaho", "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas",
    "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan",
    "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas",
    "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming", "PR": "puerto rico",
}
# Postal codes, so "Round Rock, TX" typed into the comma-separated nearby list does not add "TX" as a local city
US_STATE_CODES = set(US_STATES)
US_STATE_NAMES = {*US_STATES.values(), "usa", "us", "united states"}

# What may sit between a title's words in a posting: "Software Engineer Full Stack" also matches
# "Software Engineer, Full Stack", "Software Engineer - Full Stack" and "Software Engineer (Full Stack)"
_WORD_GAP = r"[\s,:/|()\u2013\u2014-]+"

# Title words postings spell three ways ("Full Stack", "Full-Stack", "Fullstack"): each matches all three
_COMPOUND_RE = re.compile(r"\b(full)[\s-]?(stack)\b|\b(front|back)[\s-]?(end)\b")
_COMPOUND_PATTERNS = {"fullstack": r"full[\s-]?stack", "frontend": r"front[\s-]?end", "backend": r"back[\s-]?end"}
GOOD_SKILL_COUNT = 6
FIRST_SEARCH = "uv run job-search --no-notion --no-llm-review --no-notify"


def _flexible(text):
    """Lower-case regex for `text`: words joined by spaces or punctuation (_WORD_GAP), compound words in any
    common spelling."""
    text = _COMPOUND_RE.sub(lambda m: "".join(g for g in m.groups() if g), text.lower())
    return _WORD_GAP.join(_COMPOUND_PATTERNS.get(word, re.escape(word)) for word in text.split())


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
    return (f"\"{region}\" is not a US state. Setup builds US searches (LinkedIn \"United States\", US remote "
            "rules), so results may be poor; see docs/configuration.md#location-rules to search elsewhere.")


def state_code(region):
    """The postal code for a state written as a code or a name ("OR", "Oregon"), else None."""
    region = (region or "").strip()
    if region.upper() in US_STATES:
        return region.upper()
    return next((code for code, name in US_STATES.items() if name == region.lower()), None)


def local_places(city, nearby):
    """[(name, state code or None)] for the city and each nearby name. A state typed after a nearby name
    ("Vancouver, WA" splits into "Vancouver", "WA") is that name's state; the rest share the city's."""
    home = state_code(city.split(",", 1)[1]) if "," in city else None
    places = [(city.split(",", 1)[0].strip(), home)]
    for name in nearby:
        code = state_code(name)
        if code and code == name.strip().upper():
            if len(places) > 1:
                places[-1] = (places[-1][0], code)
            continue
        places.append((name, home))
    return places


def other_state_patterns(places):
    """local_metro_exclude_patterns entries so a local name doesn't match a namesake in another state
    ("Portland" for Portland, OR must not match "Portland, ME"): one per state, names without one are skipped."""
    by_state = {}
    for name, code in places:
        if code:
            by_state.setdefault(code, []).append(re.escape(name.lower()))
    patterns = []
    for code, names in by_state.items():
        others = [c.lower() for c in US_STATES if c != code]
        others += [n.replace(" ", r"\s+") for c, n in US_STATES.items() if c != code]
        patterns.append(f"(?:{'|'.join(names)}),?\\s*(?:{'|'.join(sorted(others, key=len, reverse=True))})")
    return patterns


PROMPT = "   > "
MAX_WIDTH = 88


def _width():
    return max(40, min(shutil.get_terminal_size((80, 24)).columns, MAX_WIDTH) - 1)


def _say(text="", indent=0):
    """Print `text` wrapped to the terminal (at most MAX_WIDTH), every line indented by `indent` spaces."""
    if not text:
        print()
        return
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


def make_config(titles, skills, city, nearby, salary, years):
    """Translate plain text answers into the existing configuration format."""
    patterns = [_phrase(title) for title in titles]
    searches = [["linkedin", "United States", " remote", 40], ["indeed", "Remote", "", 40]]
    location = {}
    if city:
        places = local_places(city, nearby)
        local_patterns = [re.escape(name.lower()) for name, _ in places]
        location = {
            "local_display_name": city,
            "local_metro_patterns": local_patterns,
            "jd_local_metro_pattern": _metro_pattern(local_patterns),
        }
        excludes = other_state_patterns(places)
        if excludes:
            location["local_metro_exclude_patterns"] = excludes
        searches += [["linkedin", city, "", 20], ["indeed", city, "", 20]]
    return {
        "sources": {"search_terms": titles, "searches": searches},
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
        "experience": {"max_min_yoe": years},
    }


def summary(titles, skills, city, nearby, salary, years):
    """The answers in plain words, for the confirmation before saving."""
    where = f"remote, plus local jobs in {city}" + (f" ({', '.join(nearby)})" if nearby else "") if city \
        else "remote only"
    return "\n".join([
        f"  Titles:    {', '.join(titles)}",
        f"  Skills:    {', '.join(skills)}",
        f"  Where:     {where}",
        f"  Min pay:   {f'${salary:,}' if salary else 'no minimum'}",
        f"  Max years: {years if years != 99 else 'no limit'}",
    ])


def _ask_once():
    _question("Job titles you want, separated by commas",
              "Write them as postings do. A title also finds longer ones (\"Product Manager\" finds \"Senior "
              "Product Manager\"), and \"Full Stack\", \"Front End\" and \"Back End\" match every spelling. "
              "Leave out commas inside a title: \"Software Engineer Full Stack\" also finds \"Software Engineer, "
              "Full Stack\" and \"Software Engineer - Full Stack\".",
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
    _question("Minimum annual salary in USD", "Press Enter for no minimum.", step=4)
    salary = _number(0)
    _question("Most years of experience a job may ask for", "Press Enter for no limit.", step=5)
    years = _number(99)
    return titles, skills, city, nearby, salary, years


def _ask():
    """The six setup answers from interactive prompts, confirmed by the person, or None when cancelled."""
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
                    "--add-titles, --add-skills and --add-nearby extend an existing config instead.",
    )
    parser.add_argument("--titles", help='job titles, comma-separated (e.g. "Product Manager, Project Manager")')
    parser.add_argument("--skills", help="at least 3 skills, comma-separated")
    parser.add_argument("--city", default="", help='US city and state for local jobs (e.g. "Austin, TX"); '
                                                   "omit for remote only")
    parser.add_argument("--nearby", default="", help="nearby city names without the state, comma-separated")
    parser.add_argument("--min-salary", default="", help="minimum annual salary in USD (omit for no minimum)")
    parser.add_argument("--max-years", default="", help="most years of experience a job may require "
                                                        "(omit for no limit)")
    update = parser.add_argument_group("extend an existing config")
    update.add_argument("--add-titles", help="job titles to add to the search, comma-separated")
    update.add_argument("--add-skills", help="skills to add to the score, comma-separated")
    update.add_argument("--add-nearby", help="nearby city names to count as local, comma-separated")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the config that would be written and write nothing")
    return parser, parser.parse_args(argv)


def _answers_from_flags(parser, args):
    """The six setup answers from flags, validated the way the interactive prompts validate them."""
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
    if args.nearby and not city:
        print("Note: --nearby is ignored without --city.", file=sys.stderr)
    return titles, skills, city, _split(args.nearby) if city else [], salary, years


def config_path():
    """The config the pipeline will read, resolved exactly as config.py does (no ~ expansion)."""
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


def extend_config(config, titles=(), skills=(), nearby=()):
    """(updated copy of `config`, notes): `titles`, `skills` and `nearby` added to every field derived from them.
    A hand-written hn_role_pattern or jd_local_metro_pattern is left alone, with a note."""
    config = json.loads(json.dumps(config))
    notes = []
    if titles:
        sources, title_cfg = config.setdefault("sources", {}), config.setdefault("titles", {})
        old_patterns = _current(config, "titles", "target_patterns")
        sources["search_terms"], added = _append(_current(config, "sources", "search_terms"), titles)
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
        notes.append(f"Added titles: {', '.join(added) or 'none (all already there)'}")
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
        places = local_places(location["local_display_name"], nearby)[1:]
        location["local_metro_patterns"], added = _append(
            old_patterns, [re.escape(name.lower()) for name, _ in places], key=str)
        new_places = [(name, code) for name, code in places if re.escape(name.lower()) in added]
        location["local_metro_exclude_patterns"], _ = _append(
            _current(config, "location", "local_metro_exclude_patterns"), other_state_patterns(new_places), key=str)
        jd = location.get("jd_local_metro_pattern")
        if jd is None or jd == _metro_pattern(old_patterns):
            location["jd_local_metro_pattern"] = _metro_pattern(location["local_metro_patterns"])
        elif added:
            notes.append("location.jd_local_metro_pattern is hand-written, so it was left alone; add the new "
                         "cities to it yourself.")
        notes.append(f"Added nearby cities: {', '.join(n for n in nearby if re.escape(n.lower()) in added) or 'none'}")
    return config, notes


def _extend(parser, args, path):
    """--add-titles / --add-skills / --add-nearby on the existing config. Returns an exit code."""
    if args.titles is not None or args.skills is not None:
        parser.error("use --add-titles/--add-skills/--add-nearby without --titles/--skills")
    if not os.path.exists(path):
        print(f"No config at {path} yet. Run `uv run job-search setup` first; the --add-* flags extend an "
              "existing one.")
        return 1
    try:
        with open(path, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError) as e:
        print(f"Could not read {path}: {e}", file=sys.stderr)
        return 1
    try:
        updated, notes = extend_config(config, _split(args.add_titles or ""), _split(args.add_skills or ""),
                                       _split(args.add_nearby or ""))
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
          "with `uv run job-search --skip-fetch --skip-scrape --no-notion --no-llm-review --no-notify`.")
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
    extending = any(v is not None for v in (args.add_titles, args.add_skills, args.add_nearby))
    if extending:
        load_env_files()
        return _extend(parser, args, config_path())
    from_flags = args.titles is not None or args.skills is not None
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
              "(or --add-skills / --add-nearby). To start over, move it aside first.")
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
