"""Dependency-free setup for a first US-based search: interactive, or driven by flags (for scripts and agents)."""
import argparse
import json
import os
import re
import sys

from job_search_pipeline.core.env import load_env_files

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Postal codes, so "Round Rock, TX" typed into the comma-separated nearby list does not add "TX" as a local city
US_STATE_CODES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "PR"}


def _phrase(text):
    """A lower-case regex for `text` as a whole phrase: not inside a longer word, even when it starts or ends
    with punctuation (".NET Developer", "C++ Developer")."""
    return r"(?<!\w)" + re.escape(text.lower()) + r"(?!\w)"


def _strong_phrase(text):
    """The phrase for strong_target_patterns, which the pipeline wraps in \\b...\\b: a \\b cannot sit beside an
    edge character such as the "." in ".NET", so a multi-word title drops its edge punctuation."""
    trimmed = re.sub(r"^\W+|\W+$", "", text)
    return re.escape((trimmed if " " in trimmed else text).lower())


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


def _list(prompt, minimum=1):
    while True:
        values = _split(input(prompt))
        if len(values) >= minimum:
            return values
        print(f"Please enter at least {minimum} item(s), separated by commas.")


def _number(prompt, default):
    while True:
        value = _whole_number(input(prompt), default)
        if value is not None:
            return value
        print("Please enter a whole number of 0 or more, or press Enter to skip.")


def make_config(titles, skills, city, nearby, salary, years):
    """Translate plain text answers into the existing configuration format."""
    patterns = [_phrase(title) for title in titles]
    searches = [["linkedin", "United States", " remote", 40], ["indeed", "Remote", "", 40]]
    location = {}
    if city:
        nearby = [name for name in nearby if name.upper() not in US_STATE_CODES]
        local_names = [city.split(",", 1)[0].strip(), *nearby]
        local_patterns = [re.escape(name.lower()) for name in local_names]
        location = {
            "local_display_name": city,
            "local_metro_patterns": local_patterns,
            "jd_local_metro_pattern": r"\b(?:" + "|".join(local_patterns) + r")\b",
        }
        searches += [["linkedin", city, "", 20], ["indeed", city, "", 20]]
    return {
        "sources": {"search_terms": titles, "searches": searches},
        "location": location,
        "titles": {
            "target_patterns": patterns,
            "strong_target_patterns": [_strong_phrase(title) for title in titles],
            "exclude_seniority_patterns": [],
            "hn_role_pattern": "(" + "|".join(patterns) + ")",
        },
        "skills_and_scoring": {
            "core_strengths": [skill.lower() for skill in skills],
            "detect_stack_keywords": skills,
            "min_sync_score": 55,
        },
        "compensation": {"min_salary": salary},
        "experience": {"max_min_yoe": years},
    }


def _ask():
    """The six setup answers from interactive prompts, or None when cancelled."""
    print("Let's set up your job search. Your answers are saved on this computer.")
    print("When you search, your titles and search location are sent to job sources.")
    print("This starter is for US-based searches. It searches remote jobs, with local jobs optional.")
    print("Use full job titles and skills as they appear in postings; separate each with a comma.")
    try:
        titles = _list("Job titles you want (e.g. Product Manager, Project Manager): ")
        skills = _list("Your skills (at least 3, e.g. planning, communication, budgeting): ", minimum=3)
        while True:
            city = input("US city and state for local jobs (e.g. Austin, TX), or Enter for remote only: ").strip()
            if _valid_city(city):
                break
            print("Please start with a city name, e.g. Austin, TX.")
        nearby = _list("Nearby city names without the state, separated by commas (e.g. Round Rock, Cedar Park), "
                       "or Enter for none: ", minimum=0) if city else []
        salary = _number("Minimum annual salary in USD (Enter for no minimum): ", 0)
        years = _number("Maximum years of experience a job may require (Enter for no limit): ", 99)
    except (EOFError, KeyboardInterrupt):
        return None
    return titles, skills, city, nearby, salary, years


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="python -m job_search_pipeline.commands.setup",
        description="Create a starter config.json. With no flags it asks questions; with --titles and --skills it "
                    "runs without prompts (for scripts and AI agents). It never replaces an existing config.",
    )
    parser.add_argument("--titles", help='job titles, comma-separated (e.g. "Product Manager, Project Manager")')
    parser.add_argument("--skills", help="at least 3 skills, comma-separated")
    parser.add_argument("--city", default="", help='US city and state for local jobs (e.g. "Austin, TX"); '
                                                   "omit for remote only")
    parser.add_argument("--nearby", default="", help="nearby city names without the state, comma-separated")
    parser.add_argument("--min-salary", default="", help="minimum annual salary in USD (omit for no minimum)")
    parser.add_argument("--max-years", default="", help="most years of experience a job may require "
                                                        "(omit for no limit)")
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
    return titles, skills, city, _split(args.nearby) if city else [], salary, years


def main(argv=None):
    parser, args = _parse_args(sys.argv[1:] if argv is None else argv)
    from_flags = args.titles is not None or args.skills is not None
    answers = _answers_from_flags(parser, args) if from_flags else None
    if args.dry_run and not from_flags:
        parser.error("--dry-run needs --titles and --skills")
    if args.dry_run:
        print(json.dumps(make_config(*answers), indent=2, ensure_ascii=False))
        return 0

    load_env_files()
    # Resolved exactly as config.py does (no ~ expansion), so setup writes the file the pipeline will read
    path = os.path.abspath(os.environ.get("JOB_PIPELINE_CONFIG") or os.path.join(ROOT_DIR, "config.json"))
    if os.path.exists(path):
        print(f"Setup stopped: {path} already exists. Your settings were not changed.")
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
    print("Next: install dependencies, then run the first search shown in the README.")
    print("The starter uses exact title phrases and keyword scores; results may need tuning.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
