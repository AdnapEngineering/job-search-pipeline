"""`job-search watch URL ...`: check a company's own job board on every run (see sources/watchlist.py)."""
import argparse
import sys
from datetime import UTC, datetime

from job_search_pipeline.core.blocklist import display_company
from job_search_pipeline.core.http import get_text
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.sources.filter import filter_reason
from job_search_pipeline.sources.watchlist import (
    ATS_NAMES,
    board_jobs,
    board_name,
    entry_key,
    find_boards,
    load_watchlist,
    save_watchlist,
    to_job,
)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="job-search watch",
        description="Check companies' own job boards (Ashby, Greenhouse, Lever, Workday) on every run. With no URL, "
                    "list them.")
    parser.add_argument("urls", nargs="*", metavar="URL",
                        help="A job board or posting link, or a careers page that links to or embeds one")
    parser.add_argument("--name", help="The company's name, when the board doesn't give a good one (one URL only)")
    parser.add_argument("--remove", metavar="COMPANY", nargs="+", help="Stop watching these companies (name or board)")
    args = parser.parse_args(argv)
    if args.name and len(args.urls) != 1:
        parser.error("--name needs exactly one URL")
    if args.remove and args.urls:
        parser.error("--remove can't be combined with URLs")
    return args


def resolve_board(url):
    """(ats, slug) for a board link, or for the one board a careers page uses; raises ValueError with the reason."""
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("not a web address (it should start with https://)")
    boards = find_boards(url)
    if not boards:
        try:
            boards = find_boards(get_text(url))
        except (OSError, ValueError) as e:
            raise ValueError(f"could not open the page ({e})") from e
    if not boards:
        raise ValueError("no Ashby, Greenhouse, Lever or Workday board found there. Open one of the company's postings "
                         "and use its link; other job boards aren't supported")
    if len(boards) > 1:
        raise ValueError("more than one board found there; use one posting's link instead. Found: "
                         + ", ".join(f"{ATS_NAMES[a]} {s}" for a, s in boards[:5]))
    return boards[0]


def add(url, name=None):
    ats, slug = resolve_board(url)
    try:
        roles = board_jobs(ats, slug)
    except Exception as e:
        raise ValueError(f"could not read the {ATS_NAMES[ats]} board \"{slug}\" ({e})") from e
    # Greenhouse gives the company's name; the others only have the board's
    given = next((r["company"] for r in roles if r.get("company")), "")
    entry = {"ats": ats, "slug": slug,
             "name": name or given.strip() or display_company(board_name(ats, slug).replace("-", " "))}
    with state_lock():
        entries = load_watchlist()
        old = next((e for e in entries if entry_key(e) == entry_key(entry)), None)
        if old:
            old["name"] = name or old["name"]
        else:
            entries.append(entry)
        save_watchlist(entries)
    now = datetime.now(UTC).isoformat()
    passing = [r for r in roles if not filter_reason(to_job(r, entry, now))]
    print(f"{'Already watching' if old else 'Watching'} {(old or entry)['name']} ({ATS_NAMES[ats]}): "
          f"{len(roles)} open role(s), {len(passing)} pass your title, location and company filters.")
    for r in passing[:10]:
        print(f"  {r['title']} | {r['location']} | {r['url']}")


def remove(names):
    wanted = {n.lower() for n in names}
    with state_lock():
        entries = load_watchlist()
        gone = [e for e in entries if wanted & {e["name"].lower(), e["slug"].lower()}]
        if gone:
            save_watchlist([e for e in entries if e not in gone])
    for e in gone:
        print(f"Stopped watching {e['name']}.")
    missing = wanted - {v.lower() for e in gone for v in (e["name"], e["slug"])}
    for n in sorted(missing):
        print(f"Not on the watchlist: {n}", file=sys.stderr)
    return 1 if missing else 0


def main(argv):
    try:
        args = parse_args(argv)
    except SystemExit as e:  # argparse already printed the usage
        return 2 if e.code else 0
    if args.remove:
        return remove(args.remove)
    if not args.urls:
        entries = load_watchlist()
        print(f"Watching {len(entries)} compan{'y' if len(entries) == 1 else 'ies'}."
              + ("" if entries else " Add one with: job-search watch 'https://jobs.ashbyhq.com/company'"))
        for e in sorted(entries, key=lambda e: e["name"].lower()):
            print(f"  {e['name']} ({ATS_NAMES[e['ats']]}: {e['slug']})")
        return 0
    code = 0
    for url in args.urls:
        try:
            add(url, args.name)
        except ValueError as e:
            print(f"Not added: {url}: {e}", file=sys.stderr)
            code = 1
    return code
