"""Stage 2: enrich filtered jobs with full job descriptions.

Already-enriched jobs are skipped. Each posting is fetched from its ATS's public
JSON API when one is recognized (Ashby, Lever, Greenhouse, BambooHR, Workday CXS,
Workable), falling back to scraping the HTML page. Closed or expired postings are marked so
later stages can drop them.

Job-board rows (Indeed, Glassdoor and others) arrive with their description, so they are not fetched again. When one
links straight to a Greenhouse, Lever or Ashby posting, only the location the employer gives there is read, since the
board's own label can be missing or wrong.
"""
import asyncio
import html as html_lib
import json
import logging
import re
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlparse
from weakref import WeakKeyDictionary

import aiohttp
from bs4 import BeautifulSoup

from job_search_pipeline.core.config import (
    CFG,
    WINDOW_KEY,
    atomic_write_json,
    display_path,
    get_path,
    load_json,
    term_regex,
)
from job_search_pipeline.core.descriptions import (
    EXPIRED,
    FAILED,
    OK,
    Description,
    description_of,
    expired,
    failed,
)
from job_search_pipeline.core.http import (
    HTML_HEADERS,
    JSON_HEADERS,
    log_failure,
    public_socket,
)
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.core.places import UNSPECIFIED_LOCATIONS, is_location_count
from job_search_pipeline.core.posting_age import earliest, iso_day
from job_search_pipeline.direct_links import (
    ashby_location,
    greenhouse_location,
    lever_location,
    slug_guesses,
)
from job_search_pipeline.sources.filter import is_recent, url_path_abroad

log = logging.getLogger("job_search_pipeline.scrape")

_SKILLS_CFG = CFG["skills_and_scoring"]
_SCRAPER_CFG = CFG["scraper"]

SCRAPE_CONCURRENCY = int(_SCRAPER_CFG["concurrency"])
DETECT_STACK_KEYWORDS = (
    _SKILLS_CFG.get("detect_stack_keywords")
    or _SKILLS_CFG.get("core_strengths")
    or []
)
_STACK_TERM_RES = [(kw, term_regex(kw.lower())) for kw in DETECT_STACK_KEYWORDS]

_TIMEOUT_SHORT = aiohttp.ClientTimeout(total=10)
_TIMEOUT_WORKDAY = aiohttp.ClientTimeout(total=8)
_TIMEOUT_FALLBACK = aiohttp.ClientTimeout(total=15)
_MIN_API_DESC_LEN = 50
_NO_DESCRIPTION = failed("no description found")

_MULTI_NEWLINE_RE = re.compile(r'\n\s*\n+')
_APOS = r'[\x27\u2019]'  # career pages often use a curly apostrophe ("What you’ll bring")
_REQUIREMENTS_RE = re.compile(
    r'(?i)(?:requirements|qualifications|what you(?:' + _APOS + r'll|' + _APOS + r're| will| need to)? bring'
    r'|what we(?:' + _APOS + r're| are)? looking for|who you are|basic qualifications'
    r'|minimum qualifications)[\s\S]{100,2500}'
)
# LinkedIn/Indeed descriptions are markdown, so a heading is often bold ("**Required Qualifications**")
_REQUIREMENTS_HEADING_RE = re.compile(
    r'(?im)^[ \t]*(?:#+\s*)?(?:\*\*|__)?[ \t]*(?:job |minimum |basic |key |all )?'
    r'(?:requirements|qualifications|required (?:skills|qualifications)'
    r'|what you(?:' + _APOS + r'll|' + _APOS + r're| will| need to)? bring'
    r'|wh(?:at|o) we(?:' + _APOS + r're| are)? looking for|who you are|about you|you (?:have|bring)|what you have'
    r'|you might be a fit|(?:this role|you) (?:could|would|might) be a (?:great |good )?fit if you have'
    r'|this role requires|must\\?[- ]haves?(?: skills)?'
    r'|what you(?:' + _APOS + r'll| will| should)? (?:need|have))\b[^\n]{0,40}$'
)
# Headings that follow the requirements: the window stops there, so perks ("grow into distributed systems")
# are not read as asks
_AFTER_REQUIREMENTS_HEADING_RE = re.compile(
    r'(?im)^[ \t]*(?:#+\s*)?(?:\*\*|__)?[ \t]*(?:why (?:join|work)|(?:our |the )?(?:benefits|perks)|what we offer'
    r'|compensation|salary|pay (?:range|transparency)|base pay|about us|equal (?:employment )?opportunity'
    r'|how to apply|life at)\b[^\n]{0,60}$'
)
_EEO_BOILERPLATE_RE = re.compile(
    r'(?i)without regard to|race, color|equal (?:employment )?opportunity|reasonable accommodation'
)
_JOB_DESC_CLASS_RE = re.compile(r'job-description|description', re.IGNORECASE)
_CLOSED_POSTING_RE = re.compile(
    r'current openings at|no longer (?:available|open)|(?:no longer|not currently) accepting (?:new )?applications'
    r'|job (?:not found|has been filled|is closed)|position has been filled', re.IGNORECASE
)
_FOR_PARAM_RE = re.compile(r'for=([^&]+)')
_TOKEN_PARAM_RE = re.compile(r'token=([^&]+)')


def clean_html(html_str):
    if not html_str:
        return ''
    if '&lt;' in html_str:
        html_str = html_lib.unescape(html_str)
    try:
        soup = BeautifulSoup(html_str, 'html.parser')
        for s in soup(['script', 'style', 'nav', 'header', 'footer', 'noscript', 'svg']):
            s.extract()
        for tag in soup.find_all(['br', 'p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6']):
            tag.insert_after('\n')
        text = soup.get_text()
        text = _MULTI_NEWLINE_RE.sub('\n\n', text)
        return text.strip()
    except Exception as e:
        log_failure(log, "Could not parse a description", e)
        return ''


def extract_requirements(full_text):
    if not full_text:
        return ''
    if len(full_text) <= 3500:
        return full_text
    m = _REQUIREMENTS_HEADING_RE.search(full_text)
    if m:
        window = full_text[m.start():m.start() + 2500]
        end = _AFTER_REQUIREMENTS_HEADING_RE.search(window, 200)
        return (window[:end.start()] if end else window).strip()
    for m in _REQUIREMENTS_RE.finditer(full_text):
        if not _EEO_BOILERPLATE_RE.search(m.group(0)[:300]):
            return m.group(0).strip()
    return full_text[:3000].strip()


def detect_stack(text):
    text_lower = (text or "").lower()
    return [kw for kw, pat in _STACK_TERM_RES if pat.search(text_lower)]


_api_failures = {}  # host -> count of ATS API calls that failed for a reason other than "no such posting"
_api_failure_reasons = {}  # reason ("HTTP 429", "timeout", ...) -> count, for the end-of-run summary


def _note_api_failure(url, why):
    """Count a failed ATS API call; the run prints one summary line instead of a line per URL."""
    host = urlparse(url).netloc
    _api_failures[host] = _api_failures.get(host, 0) + 1
    _api_failure_reasons[why] = _api_failure_reasons.get(why, 0) + 1


class _Reply(NamedTuple):
    """What one ATS API call came to: the JSON object, or why there is none. All empty when the API answered with
    something other than an object."""
    data: dict | None = None
    missing: bool = False  # 404 or 410: no such posting, or no such board
    failed: bool = False  # rate-limited, down, or not JSON: says nothing about the posting
    closed: bool = False  # the API says the posting is no longer public


async def _error_code(response):
    """The `errorCode` in an API's error reply, or '' when it has none."""
    try:
        data = await response.json(content_type=None)
    except ValueError:
        return ''
    return data.get('errorCode') or '' if isinstance(data, dict) else ''


async def _request_json(session, url, headers=None, timeout=None, closed_code=None):
    """GET a JSON object from an ATS API, as a _Reply. Network errors, bad JSON and unexpected statuses are logged and
    counted, since the caller then falls back to HTML scraping; anything else (a bug) is raised. A 403 carrying
    `closed_code` is the API's answer that the posting closed, not a failure."""
    try:
        async with session.get(url, headers=headers or HTML_HEADERS, timeout=timeout or _TIMEOUT_SHORT) as r:
            if r.status == 200:
                data = await r.json(content_type=None)
                return _Reply(data if isinstance(data, dict) else None)
            if r.status in (404, 410):
                return _Reply(missing=True)
            if closed_code and r.status == 403 and await _error_code(r) == closed_code:
                return _Reply(closed=True)
            _note_api_failure(url, f"HTTP {r.status}")
    except TimeoutError:
        _note_api_failure(url, "timeout")
    except (aiohttp.ClientError, ValueError) as e:
        _note_api_failure(url, type(e).__name__)
    return _Reply(failed=True)


async def _get_json(session, url, headers=None, timeout=None):
    """The JSON object at `url`, or None when the API has no such posting or the call fails (see _request_json)."""
    return (await _request_json(session, url, headers, timeout)).data


# Board-wide API replies, per session: an ATS that only answers for a whole board is asked once a run, and jobs
# that need the same board at the same time wait for the one request. Failures are not kept.
_board_requests: WeakKeyDictionary[Any, dict[str, asyncio.Task]] = WeakKeyDictionary()


async def _get_board_json(session, url):
    """_get_json for a reply shared by every job on a board. A job whose shared request failed asks once more, so
    one timeout doesn't cost every job on the board its description."""
    requests = _board_requests.setdefault(session, {})
    for _ in range(2):
        task = requests.get(url)
        started = task is None
        if started:
            task = requests[url] = asyncio.ensure_future(_get_json(session, url))
        data = None
        try:
            data = await task
        finally:
            if data is None and requests.get(url) is task:
                del requests[url]
        if data is not None or started:
            return data
    return None


def _path_parts(path):
    return path.strip('/').split('/')


_WORKPLACE_TYPES = {'remote': 'Remote', 'hybrid': 'Hybrid', 'onsite': 'On-site', 'on-site': 'On-site'}


def workplace_note(workplace_type):
    """A 'Workplace: ...' line from a board's structured workplace type, or ''. The text often never says whether a
    role is remote, and a feed location of just "United States" doesn't either."""
    kind = _WORKPLACE_TYPES.get(str(workplace_type or '').strip().lower())
    return f"\n\nWorkplace: {kind}" if kind else ''


async def _fetch_ashby(session, url, parsed, company):
    if 'ashbyhq.com' not in parsed.netloc.lower():
        return None
    parts = _path_parts(parsed.path)
    if len(parts) < 2:
        return None
    org, job_id = parts[0], parts[1].lower()
    data = await _get_board_json(session, f'https://api.ashbyhq.com/posting-api/job-board/{org}')
    for item in (data or {}).get('jobs') or []:
        if not isinstance(item, dict):
            continue
        if job_id in str(item.get('id') or '').lower() or job_id in str(item.get('jobUrl') or '').lower():
            desc = clean_html(item.get('descriptionHtml') or item.get('descriptionPlain') or '')
            if desc:
                note = workplace_note(item.get('workplaceType') or ('remote' if item.get('isRemote') is True else None))
                return Description(desc + note, posted=iso_day(item.get('publishedAt')))
    return None


def lever_description(data):
    """The full description of a Lever posting, which its API splits into intro, lists and closing text."""
    lists_text = ''.join(f"\n\n{lst.get('text') or ''}:\n" + clean_html(lst.get('content') or '')
                         for lst in (data.get('lists') or []) if isinstance(lst, dict))
    return clean_html(data.get('description') or '') + lists_text + '\n\n' + clean_html(data.get('additional') or '')


def _lever_posting_api(parsed, parts):
    """The API address of a Lever posting. EU customers' boards (jobs.eu.lever.co) have an API host of their own."""
    host = 'api.eu.lever.co' if '.eu.lever.co' in parsed.netloc.lower() else 'api.lever.co'
    return f'https://{host}/v0/postings/{parts[0]}/{parts[1]}'


async def _fetch_lever(session, url, parsed, company):
    if 'lever.co' not in parsed.netloc.lower():
        return None
    parts = _path_parts(parsed.path)
    if len(parts) < 2:
        return None
    data = await _get_json(session, _lever_posting_api(parsed, parts))
    if not data:
        return None
    full_desc = lever_description(data)
    if len(full_desc.strip()) <= _MIN_API_DESC_LEN:
        return None
    return Description(full_desc + workplace_note(data.get('workplaceType')), posted=iso_day(data.get('createdAt')))


def _greenhouse_board_and_job(url, parsed, company):
    """(board token, job id) from a Greenhouse URL, or from a gh_jid param on a company career site."""
    gh_jid = parse_qs(parsed.query).get('gh_jid', [None])[0]
    if 'greenhouse.io' not in parsed.netloc.lower():
        return (company, gh_jid) if gh_jid else (None, None)
    parts = _path_parts(parsed.path)
    if len(parts) >= 3 and parts[1] == 'jobs':
        return parts[0], parts[2]
    board = None
    if 'for=' in url:
        for_m = _FOR_PARAM_RE.search(url)
        if for_m:
            board = for_m.group(1)
        token_m = _TOKEN_PARAM_RE.search(url)
        if token_m:
            gh_jid = token_m.group(1)
    return board, gh_jid


async def _greenhouse_board_lacks(session, board, job_id):
    """True when the board can be read and lists other jobs but not this one. A 404 for the job alone doesn't say it
    closed: a career site's link doesn't name its board, so the one taken from the company name may not exist."""
    data = await _get_board_json(session, f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs')
    listed = {str(j.get('id')) for j in (data or {}).get('jobs') or [] if isinstance(j, dict)}
    return bool(listed) and str(job_id) not in listed


async def _fetch_greenhouse(session, url, parsed, company):
    board, job_id = _greenhouse_board_and_job(url, parsed, company)
    if not (board and job_id):
        return None
    reply = await _request_json(session, f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}')
    if reply.missing and await _greenhouse_board_lacks(session, board, job_id):
        return expired("no longer on the company's Greenhouse board")
    data = reply.data
    desc = clean_html((data or {}).get('content', ''))
    # Not updated_at, which moves with every edit
    return Description(desc, posted=iso_day(data.get('first_published'))) if len(desc) > _MIN_API_DESC_LEN else None


async def _fetch_bamboohr(session, url, parsed, company):
    netloc = parsed.netloc.lower()
    if 'bamboohr.com' not in netloc:
        return None
    job_id = _path_parts(parsed.path)[-1]
    data = await _get_json(session, f'https://{netloc}/careers/{job_id}/detail', headers=JSON_HEADERS)
    result = (data or {}).get('result')
    opening = result.get('jobOpening') if isinstance(result, dict) else None
    desc = clean_html(opening.get('description') if isinstance(opening, dict) else '')
    if len(desc) <= _MIN_API_DESC_LEN:
        return None
    return Description(desc + _bamboohr_location_note(opening), posted=iso_day(opening.get('datePosted')))


# BambooHR's jobOpening.locationType: '0' on-site, '1' remote, '2' hybrid
_BAMBOOHR_LOCATION_TYPES = {'0': 'On-site', '1': 'Remote', '2': 'Hybrid'}


def _bamboohr_location_note(opening):
    """A 'Workplace: ...' line from BambooHR's structured location fields, or ''.
    Many BambooHR boards give the feed no location and say nothing about remote work in the JD body, so
    without this the evaluator's jd_location gate drops remote roles (e.g. "Growth Engineer (Global)")."""
    kind = _BAMBOOHR_LOCATION_TYPES.get(str(opening.get('locationType')))
    if not kind:
        return ''
    place = []
    for field in ('atsLocation', 'location'):
        loc = opening.get(field)
        if isinstance(loc, dict):
            place = [str(loc[k]) for k in ('city', 'state', 'country', 'addressCountry') if loc.get(k)]
            if place:
                break
    return f"\n\nWorkplace: {kind}" + (f" ({', '.join(place)})" if place else '')


# The errorCode of Workday's 403 for a posting it knows but no longer shows. An id it never had is a 404 with S21.
_WORKDAY_CLOSED_CODE = 'S22'
_LOCALE_RE = re.compile(r'[a-z]{2}(?:-[A-Z]{2})?')  # the first part of a Workday URL's path, in some links


async def _fetch_workday(session, url, parsed, company):
    """Workday CXS API; the site segment is not always in the public URL, so try up to 3 patterns."""
    netloc = parsed.netloc.lower()
    if 'myworkdayjobs.com' not in netloc:
        return None
    parts = _path_parts(parsed.path)
    tenant = netloc.split('.')[0]
    has_locale = len(parts) > 1 and parts[1] not in ('job', 'details') and _LOCALE_RE.fullmatch(parts[0])
    site = parts[1] if has_locale else parts[0]
    job_slug = parts[-1]
    for cxs_site in (site, tenant, 'careers'):
        cxs_url = f'https://{netloc}/wday/cxs/{tenant}/{cxs_site}/job/{job_slug}'
        reply = await _request_json(session, cxs_url, headers=JSON_HEADERS, timeout=_TIMEOUT_WORKDAY,
                                    closed_code=_WORKDAY_CLOSED_CODE)
        if reply.closed:
            return expired("Workday no longer shows the posting")
        if reply.failed:
            return None  # rate-limited or down: the other site patterns would fail the same way
        info = (reply.data or {}).get('jobPostingInfo')
        desc = clean_html(info.get('jobDescription') if isinstance(info, dict) else '')
        if len(desc) > _MIN_API_DESC_LEN:
            return Description(desc, posted=iso_day(info.get('startDate')), locations=_workday_locations(info))
    return None


def _workday_locations(info):
    """The places a Workday posting lists ("Fridley, Minnesota, United States of America; ..."), or ''. A role posted
    in several gives the feed only "2 Locations", and some reach it with no location at all: the location rules can
    judge neither."""
    extra = info.get('additionalLocations')
    places = [info.get('location'), *(extra if isinstance(extra, list) else [])]
    return '; '.join(dict.fromkeys(p.strip() for p in places if isinstance(p, str) and p.strip()))


_WORKABLE = 'https://apply.workable.com'
_WORKABLE_PATH_RE = re.compile(r'/(?:([^/]+)/)?j/(\w+)(?:/|$)')  # /j/{id}, or /{account}/j/{id}
_WORKABLE_CLOSED_PATH = '/oops'  # where the link of a posting that is gone leads
_WORKABLE_MAX_FAILURES = 3


class _WorkableBoards:
    """What one run has read from Workable, which throttles callers that hurry: a lock to ask for one thing at a time,
    every posting on the boards read so far, and how many requests in a row have failed."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.postings = {}  # id -> its entries: a board lists a role once for each place it is posted in
        self.failures = 0


_workable_boards: WeakKeyDictionary[Any, _WorkableBoards] = WeakKeyDictionary()


async def _workable_redirect(session, url):
    """The path a Workable link redirects to, '' when Workable has no such link, or None when the request failed."""
    try:
        async with session.get(url, headers=HTML_HEADERS, timeout=_TIMEOUT_SHORT, allow_redirects=False) as r:
            if r.status in (404, 410):
                return ''
            path = urlparse(r.headers.get('Location') or '').path
            posting = _WORKABLE_PATH_RE.match(path)
            if path == _WORKABLE_CLOSED_PATH or (posting and posting[1]):
                return path
            _note_api_failure(url, f"HTTP {r.status}")
    except TimeoutError:
        _note_api_failure(url, "timeout")
    except (aiohttp.ClientError, ValueError) as e:
        _note_api_failure(url, type(e).__name__)
    return None


async def _workable_board(session, account, job_id):
    """(the _Reply holding every posting on the board that has `job_id`, the account name). The board is asked for by the
    company's account name, which the feed's links (/j/{id}) leave out; the link's redirect gives it."""
    if not account:
        path = await _workable_redirect(session, f'{_WORKABLE}/j/{job_id}')
        if path is None:
            return _Reply(failed=True), None
        found = _WORKABLE_PATH_RE.match(path)
        if not found:
            return _Reply(closed=True), None
        account = found[1]
    url = f'{_WORKABLE}/api/v1/widget/accounts/{account}?details=true'
    return await _request_json(session, url, headers=JSON_HEADERS), account


async def _workable_new_id(session, account, job_id):
    """The id a posting has now: '' when Workable no longer has it, or None when the request failed. An employer can
    publish an open role again under a new id. The board then lists only that one, while the old link still works."""
    reply = await _request_json(session, f'{_WORKABLE}/api/v1/accounts/{account}/jobs/{job_id}', headers=JSON_HEADERS)
    if reply.failed:
        return None
    return str((reply.data or {}).get('shortcode') or '').upper()


async def _fetch_workable(session, url, parsed, company):
    """Workable's public board API: one request brings every posting a company has. Its API for a single posting refuses
    after a hundred or so. Whatever comes of it is final for this run, since the page itself holds no text without
    JavaScript; a posting that could not be read is tried again next run."""
    link = _WORKABLE_PATH_RE.match(parsed.path)
    if parsed.netloc.lower() != 'apply.workable.com' or not link:
        return None
    job_id = link[2].upper()
    boards = _workable_boards.setdefault(session, _WorkableBoards())
    async with boards.lock:
        if job_id not in boards.postings:
            if boards.failures >= _WORKABLE_MAX_FAILURES:
                return failed("Workable kept refusing requests this run")
            reply, account = await _workable_board(session, link[1], job_id)
            boards.failures = boards.failures + 1 if reply.failed else 0
            if reply.closed:
                return expired("Workable no longer shows the posting")
            postings: dict[str, list[dict]] = {}
            for entry in (reply.data or {}).get('jobs') or []:
                if isinstance(entry, dict):
                    postings.setdefault(str(entry.get('shortcode')).upper(), []).append(entry)
            if not postings:  # not proof that the posting closed: its link still works
                return failed("could not read the company's Workable board")
            boards.postings.update(postings)
            if job_id not in postings:
                new_id = await _workable_new_id(session, account, job_id)
                if new_id is None:
                    return failed("could not ask Workable about a posting its board doesn't list")
                if new_id in postings:
                    boards.postings[job_id] = postings[new_id]
        entries = boards.postings.get(job_id)
    if not entries:
        return expired("no longer on the company's Workable board")
    posting = entries[0]
    desc = clean_html(posting.get('description'))
    if len(desc) <= _MIN_API_DESC_LEN:
        return _NO_DESCRIPTION
    note = workplace_note('remote' if posting.get('telecommuting') is True else None)
    return Description(desc + note, posted=iso_day(posting.get('published_on')), locations=_workable_locations(entries))


def _workable_locations(entries):
    """Every place a Workable role is posted in, countries spelled out ("Karachi, Sindh, Pakistan; United States").
    The country Georgia is left as its code, "GE": spelled out, it would read as the US state."""
    places = [{**place, 'country': 'GE'} if place.get('countryCode') == 'GE' else place
              for entry in entries for place in entry.get('locations') or [] if isinstance(place, dict)]
    names = (', '.join(str(place[k]) for k in ('city', 'region', 'country') if place.get(k)) for place in places)
    return '; '.join(dict.fromkeys(name for name in names if name))


_DATE_POSTED_RE = re.compile(r'"datePosted"\s*:\s*"([^"]+)"')


def _is_filler_date(value):
    """True for the moment the page was made, minus two years: what iCIMS gives for a posting without a date. A real
    one there is midnight."""
    try:
        age = datetime.now(UTC) - datetime.fromisoformat(value)
    except (TypeError, ValueError):  # no time zone, or not a date
        return False
    days = round(age / timedelta(days=1))
    return 729 <= days <= 732 and abs(age - timedelta(days=days)) < timedelta(minutes=5)


def _posted_from_page(soup):
    """The day in a career page's JobPosting markup (the JSON-LD that search engines read; iCIMS, Paylocity and most
    career sites have it), or '' when it has none or lists roles with different dates."""
    days = {iso_day(value) for script in soup.find_all('script', type='application/ld+json')
            for value in _DATE_POSTED_RE.findall(script.string or '') if not _is_filler_date(value)}
    return days.pop() if len(days) == 1 else ''


def _description_from_html(html):
    """The Description on a career page, expired when the page says it closed, or None when nothing useful was found."""
    try:
        soup = BeautifulSoup(html, 'html.parser')
        page_text = soup.get_text(' ', strip=True)[:3000]
        if _CLOSED_POSTING_RE.search(page_text):
            return expired("closed-posting page")
        posted = _posted_from_page(soup)
        job_desc_div = soup.find('div', class_=_JOB_DESC_CLASS_RE)
        if job_desc_div:
            desc = clean_html(str(job_desc_div))
            if len(desc) > 100:
                return Description(desc, posted=posted)
        desc = clean_html(html)
        if len(desc) > 200:
            return Description(desc, posted=posted)
    except Exception as e:  # falls through to the next description source
        log_failure(log, "Could not parse a career page", e)
    return None


def _redirected_to_board(path, final_path):
    """True when a posting URL was redirected up to its job board (a closed posting). A redirect to another
    posting-level page is not: some boards re-issue a live posting under a new id and forward the old link."""
    if final_path is None:
        return False
    job_id = path.rstrip('/').split('/')[-1]
    if not job_id or job_id in final_path:
        return False
    depth = len([p for p in path.split('/') if p])
    return len([p for p in final_path.split('/') if p]) < depth


def _greenhouse_says_closed(final_url):
    """True for the page Greenhouse sends the link of a closed posting to: the board, with ?error=true. A grnh.se short
    link is no deeper than the board, so _redirected_to_board can't tell."""
    final = urlparse(final_url)
    return f".{final.hostname}".endswith('.greenhouse.io') and parse_qs(final.query).get('error') == ['true']


_PAGES_AT_ONCE = 3  # per site: Paylocity refuses most of a burst of 15 with HTTP 429
_PAGE_ATTEMPTS = 3
_PAGE_MAX_REFUSED = 3
_RETRY_AFTER_DEFAULT = 3  # seconds, when a 429 doesn't say
_RETRY_AFTER_MAX = 10


class _PageSite:
    """What one run knows about a site whose posting pages it reads: the slots for asking it, when it may be asked again
    after a 429, and how many postings in a row it kept refusing."""

    def __init__(self):
        self.slots = asyncio.Semaphore(_PAGES_AT_ONCE)
        self.resume_at = 0.0
        self.refused = 0

    async def wait_out_pause(self):
        delay = self.resume_at - asyncio.get_running_loop().time()
        if delay > 0:
            await asyncio.sleep(delay)

    def pause(self, seconds):
        self.resume_at = max(self.resume_at, asyncio.get_running_loop().time() + seconds)


_page_sites: WeakKeyDictionary[Any, dict[str, _PageSite]] = WeakKeyDictionary()


def _retry_after(headers):
    """The seconds a 429 asks to wait. The header can also hold a date, which is read as not saying."""
    value = str(headers.get('Retry-After') or '').strip()
    return int(value) if value.isdecimal() else _RETRY_AFTER_DEFAULT


async def _read_page(session, url, path):
    """(the Description on the posting page, None), or (the failure, seconds to wait) when the site answers 429.
    Expired postings are recognized by status code, redirect, or page text."""
    try:
        async with session.get(url, headers=HTML_HEADERS, timeout=_TIMEOUT_FALLBACK) as r:
            if r.status in (404, 410):
                return expired(f"HTTP {r.status}"), None
            if r.status != 200:
                return failed(f"HTTP {r.status}"), _retry_after(r.headers) if r.status == 429 else None
            if _redirected_to_board(path, r.url.path if r.history else None) or _greenhouse_says_closed(str(r.url)):
                return expired("redirected to job board"), None
            return _description_from_html(await r.text(errors='replace')) or _NO_DESCRIPTION, None
    except TimeoutError:
        return failed("timeout on direct scrape"), None
    except (aiohttp.ClientError, OSError, ValueError) as e:  # anything else is a bug: _process_job_safely logs it
        return failed(f"{type(e).__name__}: {e}"), None


async def _fetch_html(session, url, path):
    """Scrape the posting page itself, a few at a time per site. A 429 pauses every request to that site for as long as
    it asks. A site that keeps refusing, or asks for a long wait, is left alone for the rest of the run."""
    site = _page_sites.setdefault(session, {}).setdefault(urlparse(url).netloc.lower(), _PageSite())
    async with site.slots:
        for _ in range(_PAGE_ATTEMPTS):
            if site.refused >= _PAGE_MAX_REFUSED:
                return failed("skipped after repeated HTTP 429")
            await site.wait_out_pause()
            desc, wait = await _read_page(session, url, path)
            if wait is None:
                site.refused = 0
                return desc
            if wait > _RETRY_AFTER_MAX:
                site.refused = _PAGE_MAX_REFUSED
                return desc
            site.pause(wait)
        site.refused += 1
        return desc


# Structured ATS JSON APIs, tried in order before falling back to HTML scraping
_ATS_FETCHERS = (_fetch_ashby, _fetch_lever, _fetch_greenhouse, _fetch_bamboohr, _fetch_workday, _fetch_workable)


async def fetch_jd(session, job):
    """The posting's Description: its full text, or why there is none."""
    url = job.get('url', '')
    if not url:
        return _NO_DESCRIPTION
    parsed = urlparse(url)
    company = (job.get('company') or '').lower()
    for fetcher in _ATS_FETCHERS:
        desc = await fetcher(session, url, parsed, company)
        if desc:
            return desc
    return await _fetch_html(session, url, parsed.path)


_PRESCRAPED_ATS = {'indeed', 'linkedin', 'glassdoor', 'remoteok', 'remotive', 'jobicy', 'himalayas', 'we work remotely',
                   "hn who's hiring"}


def _needs_full_jd(job):
    """Older entries saved only the trimmed requirements text; the evaluator needs the full JD.
    Pre-scraped sources already hold the full text, so it is backfilled from description_ai."""
    if job.get('description_full'):
        return False
    if (job.get('ats') or '').lower() in _PRESCRAPED_ATS:
        job['description_full'] = job.get('description_ai', '')
        return False
    return True


def _has_complete_jd(job):
    """True when the job already holds a usable, open, full description and needs no re-scrape."""
    needs_full_jd = _needs_full_jd(job)  # always run: it backfills description_full for pre-scraped sources
    desc = job.get('description_ai') or ''
    if description_of(job).status != OK:
        return False
    prescraped = (job.get('ats') or '').lower() in _PRESCRAPED_ATS
    return (not needs_full_jd and len(desc) > 100
            and (prescraped or not _CLOSED_POSTING_RE.search(desc[:3000])))


def save_description(job, desc):
    """Put a fetched Description, the requirements cut from it and the stack it names on `job`."""
    job['description_full'] = desc.text
    job['description_ai'] = extract_requirements(desc.text)
    job['stack_detected'] = detect_stack(desc.text)
    job['jd_status'] = desc.status
    job['jd_checked'] = datetime.now(UTC).isoformat(timespec='seconds')
    feed_location = (job.get('location') or '').strip()
    if desc.locations and (feed_location.lower() in UNSPECIFIED_LOCATIONS or is_location_count(feed_location)):
        job['location'] = desc.locations
    elif desc.locations and (job.get('ats') or '').lower() == 'workable':
        # The feed cuts these to "Remote, PK (+5 more)": a country code the location rules can't read, and the United
        # States may be one of the 5
        job['employer_location'] = desc.locations
    if desc.posted:
        job['posted'] = earliest(job.get('posted'), desc.posted)
    if desc.detail:
        job['jd_detail'] = desc.detail
    else:
        job.pop('jd_detail', None)


async def process_job(semaphore, session, job):
    if _has_complete_jd(job):
        if not job.get('stack_detected'):
            job['stack_detected'] = detect_stack(job.get('description_ai', ''))
        return job

    async with semaphore:
        desc = await fetch_jd(session, job)

    save_description(job, desc)
    return job


async def _process_job_safely(semaphore, session, job):
    """process_job, except that a posting it can't handle is marked as an error (and so retried next run): one odd
    URL or API reply must not cost the run every other description."""
    try:
        return await process_job(semaphore, session, job)
    except Exception as e:
        log_failure(log, f"Could not process {job.get('url')}", e)
        save_description(job, failed(f"{type(e).__name__}: {e}"))
        return job


async def _employer_posting(session, job):
    """(location, day posted) on the employer's own Greenhouse, Lever or Ashby posting that the job links to, '' for
    either it doesn't give, or None when the link is to another site or the posting can't be read."""
    url = job.get('url') or ''
    parsed = urlparse(url)
    host, parts = parsed.netloc.lower(), _path_parts(parsed.path)
    if 'ashbyhq.com' in host and len(parts) >= 2:
        data = await _get_board_json(session, f'https://api.ashbyhq.com/posting-api/job-board/{parts[0]}')
        for item in (data or {}).get('jobs') or []:
            if isinstance(item, dict) and parts[1].lower() == str(item.get('id') or '').lower():
                return ashby_location(item), iso_day(item.get('publishedAt'))
        return None
    if 'lever.co' in host and len(parts) >= 2:
        data = await _get_json(session, _lever_posting_api(parsed, parts))
        return (lever_location(data), iso_day(data.get('createdAt'))) if data else None
    board, job_id = _greenhouse_board_and_job(url, parsed, '')
    job_id = job_id or parse_qs(parsed.query).get('gh_jid', [None])[0]
    if not job_id:
        return None
    # A career site's gh_jid link doesn't name the board. Job ids are unique across Greenhouse, so a guessed board
    # that has this id is the right one.
    boards = [board] if board else [slug for slug, _ in slug_guesses(job.get('company'), job.get('company_site'))]
    for slug in boards:
        data = await _get_json(session, f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}')
        if data:
            return greenhouse_location(data), iso_day(data.get('first_published'))
    return None


async def add_employer_locations(semaphore, session, jobs):
    """Set `employer_location`, and the employer's posting date when it is earlier than the board's, on job-board rows
    that link to the employer's own posting; returns how many were read.
    A row that was read before is skipped, and one that could not be read is tried again next run."""
    async def add(job):
        try:
            async with semaphore:
                posting = await _employer_posting(session, job)
        except Exception as e:  # one odd URL or API reply must not cost the run its descriptions
            log_failure(log, f"Could not read the employer's location for {job.get('url')}", e)
            return False
        if posting is None:
            return False
        job['employer_location'], posted = posting
        if posted:
            job['posted'] = earliest(job.get('posted'), posted)
        return True

    targets = [j for j in jobs if (j.get('ats') or '').lower() in _PRESCRAPED_ATS and 'employer_location' not in j
               and description_of(j).status != EXPIRED]
    return sum(await asyncio.gather(*(add(j) for j in targets)))


def _given_up(job):
    """True for a posting whose description couldn't be fetched while it was new and whose URL names a foreign place.
    Stage 3 drops it on that URL, so asking again every run only adds requests and warnings. While it is new it is
    tried again: a role in several places can have a US one that only the posting names."""
    return (description_of(job).status == FAILED and url_path_abroad(urlparse(job['url']).path)
            and not is_recent(job.get('first_seen')))


def _load_enriched(output_file):
    """Previously enriched jobs that need no fetch (complete, known-expired or given up on), keyed by URL."""
    keep = {}
    for j in load_json(output_file, default=[]):
        if not j.get('url'):
            continue
        if _has_complete_jd(j) or description_of(j).status == EXPIRED or _given_up(j):
            keep[j['url']] = j
    return keep


def _failure_summary(jobs):
    """"recruiting.paylocity.com HTTP 429 x14, ..." for postings whose description couldn't be read, most first."""
    counts = Counter()
    for job in jobs:
        try:
            site = urlparse(job.get('url') or '').netloc
        except ValueError:
            site = ''
        counts[f"{site or 'bad link'} {description_of(job).detail.split(':')[0]}"] += 1
    return ", ".join(f"{what} x{n}" for what, n in counts.most_common())


async def main():
    input_file = sys.argv[1] if len(sys.argv) > 1 else get_path("filtered_jobs")
    output_file = sys.argv[2] if len(sys.argv) > 2 else get_path("enriched_jobs")

    with open(input_file, encoding='utf-8') as f:  # noqa: ASYNC230 -- one small read before any fetches start
        jobs = json.load(f)

    existing_by_url = _load_enriched(output_file)
    new_jobs = [j for j in jobs if j.get('url') not in existing_by_url]
    to_fetch = [j for j in new_jobs if not _has_complete_jd(j)]

    print(f"Already enriched: {len(jobs) - len(new_jobs):,}")
    if len(new_jobs) > len(to_fetch):
        print(f"New with a description from their source: {len(new_jobs) - len(to_fetch):,}")
    print(f"Fetching descriptions: {len(to_fetch):,} jobs (concurrency: {SCRAPE_CONCURRENCY})...")

    semaphore = asyncio.Semaphore(SCRAPE_CONCURRENCY)
    connector = aiohttp.TCPConnector(limit=50, limit_per_host=10, ttl_dns_cache=300, socket_factory=public_socket)

    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [_process_job_safely(semaphore, session, j) for j in new_jobs]
        new_enriched = await asyncio.gather(*tasks)
        wanted = {j.get('url') for j in jobs}
        located = await add_employer_locations(
            semaphore, session, [j for j in existing_by_url.values() if j['url'] in wanted] + new_enriched)

    success_count = sum(  # process_job fills in the job it is given
        1 for j in to_fetch
        if description_of(j).status == OK and len(j.get('description_ai', '')) > 100
    )
    print(f"Descriptions extracted: {success_count:,}/{len(to_fetch):,}")
    if located:
        print(f"Read the employer's own location for {located:,} job-board row(s).")
    if _api_failures:
        reasons = ", ".join(f"{why} x{n}" for why, n in sorted(_api_failure_reasons.items()))
        detail = ", ".join(f"{host} x{n}" for host, n in sorted(_api_failures.items()))
        log.warning(f"{sum(_api_failures.values())} ATS API call(s) failed ({reasons}); descriptions fell back "
                    f"to HTML scraping: {detail}")
    if unread := [j for j in to_fetch if description_of(j).status == FAILED]:
        log.warning(f"{len(unread)} description(s) could not be read: {_failure_summary(unread)}")

    merged_by_url = {**existing_by_url, **{j['url']: j for j in new_enriched if j.get('url')}}
    seen = set()
    all_enriched = []
    for j in jobs:
        url = j.get('url')
        if url and url not in seen and url in merged_by_url:
            enriched = merged_by_url[url]
            if WINDOW_KEY in j:  # the fetch window can widen after the description was saved
                enriched[WINDOW_KEY] = j[WINDOW_KEY]
            all_enriched.append(enriched)
            seen.add(url)

    atomic_write_json(output_file, all_enriched)
    print(f"Saved {len(all_enriched):,} enriched jobs to {display_path(output_file)}")


if __name__ == "__main__":
    setup_logging()
    asyncio.run(main())
