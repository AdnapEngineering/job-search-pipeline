"""Fetch postings from public job-board APIs: Remote OK, Jobicy, Himalayas,
We Work Remotely, and the monthly Hacker News "Who is hiring?" thread.

Jobs are filtered with the same title/company/salary rules as sources/filter.py
and returned in the same shape, with description_ai already filled so
scrape.py skips them.
"""
import html
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

from job_search_pipeline.core.config import CFG
from job_search_pipeline.core.http import get_json, get_text, log_failure
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.scrape import clean_html
from job_search_pipeline.sources.filter import (
    FOREIGN_RE,
    LOOKBACK_DAYS,
    US_PATTERN,
    is_local_metro,
    is_valid_company,
    is_valid_salary,
    is_valid_title,
)

log = logging.getLogger("job_search_pipeline.sources.job_boards")

_SOURCES_CFG = CFG["sources"]
_TITLES_CFG = CFG["titles"]
_LOC_CFG = CFG["location"]

REMOTEOK_URL = _SOURCES_CFG["remoteok_url"]
JOBICY_URL = _SOURCES_CFG["jobicy_url"]
HN_SEARCH_URL = _SOURCES_CFG["hn_search_url"]
HN_ITEM_URL = _SOURCES_CFG["hn_item_url"]

HN_THREAD_MAX_AGE_DAYS = int(_SOURCES_CFG["hn_thread_max_age_days"])
HIMALAYAS_SEARCH_URL = _SOURCES_CFG["himalayas_search_url"]
HIMALAYAS_MAX_PAGES = int(_SOURCES_CFG["himalayas_max_pages"])
HIMALAYAS_PAUSE_SECONDS = 1
WWR_FEEDS = list(_SOURCES_CFG["wwr_feeds"])
SEARCH_TERMS = list(_SOURCES_CFG["search_terms"])

_US_ELIGIBLE_RE = re.compile(
    _LOC_CFG["global_eligible_pattern"],
    re.IGNORECASE
)

# A range ending in M/B ("$40-60M raised", "$1-2B ARR") is funding or revenue, not pay: the lookahead skips it
_SALARY_RE = re.compile(
    r'\$\s?(\d[\d,.]*)\s*(k)?\s*(?:-|–|—|to)\s*\$?\s?(\d[\d,.]*+)\s*(k)?(?!\s*(?:m|mm|mil|million|b|bn|billion)\b)'
    r'|\$\s?(\d[\d,.]*)\s*(k)\b',
    re.IGNORECASE,
)
_HOURLY_RE = re.compile(r'/\s*(hr|hour)\b|per\s+hour|hourly', re.IGNORECASE)

_HN_ROLE_RE = re.compile(
    _TITLES_CFG["hn_role_pattern"],
    re.IGNORECASE,
)
_HN_NO_REMOTE_RE = re.compile(r'\b(no remote|not remote|remote not|part(?:ial|ially)? remote)\b')
_HN_EXTRA_FOREIGN_RE = re.compile(r'\b(eu|european|cet|germany|netherlands|india|brazil)\b')
_HN_MAX_TITLE_LEN = 80
_HN_US_RE = re.compile(r'\b(US|USA|U\.S\.A?\.?|[Uu]nited [Ss]tates)(?![a-z])')
_HN_NON_FULLTIME_RE = re.compile(r'\b(part[- ]time|contract|freelance)\b')
_HN_FULLTIME_RE = re.compile(r'\bfull[- ]?time\b')
_LOCAL_DISPLAY_NAME = _LOC_CFG["local_display_name"]
# WWR regions are a fixed list ("USA Only", "Europe Only", "Anywhere in the World", ...); "X Only" is a restriction
_WWR_US_REGION_RE = re.compile(r'\b(usa|us|united states|north america|americas)\b', re.IGNORECASE)


class PartialFetch(Exception):
    """Some of a board's requests failed with `errors`; `jobs` holds what the others gave."""

    def __init__(self, jobs, errors):
        super().__init__("; ".join(str(e) for e in errors))
        self.jobs, self.errors = jobs, errors


def _parse_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _is_recent(dt, days=LOOKBACK_DAYS):
    return dt is not None and datetime.now(UTC) - dt <= timedelta(days=days)


def _to_number(num, k_suffix):
    try:
        v = float(num.replace(',', ''))
    except ValueError:
        return None
    return v * 1000 if k_suffix else v


def _is_thousands(num):
    """True for a figure short enough to be in thousands ("210"), not one written out ("150,000")."""
    return (_to_number(num, None) or 0) < 1000


def parse_usd_salary(text):
    """Pull a USD range like '$150 - 210K' or '$120-160/hr' out of free text.
    Hourly rates are annualized at 2080 hours. Returns {'min','max'} or None."""
    if not text:
        return None
    m = _SALARY_RE.search(text)
    if not m:
        return None
    if m.group(5):
        lo = hi = _to_number(m.group(5), m.group(6))
    else:
        # One "k" covers both ends: "$150-210k", "$150k-210"
        either_k = m.group(2) or m.group(4)
        lo, hi = (_to_number(n, k or (either_k and _is_thousands(n)))
                  for n, k in ((m.group(1), m.group(2)), (m.group(3), m.group(4))))
    if lo is None or hi is None:
        return None
    if _HOURLY_RE.search(text[m.end():m.end() + 12]) or hi < 1000:
        lo, hi = lo * 2080, hi * 2080
    return {"min": int(lo), "max": int(hi)}


def _is_us_eligible(loc_lower):
    """For remote-only boards: reject locations that name only non-allowed regions."""
    if FOREIGN_RE.search(loc_lower):
        return bool(US_PATTERN.search(loc_lower) or _US_ELIGIBLE_RE.search(loc_lower))
    return True


def _passes_filters(job):
    return (is_valid_company(job['company'])
            and is_valid_title(job['title'])
            and is_valid_salary(job))


def _jobs_from(items, to_job, board):
    """The jobs `to_job` makes of a board's items that have a URL and pass the filters. An odd item is skipped, so it
    doesn't cost the board's others; when most can't be read the board has changed, which raises PartialFetch."""
    items, jobs, errors = list(items), [], []
    for item in items:
        try:
            job = to_job(item)
            if job and job['url'] and _passes_filters(job):
                job['posted'] = job['first_seen'][:10]  # these boards date each posting, and first_seen is that date
                jobs.append(job)
        except Exception as e:
            errors.append(e)
    if len(errors) * 2 > len(items):
        raise PartialFetch(jobs, errors[:1])
    if errors:
        log_failure(log, f"{board}: skipped {len(errors)} of {len(items)} postings it could not read; the first", errors[0])
    return jobs


def _add_unseen(jobs, seen, found):
    """Append the `found` jobs whose URL is not in `seen` yet."""
    for job in found:
        if job['url'] not in seen:
            seen.add(job['url'])
            jobs.append(job)


def _remoteok_job(item):
    """One Remote OK posting as a pipeline job, or None when it is stale or not US-eligible."""
    if not isinstance(item, dict) or 'position' not in item:  # the first item is the API's legal notice
        return None
    posted = _parse_date(item.get('date'))
    if not _is_recent(posted):
        return None
    loc = (item.get('location') or '').strip()
    if not _is_us_eligible(loc.lower()):
        return None
    desc = clean_html(item.get('description'))
    return {
        "title": (item.get('position') or '').strip(),
        "company": (item.get('company') or '').strip(),
        "location": f"Remote - {loc}" if loc else "Remote",
        "remote": True,
        "salary": _structured_usd_salary('USD', item.get('salary_min'), item.get('salary_max'), 'year'),
        "url": item.get('url') or item.get('apply_url'),
        "first_seen": posted.isoformat(),
        "description_ai": desc,
        "description_full": desc,
        "ats": "RemoteOK",
    }


def fetch_remoteok():
    return _jobs_from(get_json(REMOTEOK_URL), _remoteok_job, "Remote OK")


def _structured_usd_salary(currency, raw_min, raw_max, period):
    if (currency or 'USD') != 'USD' or not raw_max:
        return None
    try:
        lo, hi = float(raw_min or raw_max), float(raw_max)
    except (TypeError, ValueError):
        return None
    if hi <= 0:
        return None
    if str(period or '').lower().startswith('hour'):
        lo, hi = lo * 2080, hi * 2080
    return {"min": int(lo), "max": int(hi)}


def _jobicy_job(item):
    """One Jobicy posting as a pipeline job, or None when it is stale, not full time or not US-eligible."""
    posted = _parse_date(item.get('pubDate'))
    if not _is_recent(posted):
        return None
    if not any('full' in str(t).lower() for t in (item.get('jobType') or ['Full-Time'])):
        return None
    loc = (item.get('jobGeo') or '').strip()
    if not _is_us_eligible(loc.lower()):
        return None
    desc = clean_html(html.unescape(item.get('jobDescription') or ''))
    return {
        "title": html.unescape(item.get('jobTitle') or '').strip(),
        "company": html.unescape(item.get('companyName') or '').strip(),
        "location": f"Remote - {loc}" if loc else "Remote",
        "remote": True,
        "salary": _structured_usd_salary(item.get('salaryCurrency'), item.get('salaryMin'), item.get('salaryMax'),
                                         item.get('salaryPeriod')),
        "url": item.get('url'),
        "first_seen": posted.isoformat(),
        "description_ai": desc,
        "description_full": desc,
        "ats": "Jobicy",
    }


def fetch_jobicy():
    return _jobs_from(get_json(JOBICY_URL).get('jobs') or [], _jobicy_job, "Jobicy")


def _himalayas_job(item):
    """One Himalayas search hit as a pipeline job, or None when it is stale, not full time or not US-eligible."""
    try:
        posted = datetime.fromtimestamp(int(item.get('pubDate')), UTC)
    except (TypeError, ValueError):
        return None
    if not _is_recent(posted):
        return None
    if 'full' not in str(item.get('employmentType') or 'Full Time').lower():
        return None
    places = [str(p) for p in item.get('locationRestrictions') or []]
    loc = ", ".join(places)
    if places and not _is_us_eligible(loc.lower()):
        return None
    salary = _structured_usd_salary(item.get('currency'), item.get('minSalary'), item.get('maxSalary'),
                                    item.get('salaryPeriod'))
    desc = clean_html(item.get('description') or '')
    return {
        "title": (item.get('title') or '').strip(),
        "company": (item.get('companyName') or '').strip(),
        "location": f"Remote - {loc}" if loc else "Remote",
        "remote": True,
        "salary": salary,
        "url": item.get('guid') or (item.get('applicationLink') or '').split('?')[0],
        "first_seen": posted.isoformat(),
        "description_ai": desc,
        "description_full": desc,
        "ats": "Himalayas",
    }


def fetch_himalayas(terms=None):
    """Search Himalayas once per search term, newest first, paging until postings fall out of the lookback.
    A failed request ends the search (the rest would go to the same struggling site) and raises PartialFetch."""
    jobs, seen = [], set()
    for term in terms or SEARCH_TERMS:
        for page in range(1, HIMALAYAS_MAX_PAGES + 1):
            query = urllib.parse.urlencode({"q": term, "country": "United States",
                                            "employment_type": "Full Time", "sort": "recent", "page": page})
            try:
                items = get_json(f"{HIMALAYAS_SEARCH_URL}?{query}").get('jobs') or []
                time.sleep(HIMALAYAS_PAUSE_SECONDS)
                _add_unseen(jobs, seen, _jobs_from(items, _himalayas_job, "Himalayas"))
                oldest = min((int(i.get('pubDate') or 0) for i in items), default=0)
            except PartialFetch as e:  # most of the page could not be read: keep what was
                _add_unseen(jobs, seen, e.jobs)
                raise PartialFetch(jobs, e.errors) from e
            except Exception as e:
                raise PartialFetch(jobs, [e]) from e
            if len(items) < 20 or not _is_recent(datetime.fromtimestamp(oldest, UTC)):
                break
    return jobs


def _wwr_job(item):
    """One We Work Remotely RSS <item> as a pipeline job, or None when it fails the board-level checks."""
    def text(tag):
        return (item.findtext(tag) or '').strip()
    try:
        posted = parsedate_to_datetime(text('pubDate'))
    except (TypeError, ValueError):
        return None
    if posted.tzinfo is None:  # "-0000" or no zone: naive, which _is_recent can't compare with an aware now
        posted = posted.replace(tzinfo=UTC)
    if not _is_recent(posted):
        return None
    if text('type') and 'full' not in text('type').lower():
        return None
    company, _, title = text('title').partition(': ')
    if not title:
        return None
    loc = ", ".join(v for v in (text('region'), text('country')) if v)
    if not _is_us_eligible(loc.lower()):
        return None
    if re.search(r'\bonly\b', text('region'), re.IGNORECASE) and not _WWR_US_REGION_RE.search(text('region')):
        return None
    desc = clean_html(html.unescape(text('description')))
    return {
        "title": html.unescape(title),
        "company": html.unescape(company),
        "location": f"Remote - {loc}" if loc else "Remote",
        "remote": True,
        "salary": None,
        "url": text('link') or text('guid'),
        "first_seen": posted.isoformat(),
        "description_ai": desc,
        "description_full": desc,
        "ats": "We Work Remotely",
    }


def fetch_wwr():
    """Every feed's eligible postings. The other feeds are still read when one fails; PartialFetch then says so."""
    jobs, seen, errors = [], set(), []
    for feed in WWR_FEEDS:
        try:
            _add_unseen(jobs, seen, _jobs_from(ET.fromstring(get_text(feed)).iter('item'), _wwr_job, "We Work Remotely"))
        except PartialFetch as e:  # most of the feed could not be read: keep what was
            _add_unseen(jobs, seen, e.jobs)
            errors.extend(e.errors)
        except Exception as e:
            errors.append(e)
    if errors:
        raise PartialFetch(jobs, errors)
    return jobs


def _hn_title(segments, body):
    """Pick the first role in the header (or body) that passes the title filter."""
    candidates = []
    for seg in segments[1:]:
        seg = re.sub(r'https?://\S+', '', seg)
        candidates += [r.strip() for r in re.split(r'[,;]', seg)]
    candidates += [m.group(1) for m in _HN_ROLE_RE.finditer(body)]
    for role in candidates:
        if role and len(role) <= _HN_MAX_TITLE_LEN and is_valid_title(role):
            return role
    return None


# "Acme is hiring: Frontend Engineers, ..." or "Acme (YC W24) - remote" in a post's first header segment
_HN_COMPANY_TAIL_RE = re.compile(r'\s+(?:is|are)\s+hiring\b.*$|\s*:\s.*$', re.IGNORECASE)


def _hn_company(segment):
    """The company name from a post's first header segment: links, markdown emphasis and an "is hiring: roles"
    tail are left out, so reposts dedupe by company and companies.exclude_* rules can match it."""
    company = re.sub(r'\(?https?://\S+\)?', '', segment)
    company = _HN_COMPANY_TAIL_RE.sub('', company.strip(' *_#'))
    return company.strip(' *_#-–(')


def _hn_location(header, segments):
    """Return a location label if the header says remote (eligible) or local metro."""
    header_lower = header.lower()
    if is_local_metro(header_lower):
        return next((s for s in segments if is_local_metro(s.lower())), _LOCAL_DISPLAY_NAME)
    if 'remote' in header_lower and not _HN_NO_REMOTE_RE.search(header_lower):
        names_foreign = FOREIGN_RE.search(header_lower) or _HN_EXTRA_FOREIGN_RE.search(header_lower)
        if not names_foreign or _HN_US_RE.search(header) or _US_ELIGIBLE_RE.search(header_lower):
            return next((s for s in segments if 'remote' in s.lower()), "Remote")[:_HN_MAX_TITLE_LEN]
    return None


_hn_last_run = {"empty_reason": ""}


def hn_empty_reason():
    """Why the last fetch_hn_whos_hiring call found nothing to filter, or "" when it had recent comments."""
    return _hn_last_run["empty_reason"]


def _hn_job(comment):
    """One recent "Who is hiring?" comment as a pipeline job, or None when its header doesn't describe a full-time,
    eligible role with a target title."""
    text = comment['text']
    body = clean_html(html.unescape(text))
    header = clean_html(html.unescape(text.split('<p>', 1)[0])).strip()
    segments = [s.strip() for s in header.split('|') if s.strip()]
    if len(segments) < 2:
        return None
    header_lower = header.lower()
    if _HN_NON_FULLTIME_RE.search(header_lower) and not _HN_FULLTIME_RE.search(header_lower):
        return None
    location = _hn_location(header, segments)
    title = _hn_title(segments, body) if location else None
    if not title:
        return None
    return {
        "title": title,
        "company": _hn_company(segments[0]),
        "location": location,
        "remote": 'remote' in location.lower(),
        "salary": parse_usd_salary(header),
        "url": f"https://news.ycombinator.com/item?id={comment['id']}",
        "first_seen": _parse_date(comment['created_at']).isoformat(),
        "description_ai": body,
        "description_full": body,
        "ats": "HN Who's Hiring",
    }


def fetch_hn_whos_hiring():
    _hn_last_run["empty_reason"] = ""
    hits = get_json(HN_SEARCH_URL).get('hits', [])
    thread = next((h for h in hits if h.get('title', '').lower().startswith('ask hn: who is hiring')), None)
    if not thread or not _is_recent(_parse_date(thread.get('created_at')), HN_THREAD_MAX_AGE_DAYS):
        _hn_last_run["empty_reason"] = f"no hiring thread from the last {HN_THREAD_MAX_AGE_DAYS} days"
        return []

    comments = get_json(HN_ITEM_URL.format(thread['objectID']), timeout=60).get('children') or []
    recent = [c for c in comments if c.get('text') and _is_recent(_parse_date(c.get('created_at')))]
    if not recent:
        _hn_last_run["empty_reason"] = f"no comments in this month's thread from the last {LOOKBACK_DAYS} days"
    return _jobs_from(recent, _hn_job, "HN Who's Hiring")


def enabled_boards():
    """(stats key, display name, fetch function) for each board turned on in sources.*_enabled."""
    boards = []
    if _SOURCES_CFG["remoteok_enabled"]:
        boards.append(("remoteok", "Remote OK", fetch_remoteok))
    if _SOURCES_CFG["jobicy_enabled"]:
        boards.append(("jobicy", "Jobicy", fetch_jobicy))
    if _SOURCES_CFG["himalayas_enabled"]:
        boards.append(("himalayas", "Himalayas", fetch_himalayas))
    if _SOURCES_CFG["wwr_enabled"]:
        boards.append(("wwr", "We Work Remotely", fetch_wwr))
    if _SOURCES_CFG["hn_enabled"]:
        boards.append(("hn", "HN Who's Hiring", fetch_hn_whos_hiring))
    return boards


def fetch_board_jobs(stats=None):
    """All board postings that pass the filters. Per-board counts (or the error) go into stats."""
    all_jobs = []
    for key, name, fn in enabled_boards():
        try:
            jobs = fn()
            reason = hn_empty_reason() if key == "hn" and not jobs else ""
            print(f"  {name}: {len(jobs)} postings passed filters" + (f" ({reason})" if reason else ""))
            all_jobs.extend(jobs)
            if stats is not None:
                stats[key] = {"kept": len(jobs)}
        except PartialFetch as e:
            kept = f" part way, {len(e.jobs)} postings kept" if e.jobs else ""
            for error in e.errors:
                log_failure(log, f"{name}: fetch failed{kept}", error)
            all_jobs.extend(e.jobs)
            if stats is not None:
                stats[key] = {"kept": len(e.jobs), "error": str(e)[:120]}
        except Exception as e:
            log_failure(log, f"{name}: fetch failed", e)
            if stats is not None:
                stats[key] = {"kept": 0, "error": str(e)[:120]}
    return all_jobs


if __name__ == "__main__":
    setup_logging()
    for j in fetch_board_jobs():
        print(f"[{j['ats']}] {j['company']} | {j['title']} | {j['location']} | {j['salary']} | {j['url']}")
