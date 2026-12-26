"""Look for a role on the company's own careers page before it is written out, when its link doesn't settle it.

A link to a company's site or to a known applicant tracking system (`careers_check.trusted_hosts`: Greenhouse, Ashby,
BambooHR and so on) is the employer's own posting. Any other link, a job board's or an unknown site's, is checked:

1. The company's public Greenhouse, Lever or Ashby board (direct_links.py); a match there replaces the link.
2. Its careers page, reached from the website the job board or Workable gives, and the job lists that page links to.

A role is never dropped here. It gets a note ("Listed on ...", "Not found on ...", "Couldn't confirm ..."), shown in
Notion and Obsidian under Why It Matches. Many careers pages draw their list with JavaScript, so "not found" is said only when a
board or job list was read; a page that shows no role either way is "couldn't confirm".
"""
import asyncio
import json
import logging
import re
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urljoin

import aiohttp
from bs4 import BeautifulSoup

from job_search_pipeline.core.config import CFG
from job_search_pipeline.core.http import HTML_HEADERS, log_failure, public_socket
from job_search_pipeline.core.urls import (
    is_aggregator_url,
    is_web_url,
    normalize_url,
    parse_url,
)
from job_search_pipeline.direct_links import (
    ATS_NAMES,
    board_from_url,
    job_titles,
    match_posting,
    needs_resolving,
    norm_title,
    run_resolver,
    with_enriched,
)

log = logging.getLogger("job_search_pipeline.careers_check")

_CFG = CFG["careers_check"]
ENABLED = bool(_CFG["enabled"])
TRUSTED_HOSTS = tuple(h.lower() for h in _CFG["trusted_hosts"])

_TIMEOUT = aiohttp.ClientTimeout(total=12)
_ROLE_TIMEOUT = 60  # seconds for one role, however many pages its company has
_CONCURRENCY = 5
_MAX_BYTES = 3_000_000
_MAX_PAGES = 3  # careers pages read per company, and job lists they link to

_WORKABLE_HOST = 'apply.workable.com'
_WORKABLE_ACCOUNT_RE = re.compile(r'^/(?!(?:j|api|static|assets)(?:/|$))([^/]+)(?:/j/|/?$)')  # /{account}, /{account}/j/{id}
_CAREERS_RE = re.compile(r'\b(?:careers?|jobs?|join[ -]us|join[ -]our[ -]team|work[ -](?:with|for|at)[ -]us|hiring|'
                         r'open[ -](?:roles?|positions?))\b', re.IGNORECASE)
_OPENINGS_RE = re.compile(r'\b(?:(?:open|current|all|view|see|browse|explore|search)\b.{0,20}\b(?:jobs?|roles?|positions?|'
                          r'openings?|opportunities)|openings)\b', re.IGNORECASE)
_JOB_PATH_RE = re.compile(r'/(?:jobs?|positions?|openings?|postings?|roles?|vacanc(?:y|ies)|o)/[^/?#]{3,}', re.IGNORECASE)
_NOT_COMPANY_SITES = ('linkedin.com', 'facebook.com', 'twitter.com', 'x.com', 'instagram.com', 'youtube.com',
                      'tiktok.com', 'google.com', 'crunchbase.com', 'wikipedia.org', 'medium.com', 'github.com')
_SECOND_LEVEL = {'co', 'com', 'org', 'net', 'ac', 'gov'}  # "acme.co.uk" is named by "acme"


class Page(NamedTuple):
    url: str  # after redirects
    text: str


class Finding(NamedTuple):
    listed: bool
    note: str


def _host(url):
    return parse_url(url).netloc.lower().partition(':')[0]


def _on(host, domains):
    return any(host == d or host.endswith('.' + d) for d in domains)


def _squash(text):
    return re.sub(r'[^a-z0-9]', '', (text or '').lower())


def _site_name(host):
    """The name a host is registered under: 'acme' for careers.acme.com and www.acme.co.uk."""
    labels = host.split('.')
    if len(labels) > 2 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        labels.pop()
    return _squash(labels[-2]) if len(labels) > 1 else ''


def _on_company_site(job):
    """True for a link to the employer's own website, by the website the source gave or by the company's name."""
    host = _host(job.get('url'))
    site = job.get('company_site')
    if site and _site_name(host) == _site_name(_host(site if '//' in site else f'//{site}')) != '':
        return True
    name, company = _site_name(host), _squash(job.get('company'))
    return min(len(name), len(company)) >= 3 and (name.startswith(company) or company.startswith(name))


def needs_check(job):
    """True when the job's link isn't already the employer's own posting."""
    url = job.get('url')
    if not is_web_url(url):
        return False
    if is_aggregator_url(url):
        return True
    if _on(_host(url), TRUSTED_HOSTS) or 'gh_jid' in parse_qs(parse_url(url).query):  # gh_jid: a Greenhouse posting
        return False
    return not _on_company_site(job)


async def _read(session, url):
    """The Page at `url`, or None when it can't be read."""
    if not is_web_url(url):
        return None
    try:
        async with session.get(url, headers=HTML_HEADERS, timeout=_TIMEOUT) as r:
            if r.status != 200:
                return None
            body = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                body += chunk
                if len(body) >= _MAX_BYTES:
                    break
            return Page(str(r.url), body.decode('utf-8', errors='replace'))
    except (aiohttp.ClientError, OSError, ValueError):  # OSError covers timeouts and refused private addresses
        return None


def _links(page, soup):
    """[(absolute URL, its text)] for every link and embedded frame or script on a page."""
    out = []
    for tag, attr in (('a', 'href'), ('iframe', 'src'), ('script', 'src')):
        for el in soup.find_all(tag):
            try:
                url = urljoin(page.url, str(el.get(attr) or '').strip())
            except ValueError:
                continue
            if is_web_url(url):
                out.append((url, ' '.join(el.get_text(' ').split()) if tag == 'a' else ''))
    return out


def _shows_jobs(page, soup):
    """True when a page links to postings on its own site, so a role missing from it is really missing. A list drawn
    by JavaScript has none in the HTML."""
    return any(_host(url) == _host(page.url) and _JOB_PATH_RE.search(parse_url(url).path) for url, _ in _links(page, soup))


def _workable_account(url):
    """The company account in a Workable link, None for any other link and for /j/{id}, which leaves it out."""
    found = _WORKABLE_ACCOUNT_RE.match(parse_url(url).path) if _host(url) == _WORKABLE_HOST else None
    return found[1].lower() if found else None


def _careers_links(page, soup):
    """The careers pages a homepage links to: by their address, or only when none has one, by a short link text."""
    links = [(url, text) for url, text in _links(page, soup) if not _on(_host(url), _NOT_COMPANY_SITES)]
    by_address = [url for url, _ in links
                  if _CAREERS_RE.search(f'{_host(url)} {parse_url(url).path}'.replace('-', ' ').replace('_', ' '))]
    return by_address or [url for url, text in links if len(text) <= 30 and _CAREERS_RE.search(text)]


def _unique(urls, limit):
    return list({normalize_url(u): u for u in reversed(list(urls))}.values())[::-1][:limit]


class _Company:
    """What one company's website says about its openings."""

    def __init__(self, job, read, read_board):
        self.job, self.read, self.read_board = job, read, read_board
        self.titles = job_titles(job)
        self.account = None  # the job's own Workable account

    async def website(self):
        """(website, sure): the one the job's source gives, else the .com of its name, which may be another company's."""
        site = self.job.get('company_site') or ''
        if not site and _host(self.job['url']) == _WORKABLE_HOST:
            site = await self._workable_website() or ''
        if site:
            site = site if '//' in site else f'https://{site}'
            if is_web_url(site) and not is_aggregator_url(site) and not _on(_host(site), _NOT_COMPANY_SITES):
                return site, True
        name = _squash(self.job.get('company'))
        return (f'https://www.{name}.com', False) if name else (None, False)

    async def _workable_website(self):
        page = await self.read(self.job['url'])  # /j/{id} redirects to /{account}/j/{id}
        self.account = _workable_account(page.url) if page else None
        if not self.account:
            return None
        site = (await self._workable_api(f'accounts/{self.account}')).get('url')
        return site if isinstance(site, str) else None

    async def _workable_api(self, path):
        reply = await self.read(f'https://{_WORKABLE_HOST}/api/v1/{path}')
        try:
            data = json.loads(reply.text) if reply else None
        except ValueError:
            data = None
        return data if isinstance(data, dict) else {}

    async def _workable_postings(self, account):
        """[(title, url)] on a company's Workable board, or None when it can't be read."""
        jobs = (await self._workable_api(f'widget/accounts/{account}')).get('jobs')
        return [(j.get('title', ''), j.get('url', '')) for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else None

    async def careers_pages(self, site):
        """[(Page, its soup)]: the careers pages the homepage links to, else the usual addresses."""
        home = await self.read(site)
        if home is None:
            return []
        soup = BeautifulSoup(home.text, 'html.parser')
        for urls in (_unique(_careers_links(home, soup), _MAX_PAGES), [urljoin(home.url, p) for p in ('/careers', '/jobs')]):
            pages = [p for p in await asyncio.gather(*map(self.read, urls)) if p]
            if pages:
                return [(p, BeautifulSoup(p.text, 'html.parser')) for p in pages]
        return []

    def _is_this_posting(self, url):
        """True for a link to the job itself, or to the Workable account it is posted under."""
        if normalize_url(url) == normalize_url(self.job['url']):
            return True
        return bool(self.account and _workable_account(url) == self.account)

    def _shows_title(self, soup):
        return any(norm_title(text) in self.titles for text in soup.stripped_strings)

    async def look(self):
        """What the careers page says about the role."""
        site, sure = await self.website()
        pages = await self.careers_pages(site) if site else []
        if not pages:
            return Finding(False, "Couldn't find the company's careers page to confirm this role; check it before applying.")
        where = pages[0][0].url
        listed = Finding(True, f"Listed on the company's careers page ({where}).")
        links = [link for page, soup in pages for link in _links(page, soup)]
        if any(self._is_this_posting(url) for url, _ in links) or any(self._shows_title(soup) for _, soup in pages):
            return listed

        read = []  # the boards and job lists the careers page leads to that could be read
        for board in dict.fromkeys(filter(None, (board_from_url(url) for url, _ in links))):
            postings = await asyncio.to_thread(self.read_board, *board)
            if postings is None:
                continue
            if match_posting(self.job, postings):
                return listed
            read.append(ATS_NAMES[board[0]])
        for account in dict.fromkeys(filter(None, (_workable_account(url) for url, _ in links))):
            postings = await self._workable_postings(account)
            if postings is None:
                continue
            if match_posting(self.job, postings):
                return listed
            read.append('Workable')
        lists = _unique((url for url, text in links if not board_from_url(url) and _host(url) not in (_host(where), _WORKABLE_HOST)
                         and not _on(_host(url), _NOT_COMPANY_SITES)
                         and (_on(_host(url), TRUSTED_HOSTS) or _OPENINGS_RE.search(text))), _MAX_PAGES)
        for page in await asyncio.gather(*map(self.read, lists)):
            if page is None:
                continue
            soup = BeautifulSoup(page.text, 'html.parser')
            if self._shows_title(soup):
                return listed
            if _shows_jobs(page, soup):
                read.append(_host(page.url))
        if not sure:  # a site guessed from the name can confirm a role, but not cast doubt on one
            return Finding(False, "Couldn't find the company's careers page to confirm this role; check it before applying.")
        if read:
            return Finding(False, f"Not found on the company's careers page ({where}), which lists its jobs on "
                                  f"{' and '.join(dict.fromkeys(read))}; check it is still open before applying.")
        return Finding(False, f"Couldn't confirm this role on the company's careers page ({where}); check it before applying.")


async def _look_all(jobs, read_board, read=None):
    """The Finding for each job, or None where the lookup failed."""
    semaphore = asyncio.Semaphore(_CONCURRENCY)

    async def one(job, reader):
        async with semaphore:
            try:
                async with asyncio.timeout(_ROLE_TIMEOUT):
                    return await _Company(job, reader, read_board).look()
            except Exception as e:  # a lookup failure must never block the sync
                log_failure(log, f"[careers page] {job.get('company')}", e)
                return None

    if read is not None:
        return await asyncio.gather(*(one(job, read) for job in jobs))
    connector = aiohttp.TCPConnector(limit=20, limit_per_host=4, socket_factory=public_socket)
    async with aiohttp.ClientSession(connector=connector) as session:
        async def fetch(url: str) -> Any:
            return await _read(session, url)
        return await asyncio.gather(*(one(job, fetch) for job in jobs))


def check_careers_pages(jobs, min_score, resolver=None, enriched=None, read=None):
    """Note on each role at or above min_score with an unproven link whether the company's careers page lists it, or
    swap the link when its Greenhouse, Lever or Ashby board does. Returns (checked, confirmed)."""
    if not ENABLED:
        return 0, 0
    # A role resolve_direct_links already looked up has its note, or by now the employer's own link
    targets = [j for j in jobs if j.get('score', 0) >= min_score and not j.get('direct_link_note')]
    pairs = [(job, probe) for job, probe in with_enriched(targets, enriched) if needs_check(probe)]
    if pairs and resolver is None:
        resolver = run_resolver()
    confirmed, unsettled = 0, []
    for job, probe in pairs:
        url = note = None
        # Workable is the employer's own posting, so its link stays; Glassdoor's boards were just read
        if _host(job['url']) != _WORKABLE_HOST and not needs_resolving(job['url']):
            try:
                url, note = resolver.resolve(probe)
            except Exception as e:  # a lookup failure must never block the sync
                log_failure(log, f"[careers page] {job.get('company')}", e)
        if url:
            job['board_url'], job['url'] = job['url'], url
            confirmed += 1
            print(f"[careers page] {job.get('company')} - {job.get('title')}: {url}")
        elif note:
            job['direct_link_note'] = note
            print(f"[careers page] {job.get('company')} - {job.get('title')}: {note}")
        else:
            unsettled.append((job, probe))
    if unsettled:
        findings = asyncio.run(_look_all([probe for _, probe in unsettled], resolver.board, read))
        for (job, _), finding in zip(unsettled, findings, strict=True):
            if finding:
                job['direct_link_note'] = finding.note
                confirmed += finding.listed
                print(f"[careers page] {job.get('company')} - {job.get('title')}: {finding.note}")
    return len(pairs), confirmed
