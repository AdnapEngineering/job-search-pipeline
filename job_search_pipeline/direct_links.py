"""Re-point job-board links (Glassdoor by default) at the employer's own posting before a role is synced.

Glassdoor never hands out the employer's link: its apply button is a Glassdoor redirect, and Easy Apply
listings have no outside link at all. So the role is looked up on the company's public Greenhouse, Lever
or Ashby board instead. Boards come from direct links the pipeline has already seen for that company
(the GitHub feed and ATS rows), then from slugs guessed from its name and website. A role matches when
its title, or the heading line of its JD, equals a posting's title.

When a board is found but holds no such role, the job keeps its board link and gets a note, since a
listing missing from the employer's own board is often stale or not a real opening. The same goes for a
posting in another country: it is noted, never linked.

Before the AI review, the same lookup records the location the employer's own posting gives
(`employer_location`), without swapping the link: job boards sometimes mislabel it (Glassdoor has shown an
Israel-only role as "Illinois, USA"), and the JD text alone may never name the country.
"""
import functools
import logging
import re
import urllib.parse

from job_search_pipeline.core.blocklist import company_key, load_blocklist
from job_search_pipeline.core.config import CFG, get_path, load_json
from job_search_pipeline.core.http import get_json, log_failure
from job_search_pipeline.core.types import due_for_review
from job_search_pipeline.core.urls import normalize_url, parse_url
from job_search_pipeline.sources.filter import is_abroad

log = logging.getLogger("job_search_pipeline.direct_links")

RESOLVE_HOSTS = tuple(h.lower() for h in CFG["url_normalization"]["resolve_direct_hosts"])
ATS_NAMES = {"greenhouse": "Greenhouse", "lever": "Lever", "lever_eu": "Lever", "ashby": "Ashby"}
_GUESSED_ATS = ("greenhouse", "lever", "ashby")  # Lever's EU boards are read only when a link names one

_NON_ALNUM_RE = re.compile(r'[^a-z0-9]+')
_LEGAL_SUFFIX_RE = re.compile(r'[,\s]+(?:inc|llc|ltd|corp|corporation|co|company|plc|gmbh|lp)\.?$', re.IGNORECASE)
# Glassdoor titles often carry a location or remote tag the employer's title lacks
_TITLE_TAG_RE = re.compile(r'\s*[\(\[][^)\]]*(?:remote|hybrid|onsite|on-site|us|usa)[^)\]]*[\)\]]\s*$', re.IGNORECASE)
_TITLE_TAIL_RE = re.compile(r'\s+[-–—|]\s+(?:remote|hybrid|us|usa|united states)\b.*$', re.IGNORECASE)


def norm_title(title):
    """A title as compared across boards: no case, punctuation or trailing remote/location tag, "Sr." spelled out."""
    t = _TITLE_TAIL_RE.sub('', _TITLE_TAG_RE.sub('', title or ''))
    t = re.sub(r'\bsr\b\.?', 'senior', t.lower()).replace('&', 'and')
    return _NON_ALNUM_RE.sub(' ', t).strip()


def needs_resolving(url):
    return bool(url) and any(h in url.lower() for h in RESOLVE_HOSTS)


def board_from_url(url):
    """(ats, slug) for a Greenhouse, Lever or Ashby posting URL, else None."""
    parsed = parse_url(url)
    host, parts = parsed.netloc.lower(), [p for p in parsed.path.split('/') if p]
    if 'greenhouse.io' in host:
        board = urllib.parse.parse_qs(parsed.query).get('for', [None])[0]
        if board:
            return ('greenhouse', board.lower())
        if parts and parts[0] not in ('embed', 'v1'):
            return ('greenhouse', parts[0].lower())
    elif host.endswith('lever.co') and parts:
        return ('lever_eu' if host.endswith('.eu.lever.co') else 'lever', parts[0].lower())
    elif host.endswith('ashbyhq.com') and parts:
        return ('ashby', parts[0].lower())
    return None


def known_boards(jobs, urls=()):
    """company key -> boards seen in direct links, from saved jobs (with their company names)."""
    boards = {}
    for job in jobs:
        board = board_from_url(job.get('url'))
        if board:
            boards.setdefault(company_key(job.get('company')), []).append(board)
    for url in urls:  # blocklisted links carry no company name, only the board slug
        board = board_from_url(url)
        if board:
            boards.setdefault(company_key(board[1]), []).append(board)
    return boards


def slug_guesses(company, site=None):
    """[(slug, trusted)] a company's board is likely to use. Trusted slugs (its full name squashed, its
    website's domain label; Glassdoor gives the website) are taken to be its own board, so a board there
    without the role earns a note. Its first word, alone or with inc/hq, is only good for an exact match."""
    name = (company or '').strip()
    bare = _LEGAL_SUFFIX_RE.sub('', name)
    words = [w for w in _NON_ALNUM_RE.split(bare.lower()) if w]
    guesses = [(_NON_ALNUM_RE.sub('', bare.lower()), True), ('-'.join(words), True),
               (_NON_ALNUM_RE.sub('', name.lower()), True)]
    if site:
        host = urllib.parse.urlparse(site if '//' in site else f'//{site}').netloc.lower()
        guesses.append((host.removeprefix('www.').split('.')[0], True))
    if words:
        guesses += [(words[0], False), (words[0] + 'inc', False), (words[0] + 'hq', False)]
    out = {}
    for slug, trusted in guesses:
        if slug and len(slug) > 1:
            out[slug] = out.get(slug, False) or trusted
    return list(out.items())


def _board_reply(url):
    """The parsed reply of a board API, or None when there is no such board or it can't be read."""
    try:
        return get_json(url, timeout=15)
    except (OSError, ValueError):
        return None


def _with_workplace(places, workplace):
    """'Israel; Tel Aviv (remote)' from location names and a workplace type, '' when there are no names."""
    names = list(dict.fromkeys(str(p).strip() for p in places if p and str(p).strip()))
    if not names:
        return ''
    workplace = str(workplace or '').strip().lower().replace('_', '-')
    return '; '.join(names) + (f' ({workplace})' if workplace in ('remote', 'hybrid', 'onsite', 'on-site') else '')


def greenhouse_location(j):
    loc = j.get('location')
    return _with_workplace([loc.get('name') if isinstance(loc, dict) else None], None)


def lever_location(j):
    cats = j.get('categories') if isinstance(j.get('categories'), dict) else {}
    places = cats.get('allLocations') or [cats.get('location')]
    return _with_workplace(places if isinstance(places, list) else [places], j.get('workplaceType'))


def ashby_location(j):
    places = [j.get('location')] + [s.get('location') for s in j.get('secondaryLocations') or [] if isinstance(s, dict)]
    workplace = j.get('workplaceType') or ('remote' if j.get('isRemote') is True else None)
    return _with_workplace(places, workplace)


def fetch_board(ats, slug):
    """[(title, url, location)] on one public board, or None when the board does not exist or can't be read."""
    q = urllib.parse.quote(slug)
    if ats == 'greenhouse':
        data = _board_reply(f'https://boards-api.greenhouse.io/v1/boards/{q}/jobs')
        jobs = data.get('jobs') if isinstance(data, dict) else None
        return None if jobs is None else [(j.get('title', ''), j.get('absolute_url', ''), greenhouse_location(j))
                                          for j in jobs if isinstance(j, dict)]
    if ats in ('lever', 'lever_eu'):
        host = 'api.eu.lever.co' if ats == 'lever_eu' else 'api.lever.co'
        data = _board_reply(f'https://{host}/v0/postings/{q}?mode=json')
        return None if not isinstance(data, list) else [(j.get('text', ''), j.get('hostedUrl', ''), lever_location(j))
                                                         for j in data if isinstance(j, dict)]
    if ats == 'ashby':
        data = _board_reply(f'https://api.ashbyhq.com/posting-api/job-board/{q}')
        jobs = data.get('jobs') if isinstance(data, dict) else None
        return None if jobs is None else [(j.get('title', ''), j.get('jobUrl', ''), ashby_location(j))
                                          for j in jobs if isinstance(j, dict)]
    return None


def _jd_heading(job):
    for line in (job.get('description_full') or job.get('description_ai') or '').splitlines():
        line = line.strip().strip('*#_ ').strip()
        if line:
            return line if len(line) <= 120 else ''
    return ''


def job_titles(job):
    """The normalized titles an employer may have posted the job under: its own, and its JD's heading line."""
    return {t for t in (norm_title(job.get('title')), norm_title(_jd_heading(job))) if t}


def _match(job, postings):
    """(url, location) of the one posting whose title equals the job's title (or its JD heading), else None.
    Postings are (title, url) or (title, url, location) tuples."""
    wanted = job_titles(job)
    found = {}
    for title, url, *rest in postings:
        if url and norm_title(title) in wanted:
            found[url] = rest[0] if rest else ''
    return next(iter(found.items())) if len(found) == 1 else None


def match_posting(job, postings):
    """The one posting URL whose title equals the job's title (or its JD heading), else None."""
    hit = _match(job, postings)
    return hit[0] if hit else None


class Resolver:
    """Looks roles up on employer boards, reading each board once per run."""

    def __init__(self, boards=None, fetch=fetch_board):
        self.boards = boards or {}
        self.fetch = fetch
        self._cache = {}

    def board(self, ats, slug):
        """The postings on one board, read once per run; None when there is no such board."""
        if (ats, slug) not in self._cache:
            self._cache[(ats, slug)] = self.fetch(ats, slug)
        return self._cache[(ats, slug)]

    def candidates(self, job):
        """[((ats, slug), trusted)]: boards already seen for the company first, then guessed slugs."""
        out = {board: True for board in self.boards.get(company_key(job.get('company')), [])}
        for slug, trusted in slug_guesses(job.get('company'), job.get('company_site')):
            for ats in _GUESSED_ATS:
                out[(ats, slug)] = out.get((ats, slug), False) or trusted
        return list(out.items())

    def lookup(self, job):
        """(direct url, None, location) on a match, (None, note, '') when the company's own board lacks
        the role, else (None, None, '')."""
        found = []
        for (ats, slug), trusted in self.candidates(job):
            postings = self.board(ats, slug)
            if postings is None:
                continue
            hit = _match(job, postings)
            if hit:
                return hit[0], None, hit[1]
            if trusted:
                found.append(ATS_NAMES[ats])
        if found:
            boards = '/'.join(dict.fromkeys(found))
            return None, f"No posting with this title on the company's {boards} board; check it is still open.", ''
        return None, None, ''

    def resolve(self, job):
        """(direct url, None) on a match, (None, note) when the company's own board lacks the role or has it
        only in another country, else (None, None)."""
        url, note, location = self.lookup(job)
        if url and is_abroad(location):
            return None, f"The company's own posting with this title is in {location}; check the role is open here."
        return url, note


def _enriched_jobs():
    enriched = load_json(get_path('enriched_jobs'), default=[])
    return enriched if isinstance(enriched, list) else []


@functools.cache
def run_resolver():
    """One resolver per run, so the AI-review location lookup and the link swap read each board once."""
    return Resolver(known_boards(_enriched_jobs(), load_blocklist()))


def with_enriched(jobs, enriched=None):
    """[(job, probe)]. Match entries carry no JD or company website, so the probe adds those from the enriched jobs
    by URL."""
    if not jobs:
        return []
    enriched = _enriched_jobs() if enriched is None else enriched
    by_url = {normalize_url(j.get('url') or ''): j for j in enriched if isinstance(j, dict) and j.get('url')}
    return [(job, {**by_url.get(normalize_url(job.get('url') or ''), {}), **job}) for job in jobs]


def _probes(jobs, enriched):
    """with_enriched for the roles whose links are on a resolve_direct_hosts board."""
    return with_enriched([j for j in jobs if needs_resolving(j.get('url'))], enriched)


def annotate_employer_locations(jobs, min_score, resolver=None, enriched=None):
    """Set `employer_location` on job-board roles due a review at min_score whose employer posting is found
    (links are left as they are); returns how many. Run before the AI review so it grades logistics
    against the employer's own location rather than only the job board's label."""
    pairs = _probes([j for j in jobs if due_for_review(j, min_score)], enriched)
    if pairs and resolver is None:
        resolver = run_resolver()
    found = 0
    for job, probe in pairs:
        try:
            _url, _note, location = resolver.lookup(probe)
        except Exception as e:  # a lookup failure must never block the review
            log_failure(log, f"[direct links] {job.get('company')}", e)
            continue
        if location:
            job['employer_location'] = location
            found += 1
    return found


def resolve_direct_links(jobs, min_score, resolver=None, enriched=None):
    """Swap job-board links for the employer's posting on roles at or above min_score; returns how many."""
    pairs = _probes([j for j in jobs if j.get('score', 0) >= min_score], enriched)
    if pairs and resolver is None:
        resolver = run_resolver()
    swapped = 0
    for job, probe in pairs:
        try:
            url, note = resolver.resolve(probe)
        except Exception as e:  # a lookup failure must never block the sync
            log_failure(log, f"[direct links] {job.get('company')}", e)
            continue
        if url:
            job['board_url'], job['url'] = job['url'], url
            swapped += 1
            print(f"[direct links] {job.get('company')} - {job.get('title')}: {url}")
        elif note:
            job['direct_link_note'] = note
            print(f"[direct links] {job.get('company')} - {job.get('title')}: {note}")
    return swapped
