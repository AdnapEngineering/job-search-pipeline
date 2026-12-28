"""Stage 1: fetch postings from every source, apply cheap pre-filters, and merge them into filtered_jobs.json.

The GitHub ATS feed (~1.3M rows) is streamed chunk by chunk, and its result is cached until the
feed publishes a new daily snapshot or the config changes; LinkedIn/Indeed and the
public job boards are fetched by linkedin_indeed.py and job_boards.py. Aggregator
reposts are re-pointed at the company's own ATS posting when the feed has it.
"""
import asyncio
import gzip
import hashlib
import json
import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import aiohttp

from job_search_pipeline.core.blocklist import load_blocklist, role_key
from job_search_pipeline.core.config import (
    CFG,
    WINDOW_KEY,
    atomic_write_json,
    compile_alternation,
    compile_regex_list,
    display_path,
    get_path,
    load_json,
)
from job_search_pipeline.core.http import log_failure
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.core.places import (
    UNSPECIFIED_LOCATIONS,
    US_CITIES,
    US_STATES,
    is_location_count,
)
from job_search_pipeline.core.urls import (
    is_aggregator_url,
    is_web_url,
    normalize_url,
    parse_url,
)

log = logging.getLogger("job_search_pipeline.sources.filter")

_SOURCES_CFG = CFG["sources"]
_LOC_CFG = CFG["location"]
_TITLES_CFG = CFG["titles"]
_COMP_CFG = CFG["compensation"]
_COMPANIES_CFG = CFG["companies"]

MANIFEST_URL = _SOURCES_CFG["github_feed_manifest_url"]
BASE_CHUNK_URL = _SOURCES_CFG["github_feed_base_chunk_url"]
CHUNK_CONCURRENCY = int(_SOURCES_CFG["chunk_concurrency"])
LOOKBACK_DAYS = int(_SOURCES_CFG["lookback_days"])
MIN_SALARY = float(_COMP_CFG["min_salary"])
PAY_FLOOR_TAPER_FROM = float(_COMP_CFG["pay_floor_taper_from"])

def _unique(items):
    return list(dict.fromkeys(i for i in items if i))


# Places outside the home country: see location.foreign_places / foreign_cities in core/defaults.py
FOREIGN_PLACES = _unique(_LOC_CFG["foreign_places"])
FOREIGN_CITIES = _unique(_LOC_CFG["foreign_cities"])
FOREIGN_RE = compile_alternation(FOREIGN_PLACES) or re.compile(r'(?!x)x')
FOREIGN_CITY_RE = compile_alternation(FOREIGN_CITIES) or re.compile(r'(?!x)x')
US_PATTERN = re.compile(_LOC_CFG["allowed_country_pattern"])


# Regions that take in the home country. "anywhere" and "global" are in the setting too but left out here: "anywhere in
# Latin America" and "Global Services - Bengaluru" are not at home.
_HOME_REGION_RE = re.compile(_LOC_CFG["global_eligible_pattern"])
_NOT_A_REGION = {'anywhere', 'global'}


def names_home_country(text):
    """True when lower-case `text` names the home country or a region that includes it ("North America & Europe")."""
    return bool(US_PATTERN.search(text)) or any(
        m.group(0) not in _NOT_A_REGION for m in _HOME_REGION_RE.finditer(text))


def names_foreign_place(text):
    """True when lower-case `text` names a foreign place and not the home country."""
    return bool(FOREIGN_RE.search(text)) and not names_home_country(text)


# A state's or large city's name, or a state's code after a comma. "IN" and "DE" are left out: "Bengaluru, IN" and "Berlin, DE" are countries.
_US_STATE_RE = re.compile(
    r'\b(?:' + '|'.join((*US_STATES.values(), *map(re.escape, US_CITIES))) + r')\b|,\s*(?:' + '|'.join(s for s in US_STATES if s not in ('in', 'de')) + r')\b')


def is_abroad(loc):
    """True when a posting's location is in another country, including one given only as a foreign city. A home-country
    namesake ("Dublin, OH") or a list that also names the home country, a state or the local metro is not abroad."""
    loc = (loc or '').lower()
    if names_foreign_place(loc):
        return True
    return bool(FOREIGN_CITY_RE.search(loc)) and not (
        names_home_country(loc) or _US_STATE_RE.search(loc) or is_local_metro(loc))


_URL_STATE_CODE = r'(?:' + '|'.join(s for s in US_STATES if s not in ('in', 'de')) + r')'


def url_path_abroad(path):
    """True when a posting URL's path names a foreign place, or a foreign city with no US state or city beside it: slugs
    lose the comma of "Dublin, OH", so a state code right before or after the city counts too."""
    words = re.sub(r'[\W_]+', ' ', (path or '').lower())
    if names_foreign_place(words):
        return True
    city = FOREIGN_CITY_RE.search(words)
    return bool(city) and not (
        names_home_country(words) or _US_STATE_RE.search(words)
        or re.search(rf'\b{_URL_STATE_CODE} $', words[:city.start()]) or re.match(rf' {_URL_STATE_CODE}\b', words[city.end():]))


def is_only_abroad(loc):
    """is_abroad for an employer's own list of locations, which can mix countries: one US place in the list ("London;
    New York, NY") keeps the role."""
    loc = (loc or '').lower()
    return is_abroad(loc) and not any(
        (_US_STATE_RE.search(part) or is_local_metro(part)) and not is_abroad(part)
        for part in re.split(r'[;/|]', loc))

_EXCLUDE_TECH_PATTERNS = compile_regex_list(_TITLES_CFG["exclude_tech_patterns"])

_STRONG_TARGET_LIST = _TITLES_CFG["strong_target_patterns"]
STRONG_TARGET_RE = (
    compile_alternation(_STRONG_TARGET_LIST)
    if _STRONG_TARGET_LIST
    else re.compile(r"(?!x)x")
)
# Title words that reject a role. soft_exclude_role_patterns reject it too, unless the title is a strong target;
# they need not also be listed in exclude_role_patterns.
_SOFT_ROLE_EXCLUDES = set(_unique(_TITLES_CFG["soft_exclude_role_patterns"] or []))
_EXCLUDE_ROLE_PATTERNS = compile_regex_list(_unique(
    (_TITLES_CFG["exclude_role_patterns"] or []) + sorted(_SOFT_ROLE_EXCLUDES)))

_TARGET_PATTERNS = compile_regex_list(_TITLES_CFG["target_patterns"])
# One combined pass to cheaply skip non-target titles before the full title rules run
_TARGET_PREFILTER_RE = (
    re.compile('|'.join(p.pattern for p in _TARGET_PATTERNS))
    if _TARGET_PATTERNS
    else re.compile(r'.')
)

_COMPANY_EXCLUDE = compile_alternation(_COMPANIES_CFG["exclude_companies"])
_RECRUITER_EXCLUDE = compile_alternation(_COMPANIES_CFG["exclude_recruiters"])
_RECRUITER_ALLOW = compile_alternation(_COMPANIES_CFG["allow_recruiters"])

_LOCAL_METRO_RE = compile_alternation(_LOC_CFG["local_metro_patterns"])
_LOCAL_METRO_EXCLUDE_RE = compile_alternation(_LOC_CFG["local_metro_exclude_patterns"])
_LOCAL_STATE_ONLY_PATTERN = _LOC_CFG["local_state_only_pattern"]
_LOCAL_STATE_ONLY_RE = re.compile(_LOCAL_STATE_ONLY_PATTERN) if _LOCAL_STATE_ONLY_PATTERN else None
ALLOW_REMOTE = bool(_LOC_CFG["allow_remote"])

SOURCE_STATS_PATH = get_path("source_stats")
FILTERED_JOBS_PATH = get_path("filtered_jobs")
FEED_CACHE_PATH = get_path("github_feed_cache")
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30)
CHUNK_ATTEMPTS = 2  # a chunk holds ~20k rows, and a slow connection times a few of them out

_TITLE_ONSITE_RE = re.compile(r'\b(hybrid|on-?site|in[- ]office)\b')


def is_recent(first_seen_str, days=None):
    """True when `first_seen_str` is within `days` (default sources.lookback_days) of now."""
    if not first_seen_str:
        return False
    try:
        fs_date = datetime.fromisoformat(first_seen_str)
        if fs_date.tzinfo is None:
            fs_date = fs_date.replace(tzinfo=UTC)
    except (AttributeError, TypeError, ValueError):
        return False
    return datetime.now(UTC) - fs_date <= timedelta(days=days or LOOKBACK_DAYS)


def _window(job):
    """The window (days) a saved row was fetched with, or 0 when it records none."""
    value = job.get(WINDOW_KEY)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def is_current(job):
    """is_recent for a saved row, within the wider of sources.lookback_days and the window it was fetched with. A first
    search looks back further than a scheduled run, and its rows must outlast the narrower window of the runs after it:
    a re-score, or the first run with the AI review, still needs them."""
    return is_recent(job.get("first_seen"), max(LOOKBACK_DAYS, _window(job)))


_REMOTE_LOCATION_RE = re.compile(
    r'remote|anywhere|\b(?:home[- ]based|work(?:ing)?[- ]from[- ]home|home teleworkers?|teleworkers?|any location)\b')


def is_remote(loc):
    return bool(_REMOTE_LOCATION_RE.search((loc or "").lower()))


_LOCATION_LIST_RE = re.compile(r'[;|]')


def is_local_metro(loc):
    """True when `loc`, or one place in a list of them ("Rochester, NY; Minneapolis, MN"), is in the local metro."""
    if not _LOCAL_METRO_RE and not _LOCAL_STATE_ONLY_RE:
        return False
    return any(_is_local_place(part.strip()) for part in _LOCATION_LIST_RE.split((loc or '').lower()))


def _is_local_place(loc):
    if _LOCAL_METRO_EXCLUDE_RE and _LOCAL_METRO_EXCLUDE_RE.search(loc):
        return False
    return bool(
        (_LOCAL_METRO_RE and _LOCAL_METRO_RE.search(loc))
        or (_LOCAL_STATE_ONLY_RE and _LOCAL_STATE_ONLY_RE.match(loc))
    )


_OF_AMERICA_RE = re.compile(r'\bof america\b')


def names_only_home_country(loc):
    """True for a location that is just the home country ("United States", "US; USA"). Employers use it for remote
    and onsite roles alike, so like a missing location it is settled by the posting itself (evaluate.jd_location_ok)."""
    rest, found = US_PATTERN.subn(' ', (loc or '').lower().replace('.', ''))
    return bool(found) and not re.search(r'\w', _OF_AMERICA_RE.sub(' ', rest))


def is_valid_location(loc, remote_flag=False):
    loc_lower = (loc or '').strip().lower()

    # Some ATS feeds omit location entirely, or give only a count ("2 Locations"). Trust the feed's remote flag when
    # set; otherwise let the scraper (which reads a Workday posting's own places) and the evaluator decide.
    if loc_lower in UNSPECIFIED_LOCATIONS or is_location_count(loc_lower):
        return True

    if is_abroad(loc_lower):
        return False

    if ALLOW_REMOTE and (remote_flag or is_remote(loc_lower) or names_only_home_country(loc_lower)):
        return True

    return is_local_metro(loc_lower)


def title_reject_reason(title):
    """Why the title rules drop a title (naming the config key), or '' when it passes."""
    t = (title or "").lower()

    tech = next((p for p in _EXCLUDE_TECH_PATTERNS if p.search(t)), None)
    if tech:
        return f'matches titles.exclude_tech_patterns "{tech.pattern}"'

    if _TITLE_ONSITE_RE.search(t) and 'remote' not in t and not is_local_metro(t):
        return 'title says hybrid/onsite/in-office and names neither remote nor the local metro'

    strong = STRONG_TARGET_RE.search(t)
    role = next((p for p in _EXCLUDE_ROLE_PATTERNS
                 if p.search(t) and not (strong and p.pattern in _SOFT_ROLE_EXCLUDES)), None)
    if role:
        key = 'soft_exclude_role_patterns' if role.pattern in _SOFT_ROLE_EXCLUDES else 'exclude_role_patterns'
        return f'matches titles.{key} "{role.pattern}"'

    if strong or any(p.search(t) for p in _TARGET_PATTERNS):
        return ''
    return 'matches none of titles.target_patterns / strong_target_patterns'


def is_valid_title(title):
    return not title_reject_reason(title)


def _lowest_top_band():
    """The lowest top of a pay band Stage 1 keeps: min_salary, or pay_floor_taper_from when that softens it. A band
    between the two goes on, with its Match % capped on the taper (review.pay_floor_cap)."""
    return PAY_FLOOR_TAPER_FROM if 0 < PAY_FLOOR_TAPER_FROM < MIN_SALARY else MIN_SALARY


def is_valid_salary(job):
    if MIN_SALARY <= 0:
        return True
    # Only a posting's own band counts. The feed's p25/median/p75/n figures are market estimates for the job title
    # (unrelated companies share the same numbers), so they say nothing about what this posting pays.
    salary = job.get('salary')
    top_band = salary.get('max') if isinstance(salary, dict) else None
    if top_band is None:
        return True  # unverified is okay at this stage

    try:
        top_band = float(top_band)
    except (TypeError, ValueError):
        return True

    return top_band >= _lowest_top_band()


def is_valid_company(company):
    if not company:
        return False
    company = company.lower()
    if _COMPANY_EXCLUDE and _COMPANY_EXCLUDE.search(company):
        return False
    if _RECRUITER_EXCLUDE and _RECRUITER_EXCLUDE.search(company):
        return bool(_RECRUITER_ALLOW and _RECRUITER_ALLOW.search(company))
    return True


# Stage 1 drop reasons, in the order filter_reason checks them, with the config they come from
PREFILTER_RULES = {
    "no_url": "No posting URL",
    "not_recent": "Older than sources.lookback_days",
    "company": "Company excluded (companies.exclude_companies / exclude_recruiters)",
    "location": "Location not remote or local metro (location.*)",
    "title": "Title rules (titles.*)",
    "salary": "Top of pay band under compensation.min_salary (or pay_floor_taper_from, when set below it)",
    "keyword_score": "No target-title or skill signal (LinkedIn/Indeed keyword gate)",
    "closed": "LinkedIn job page says it is no longer accepting applications",
    "malformed": "Row the filters could not read",
}


def filter_reason(job):
    """The PREFILTER_RULES key of the first Stage 1 filter that drops `job`, or None when it passes."""
    # Cheapest checks first: the recency window alone drops most of the ~1.3M feed rows
    if not job.get('url'):
        return "no_url"
    if not is_recent(job.get('first_seen')):
        return "not_recent"
    if not is_valid_company(job.get('company')):
        return "company"
    if not is_valid_location(job.get('location', ''), job.get('remote') is True):
        return "location"
    if not is_valid_title(job.get('title', '')):
        return "title"
    if not is_valid_salary(job):
        return "salary"
    return None


def _index_rank(job):
    """How well an ATS posting's location suits a job-board row that passed the location rules: 2 when it passes them
    too, 1 when it doesn't (the feed often gives only an office), 0 when it is abroad."""
    loc = job.get('location') or ''
    if is_abroad(loc):
        return 0
    return 2 if is_valid_location(loc, job.get('remote') is True) else 1


def _ats_index_row(job):
    """(role key, URL, first_seen, location rank) for an ATS posting with a target title, at any age, else None. One
    abroad is left out: a US role re-pointed at its Bangalore twin would be applied to, and blocklisted, under the
    wrong link. Promoted aggregator reposts look new while the feed first saw the posting weeks ago,
    so the recency filter would otherwise drop the original ATS posting they should link to."""
    url = job.get('url')
    title = job.get('title') or ''
    if (url and job.get('first_seen') and _TARGET_PREFILTER_RE.search(title.lower())
            and not is_aggregator_url(url) and is_valid_title(title) and is_valid_company(job.get('company'))):
        key = role_key(job.get('company'), title)
        if key and (rank := _index_rank(job)):
            return key, url, job['first_seen'], rank
    return None


def build_ats_index(rows):
    """Role key -> {'url': newest posting's URL, 'posted': earliest first_seen date}, from the postings whose location
    ranks best (see _index_rank)."""
    index = {}
    for key, url, first_seen, rank in rows:
        entry = index.get(key)
        if entry is None or rank > entry['rank']:
            index[key] = {'url': url, 'latest': first_seen, 'posted': first_seen[:10], 'rank': rank}
            continue
        if rank < entry['rank']:
            continue
        if first_seen > entry['latest']:
            entry['url'], entry['latest'] = url, first_seen
        entry['posted'] = min(entry['posted'], first_seen[:10])
    return index


def link_ats_postings(jobs, ats_index):
    """Point LinkedIn/Indeed/job-board rows at the company's own ATS posting when the feed has it,
    and keep the earlier of the two posted dates. Returns how many rows were re-pointed."""
    linked = 0
    for j in jobs:
        if not is_aggregator_url(j.get('url')):
            continue
        entry = ats_index.get(role_key(j.get('company'), j.get('title')))
        if not entry:
            continue
        j['url'] = entry['url']
        j['posted'] = min(filter(None, (j.get('posted'), entry['posted'])))
        linked += 1
    return linked


def _may_list_more_places(job):
    """True for a row dropped on its location that passes every other filter, when its own board can list more places.
    The feed gives only the first: "San Francisco" for an Ashby role open in "San Francisco; Remote (US)"."""
    return ('ashbyhq.com' in parse_url(job['url']).netloc.lower() and is_valid_title(job.get('title', ''))
            and is_valid_salary(job))


def _ats_freshness(rows):
    """{ATS: {"rows": how many, "newest": latest first_seen}} from (ATS, row count, first_seen) triples. The feed keeps
    an ATS's old rows when it stops reading it, so only the newest row shows that nothing new is coming."""
    found = {}
    for ats, count, first_seen in rows:
        entry = found.setdefault(ats, {"rows": 0, "newest": ""})
        entry["rows"] += count
        entry["newest"] = max(entry["newest"], first_seen)
    return found


def _filter_chunk(data):
    jobs = json.loads(gzip.decompress(data))
    kept, index_rows, dropped, unplaced = [], [], Counter(), []
    freshness = _ats_freshness((j["ats"], 1, j["first_seen"]) for j in jobs if isinstance(j, dict)
                               and isinstance(j.get("ats"), str) and isinstance(j.get("first_seen"), str))
    for j in jobs:
        try:
            reason, index_row = filter_reason(j), _ats_index_row(j)
            if reason == "location" and _may_list_more_places(j):
                unplaced.append(j)
        except (AttributeError, TypeError, ValueError):  # one odd row must not cost the chunk's other ~20k
            dropped["malformed"] += 1
            continue
        if index_row:
            index_rows.append(index_row)
        if reason is None:
            kept.append(j)
        else:
            dropped[reason] += 1
    if dropped["malformed"] * 2 > len(jobs):  # not an odd row: the feed's format has changed
        raise ValueError(f"{dropped['malformed']} of {len(jobs)} rows could not be read")
    return len(jobs), kept, index_rows, dropped, freshness, unplaced


async def _download(session, url):
    """The body at `url`, asking again (CHUNK_ATTEMPTS in all) after a timeout or network error."""
    for attempt in range(1, CHUNK_ATTEMPTS + 1):
        try:
            async with session.get(url, timeout=HTTP_TIMEOUT) as response:
                response.raise_for_status()
                return await response.read()
        except (TimeoutError, aiohttp.ClientError):
            if attempt == CHUNK_ATTEMPTS:
                raise


async def fetch_chunk(session, semaphore, url):
    """Download one gzipped chunk and return (rows fetched, rows that pass filters, ATS index rows,
    Counter of drop reasons, _ats_freshness, rows to judge again on every place they list), or None when the download
    fails, so the full feed is never held in memory at once."""
    async with semaphore:
        try:
            return await asyncio.to_thread(_filter_chunk, await _download(session, url))
        except Exception as e:
            log_failure(log, f"Failed to fetch {url}", e)
            return None


def _places_fit(job):
    """True when a board row's places say it is open to someone at home. The board's remote flag alone doesn't: with
    "Santiago" beside it, the role is remote within Chile, and no list of foreign cities is complete."""
    loc = (job['location'] or '').lower()
    in_the_us = names_home_country('united states') and _US_STATE_RE.search(loc)  # home only when searching from there
    return is_valid_location(loc) or bool(names_home_country(loc) or in_the_us)


BOARD_FAILURES_IN_A_ROW = 5  # then the boards' API is taken to be down


def recover_by_location(rows):
    """The `rows` (see _may_list_more_places) that pass the filters once their location is every place the company's own
    board lists for them. Each board is read once; one that can't be read leaves its rows dropped, and after
    BOARD_FAILURES_IN_A_ROW the rest are not tried, since a wide search can ask over a thousand."""
    # Imported lazily: the watchlist imports this module
    from job_search_pipeline.sources.watchlist import (
        CONCURRENCY,
        board_jobs,
        find_boards,
    )

    by_board = {}
    for job in rows:
        for board in find_boards(job['url'])[:1]:
            by_board.setdefault(board, []).append(job)

    failed_in_a_row = 0

    def recover(board):
        nonlocal failed_in_a_row
        if failed_in_a_row >= BOARD_FAILURES_IN_A_ROW:
            return []
        try:
            roles = {str(r['id']).lower(): r for r in board_jobs(*board)}
            failed_in_a_row = 0
            placed = [{**job, 'location': role['location'], 'remote': role['remote']} for job in by_board[board]
                      for part in parse_url(job['url']).path.lower().split('/') if (role := roles.get(part))]
            return [job for job in placed if _places_fit(job) and filter_reason(job) is None]
        except Exception as e:  # one unreadable board must not cost the run the others, or the feed
            log_failure(log, f"Could not read every location on {board[1]}'s board", e)
            failed_in_a_row += 1
            return []

    with ThreadPoolExecutor(CONCURRENCY) as pool:
        recovered = [job for found in pool.map(recover, by_board) for job in found]
    if failed_in_a_row >= BOARD_FAILURES_IN_A_ROW:
        log.warning(f"Reading every location: {failed_in_a_row} company boards failed in a row, giving up until the next snapshot")
    return recovered


def prefer_ats_postings(jobs):
    """Drop aggregator copies of a role whose direct ATS posting is also in the list."""
    ats_roles = {role_key(j.get('company'), j.get('title')) for j in jobs
                 if not is_aggregator_url(j.get('url'))}
    ats_roles.discard('')
    return [j for j in jobs
            if not (is_aggregator_url(j.get('url')) and role_key(j.get('company'), j.get('title')) in ats_roles)]


def feed_cache_key(manifest):
    """What a cached feed result depends on: the feed snapshot it came from and the config that filtered it.
    None when the manifest has no timestamp, so an unversioned feed is never cached."""
    if not manifest.get("last_updated"):
        return None
    config_hash = hashlib.sha256(json.dumps(CFG, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return {"last_updated": manifest["last_updated"], "config": config_hash}


def load_feed_cache(key):
    """(rows passing filters, ATS role index, stats) saved for `key`, or None when there is no match.
    The recency window only ever shrinks between runs, and merge_with_existing re-applies it,
    so reusing a snapshot's filtered rows later the same day gives the same result as a fresh pull."""
    cached = load_json(FEED_CACHE_PATH)
    if key is None or not isinstance(cached, dict) or cached.get("key") != key:
        return None
    try:
        return cached["filtered"], cached["ats_index"], cached["stats"]
    except KeyError:
        return None


def save_feed_cache(key, filtered, ats_index, feed_stats):
    if key is None:
        return
    try:
        atomic_write_json(FEED_CACHE_PATH, {"key": key, "filtered": filtered, "ats_index": ats_index,
                                            "stats": feed_stats}, indent=None)
    except OSError as e:
        log.warning(f"Could not save the GitHub feed cache: {e}")


async def fetch_github_feed(stats):
    """Stream every feed chunk; returns (rows passing filters, ATS role index) and records feed stats."""
    print("Fetching GitHub job-board manifest...")
    connector = aiohttp.TCPConnector(limit=50, limit_per_host=20)
    semaphore = asyncio.Semaphore(CHUNK_CONCURRENCY)

    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get(MANIFEST_URL, timeout=HTTP_TIMEOUT) as response:
            response.raise_for_status()
            manifest = await response.json(content_type=None)

        key = feed_cache_key(manifest)
        cached = load_feed_cache(key)
        if cached is not None:
            filtered, ats_index, feed_stats = cached
            print(f"GitHub feed unchanged since the last run (snapshot {key['last_updated']}): "
                  f"reusing its {len(filtered)} filtered rows instead of downloading the chunks again.")
            stats["github_feed"] = {**feed_stats, "cached": True}
            return filtered, ats_index

        chunks = manifest.get('chunks', [])
        print(f"  Downloading {len(chunks)} chunks (concurrency: {CHUNK_CONCURRENCY})...")
        results = await asyncio.gather(*(fetch_chunk(session, semaphore, BASE_CHUNK_URL + c) for c in chunks))

    failed_chunks = sum(1 for r in results if r is None)
    results = [r for r in results if r is not None]
    fetched = sum(r[0] for r in results)
    print(f"  Feed rows: {fetched:,}" + (f" ({failed_chunks} chunks failed)" if failed_chunks else ""))

    filtered = [job for _, kept, *_ in results for job in kept]
    dropped = sum((d for _, _, _, d, *_ in results), Counter())
    print(f"  Passed feed filters: {len(filtered):,}")
    recovered = await asyncio.to_thread(recover_by_location, [job for *_, unplaced in results for job in unplaced])
    if recovered:
        print(f"  Recovered {len(recovered)} role(s) from their full location list")
        filtered += recovered
        dropped["location"] -= len(recovered)
    # The recovered rows as well: on its first place alone, a role may have looked abroad and been left out
    ats_index = build_ats_index([row for _, _, rows, *_ in results for row in rows]
                                + [row for job in recovered if (row := _ats_index_row(job))])
    stats["github_feed"] = {
        "fetched": fetched,
        "kept": len(filtered),
        "chunks": len(chunks),
        "failed_chunks": failed_chunks,
        "dropped": dict(dropped.most_common()),
        "last_updated": manifest.get("last_updated"),
        "ats": _ats_freshness((ats, seen["rows"], seen["newest"])
                              for *_, freshness, _ in results for ats, seen in freshness.items()),
    }
    # A partial pull is not cached, so the next run retries the failed chunks
    if not failed_chunks:
        save_feed_cache(key, filtered, ats_index, stats["github_feed"])
    return filtered, ats_index


# Other spellings jobspy accepts for a site_name
_SITE_ALIASES = {"ziprecruiter": "zip_recruiter", "zip recruiter": "zip_recruiter", "google_jobs": "google"}


def jobspy_site(name):
    """A site named in sources.searches, as jobspy and source_stats.json spell it."""
    name = str(name).lower()
    return _SITE_ALIASES.get(name, name)


def fetch_jobspy(stats):
    """LinkedIn/Indeed rows; a failure is recorded in stats instead of aborting the other sources."""
    try:
        # Imported lazily: linkedin_indeed imports this module, and jobspy is slow to import
        from job_search_pipeline.sources.linkedin_indeed import fetch_indeed_jobs
        print("Fetching JobSpy postings (the boards in sources.searches)...")
        return fetch_indeed_jobs(stats=stats)
    except Exception as e:
        log_failure(log, "JobSpy fetch failed", e)
        for site in sorted({jobspy_site(s[0]) for s in _SOURCES_CFG["searches"]}):
            stats[site] = {"raw": 0, "kept": 0, "error": str(e)[:120]}
        return []


def fetch_boards(stats):
    """Remote OK / Jobicy / Himalayas / WWR / HN rows; fetch_board_jobs records per-board errors in stats itself."""
    try:
        from job_search_pipeline.sources.job_boards import (
            enabled_boards,
            fetch_board_jobs,
        )
        names = [name for _, name, _ in enabled_boards()]
        if not names:
            return []
        print(f"Fetching public job boards ({', '.join(names)})...")
        return fetch_board_jobs(stats=stats)
    except Exception as e:
        log_failure(log, "Job board fetch failed", e)
        return []


def fetch_watched(stats):
    """Roles on the watched companies' own boards (none unless `job-search watch` added some)."""
    try:
        from job_search_pipeline.sources.watchlist import fetch_watchlist
        return fetch_watchlist(stats=stats)
    except Exception as e:
        log_failure(log, "Watchlist fetch failed", e)
        stats["watchlist"] = {"raw": 0, "kept": 0, "error": str(e)[:120]}
        return []


def merge_with_existing(fresh_jobs, ats_index, blocked_urls):
    """Previously saved jobs plus unseen fresh ones, minus blocked, stale, excluded and duplicate-aggregator rows
    and any whose URL is malformed."""
    existing_jobs = load_json(FILTERED_JOBS_PATH, default=[])
    link_ats_postings(existing_jobs, ats_index)
    existing_by_url = {normalize_url(j.get("url", "")): j for j in existing_jobs}
    seen_urls = set(existing_by_url) - {""}

    new_jobs = []
    for j in fresh_jobs:
        j[WINDOW_KEY] = LOOKBACK_DAYS
        u = normalize_url(j.get("url", ""))
        if u and u in existing_by_url:  # seen again by a wider search: keep it as long as that one would
            existing_by_url[u][WINDOW_KEY] = max(LOOKBACK_DAYS, _window(existing_by_url[u]))
        if u and u not in seen_urls and u not in blocked_urls:
            new_jobs.append(j)
            seen_urls.add(u)
    print(f"New jobs after deduplication: {len(new_jobs)}")

    by_url = {}  # the first of each URL: re-pointing can give a saved row the URL of another one
    for j in existing_jobs + new_jobs:
        by_url.setdefault(normalize_url(j.get("url", "")), j)
    merged = [j for url, j in by_url.items()
              if is_web_url(j.get("url"))
              and url not in blocked_urls
              and is_current(j)
              and is_valid_company(j.get("company"))
              and is_valid_salary(j)]
    before = len(merged)
    merged = prefer_ats_postings(merged)
    if before > len(merged):
        print(f"Dropped {before - len(merged)} aggregator copies of roles that have an ATS posting.")
    merged.sort(key=lambda x: x.get('first_seen', ''), reverse=True)
    return merged


async def main():
    filtered, ats_index, stats = [], {}, {}

    if _SOURCES_CFG["github_feed_enabled"]:
        try:
            filtered, ats_index = await fetch_github_feed(stats)
        except Exception as e:  # a down or malformed feed manifest must not cost the run its other sources
            log_failure(log, "GitHub feed fetch failed, continuing with the other sources", e)
            stats["github_feed"] = {"fetched": 0, "kept": 0, "error": f"{type(e).__name__}: {e}"[:120]}
    filtered.extend(fetch_watched(stats))
    if _SOURCES_CFG["jobspy_enabled"]:
        filtered.extend(fetch_jobspy(stats))
        print(f"Candidate rows so far (before final deduplication): {len(filtered):,}")
    if _SOURCES_CFG["job_boards_enabled"]:
        filtered.extend(fetch_boards(stats))
        print(f"Candidate rows so far (before final deduplication): {len(filtered):,}")

    stats["fetched_at"] = datetime.now(UTC).isoformat()
    try:
        atomic_write_json(SOURCE_STATS_PATH, stats)
    except OSError as e:
        log.warning(f"Could not save source stats: {e}")

    linked = link_ats_postings(filtered, ats_index)
    if linked:
        print(f"Re-pointed {linked:,} job-board rows at the employer's ATS posting.")

    blocked_urls = load_blocklist()
    if blocked_urls:
        print(f"Skipping {len(blocked_urls):,} URLs already synced, exported or dismissed.")

    merged = merge_with_existing(filtered, ats_index, blocked_urls)
    atomic_write_json(FILTERED_JOBS_PATH, merged)
    print(f"Saved {len(merged):,} jobs to {display_path(FILTERED_JOBS_PATH)}")


if __name__ == "__main__":
    setup_logging()
    asyncio.run(main())
