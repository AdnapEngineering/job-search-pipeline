"""Persistent dedup state shared by every pipeline stage.

- URL blocklist: canonical URLs already synced to Notion, exported (Obsidian / .txt), or dismissed.
- Role blocklist: normalized `company|title` keys, so reposts of the same role
  on another board or under a new URL are also skipped.
- Applied companies: companies already applied to, so a new role there is tagged (not dropped).
- Delivery ledger: roles written to some of this run's outputs but not yet all of them. Each output skips what
  it already wrote, and a role is blocklisted once every active output has it (see record_delivered).
"""
import os
import re
from collections.abc import Iterable

from job_search_pipeline.core.config import CFG, atomic_write_json, get_path, load_state
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.places import US_CITIES, US_STATES
from job_search_pipeline.core.types import AlsoOpen, Job
from job_search_pipeline.core.urls import normalize_url, normalize_url_list

BLOCKLIST_PATH = get_path("blocklist")
ROLE_BLOCKLIST_PATH = get_path("role_blocklist")
DELIVERED_PATH = os.path.join(os.path.dirname(BLOCKLIST_PATH), "delivered.json")
# Most roles from one company output per run (0 = no limit); see select_new_matches
MAX_ROLES_PER_RUN = int(CFG["companies"]["max_roles_per_run"] or 0)

_COMPANY_SUFFIX_RE = re.compile(r'(technologies|technology|corporation|software|corp|inc|llc|labs|group|hq|ai)$')
_COMPANY_PAREN_RE = re.compile(r'^(.*?)\s*\(([^)]+)\)\s*$')
# "Beacons (YC W24)", "Acme (US)", "Globex (formerly Initech)": a note in brackets, not a shorter name for the company
_COMPANY_NOTE_RE = re.compile(
    r'(?:yc|y combinator)\b.*|(?:formerly|previously|fka|via|an?|part of|acquired by|nasdaq|nyse)\b.*|series [a-z]\b.*'
    r'|remote|hybrid|us|usa|u\.s\.a?\.?|united states|stealth', re.IGNORECASE)
_TITLE_NOISE_RE = re.compile(r'\b(remote|hybrid|united states|usa|us|anywhere)\b|\bonly\b')
_TITLE_BRACKETS_RE = re.compile(r'\(([^)]*)\)|\[([^\]]*)\]')
# Words that make a bracketed part of a title a note on place, arrangement or job type. Boards add and drop those
# freely, while anything else in brackets ("Growth", "L3", "TypeScript") can be what tells two openings apart.
# Phrases come before the state codes and words they start with: "in-office" before "in".
_BRACKET_NOTE_WORD_RE = re.compile(
    r"\b(?:on[- ]?site|in[- ]?office|in[- ]person|contract[- ]to[- ](?:hire|perm(?:anent)?)|"
    + "|".join(re.escape(p) for p in sorted((*US_CITIES, *US_STATES, *US_STATES.values()), key=len, reverse=True))
    + r"|remote(?:ly)?|hybrid|eligible|friendly|first|fully|100%|based|preferred"
    r"|united states|usa|us|america|anywhere|nationwide|multiple|various|locations?|opportunity|position|role|only|within|from|and|the"
    r"|full-?\s?time|part-?\s?time|permanent|contract(?:or)?|temporary|employee|w2|c2c|1099"
    r"|all genders|[mfwdxh](?:/[mfwdxh])+|eastern|central|mountain|pacific|est|cst|mst|pst|et|ct|mt|pt|time|zones?)(?!\w)")
_CITY_STATE_RE = re.compile(r"[a-z .'-]+,\s*(?:" + "|".join((*US_STATES, *US_STATES.values())) + r")(?:,?\s*(?:usa?|united states))?")
_REQUISITION_RE = re.compile(r'[\s#]*(?:(?:req\w*|job|id|jr|r|no|number)[\s#:.-]*){0,3}\d{4,}')
_SENIOR_ABBREV_RE = re.compile(r'\bsr\b\.?')
_NON_ALNUM_RE = re.compile(r'[^a-z0-9]')
_COMPANY_ALIASES = {
    k.lower(): v.lower()
    for k, v in (CFG["companies"]["company_aliases"] or {}).items()
}


def canon_company(squashed: str) -> str:
    """Suffix-stripped, alias-resolved form of an already-squashed company name."""
    c = squashed
    while c and _COMPANY_SUFFIX_RE.search(c) and len(c) > 6:
        c = _COMPANY_SUFFIX_RE.sub('', c)
    return _COMPANY_ALIASES.get(c, c)


def _bracket_text(m: re.Match) -> str:
    """What a bracketed part of a lower-cased title contributes to its key: nothing for a note on place, arrangement,
    job type or requisition number, else its text."""
    text = (m.group(1) or m.group(2) or '').strip()
    if _CITY_STATE_RE.fullmatch(text) or _REQUISITION_RE.fullmatch(text):
        return ' '
    return f' {text} ' if re.search(r'\w', _BRACKET_NOTE_WORD_RE.sub(' ', text)) else ' '


def role_key(company: str | None, title: str | None) -> str:
    """Normalized company|title key so reposts across job boards match the same role ('' if either is blank)."""
    company = company or ''
    paren = _COMPANY_PAREN_RE.match(company)
    if paren and paren.group(1) and _COMPANY_NOTE_RE.fullmatch(paren.group(2).strip()):
        company = paren.group(1)
    elif paren:
        company = min(paren.group(1), paren.group(2), key=len) if paren.group(1) else paren.group(2)
    c = canon_company(_NON_ALNUM_RE.sub('', company.lower().replace('&', 'and')))
    t = (title or '').lower().replace('&', 'and')
    t = _SENIOR_ABBREV_RE.sub('senior', _TITLE_BRACKETS_RE.sub(_bracket_text, t))
    t = _NON_ALNUM_RE.sub('', _TITLE_NOISE_RE.sub(' ', t))
    return f"{c}|{t}" if c and t else ""


def load_blocklist() -> set[str]:
    raw = load_state(BLOCKLIST_PATH, [])
    return {normalize_url(u) for u in raw if u}


def append_to_blocklist(new_urls: list[str]) -> None:
    """Atomically append new URLs to the blocklist, deduplicating via normalize_url_list."""
    if not new_urls:
        return
    with state_lock():
        clean = normalize_url_list(load_state(BLOCKLIST_PATH, []) + list(new_urls))
        atomic_write_json(BLOCKLIST_PATH, clean, indent=4)
    print(f"Updated blocklist with {len(new_urls)} new URLs. Total: {len(clean)}")


def remove_from_blocklist(urls: Iterable[str]) -> int:
    """Take URLs out of the blocklist (compared canonically); returns how many entries were removed."""
    drop = {normalize_url(u) for u in urls if u}
    with state_lock():
        stored = load_state(BLOCKLIST_PATH, [])
        kept = [u for u in stored if normalize_url(u) not in drop]
        if len(kept) != len(stored):
            atomic_write_json(BLOCKLIST_PATH, kept, indent=4)
    return len(stored) - len(kept)


def remove_from_role_blocklist(keys: Iterable[str]) -> int:
    """Take role keys out of the role blocklist (stored keys compared in canonical form); returns how many."""
    drop = {k for k in keys if k}
    with state_lock():
        stored = load_state(ROLE_BLOCKLIST_PATH, [])
        kept = [k for k in stored if k not in drop and _canonical_role_key(k) not in drop]
        if len(kept) != len(stored):
            atomic_write_json(ROLE_BLOCKLIST_PATH, kept, indent=4)
    return len(stored) - len(kept)


def _canonical_role_key(k: str) -> str:
    c, sep, t = k.partition("|")
    return f"{canon_company(c)}|{t}" if sep and not k.startswith("jd:") else k


def load_role_blocklist() -> set[str]:
    """Stored role keys, re-canonicalized so alias/suffix rule changes apply to old entries."""
    return {_canonical_role_key(k) for k in load_state(ROLE_BLOCKLIST_PATH, [])}


def append_to_role_blocklist(keys: Iterable[str]) -> None:
    keys = {k for k in keys if k}
    if not keys:
        return
    with state_lock():
        merged = sorted(load_role_blocklist() | keys)
        atomic_write_json(ROLE_BLOCKLIST_PATH, merged, indent=4)
    print(f"Updated role blocklist with {len(keys)} key(s). Total: {len(merged)}")


def job_keys(job: Job) -> set[str]:
    """Every key a role is known by: company|title, its JD-text key, and those of merged duplicates."""
    keys = {role_key(job.get("company"), job.get("title")), job.get("jd_key") or "", *(job.get("dup_keys") or [])}
    return keys - {""}


def company_key(company: str | None) -> str:
    """The canonical company part of role_key ('' when blank), so a brand's roles group however it is written."""
    return role_key(company, "x").partition("|")[0]


def display_company(company: str | None) -> str:
    """A company's name as the outputs show it. One written all in lower case (an ATS board's slug: "zetaglobal") is
    capitalized; any other keeps its own capitals ("CoreWeave", "onX", "AECOM")."""
    name = (company or "").strip() or "Unknown"
    if name != name.lower():
        return name
    return re.sub(r"(?<=['\u2019])S\b", "s", name.title())  # "Mcdonald's", not "Mcdonald'S"


def select_new_matches(jobs: list[Job], min_score: int, verbose: bool = True,
                       max_per_company: int | None = None, sink: str | None = None) -> list[Job]:
    """Jobs scoring >= min_score that are not blocklisted, keeping only the first of any same-role reposts.
    Jobs whose AI review failed (review_failed) are held back so they are reviewed before they are output.
    With `sink` (an output's name), roles that output already wrote while another output has yet to are
    skipped too.

    With max_per_company (default companies.max_roles_per_run; 0 = no limit), only that many of one company's
    roles are kept, the highest scored. The rest ride along on the company's top kept job as `also_open` (a
    copy of that job is returned; the input is not changed), so outputs name them and record_exported
    blocklists them with it instead of letting them through one per run."""
    blocked_urls = load_blocklist()
    blocked_roles = load_role_blocklist()
    if sink:
        written_urls, written_keys = delivered_to(sink)
        blocked_urls |= written_urls
        blocked_roles |= written_keys
    selected = []
    for job in jobs:
        if job.get("score", 0) < min_score or not job.get("url") or job.get("review_failed"):
            continue
        if normalize_url(job["url"]) in blocked_urls:
            continue
        keys = job_keys(job)
        if keys & blocked_roles:
            if verbose:
                print(f"Skipping repost of a synced/removed role: {job.get('company')} - {job.get('title')}")
            continue
        blocked_roles |= keys
        selected.append(job)
    cap = MAX_ROLES_PER_RUN if max_per_company is None else max_per_company
    return _cap_per_company(selected, cap, verbose) if cap > 0 else selected


def _cap_per_company(jobs: list[Job], cap: int, verbose: bool) -> list[Job]:
    """`jobs` (order kept) with at most `cap` per company; the rest become `also_open` on the company's top job."""
    by_company: dict[str, list[Job]] = {}
    for job in jobs:
        key = company_key(job.get("company"))
        if key:
            by_company.setdefault(key, []).append(job)
    held: set[int] = set()
    extras_for: dict[int, list[AlsoOpen]] = {}
    for roles in by_company.values():
        if len(roles) <= cap:
            continue
        ranked = sorted(roles, key=lambda j: j.get("score", 0), reverse=True)  # stable: ties keep their order
        extras = ranked[cap:]
        held |= {id(j) for j in extras}
        extras_for[id(ranked[0])] = [{"title": j.get("title") or "Unknown Role", "score": j.get("score", 0),
                                      "url": j["url"], "keys": sorted(job_keys(j))} for j in extras]
        if verbose:
            print(f"Holding back {len(extras)} more role(s) at {ranked[0].get('company')} "
                  f"(companies.max_roles_per_run = {cap}); they are listed on the kept one.")
    return [{**job, "also_open": extras_for[id(job)]} if id(job) in extras_for else job
            for job in jobs if id(job) not in held]


def also_open_text(job: Job) -> str:
    """'Also open at this company: Title (92%); ...' for a job carrying held-back roles, else ''."""
    extras = job.get("also_open") or []
    if not extras:
        return ""
    return "Also open at this company: " + "; ".join(f"{e['title']} ({e['score']}%)" for e in extras)


def _blocklist_entries(jobs: list[Job]) -> tuple[list[str], list[str]]:
    """(URLs, role keys) that blocklist `jobs`, including the roles riding on them as `also_open`."""
    extras = [e for j in jobs for e in j.get("also_open") or []]
    urls = ([j["url"] for j in jobs] + [j["board_url"] for j in jobs if j.get("board_url")]
            + [e["url"] for e in extras])
    keys = [k for j in jobs for k in job_keys(j)] + [k for e in extras for k in e["keys"]]
    return urls, keys


def _blocklist(urls: list[str], keys: list[str]) -> None:
    with state_lock():  # both files in one hold, so another writer never sees one updated without the other
        append_to_blocklist(urls)
        append_to_role_blocklist(keys)


def record_exported(jobs: list[Job]) -> None:
    """Blocklist the URLs and role keys of jobs written to Notion or an export, so they are not output again.
    Roles held back by companies.max_roles_per_run (`also_open`) are blocklisted with the job they ride on."""
    if jobs:
        _blocklist(*_blocklist_entries(jobs))


def check_state_files(*also: str) -> None:
    """Raise DamagedStateFile now if a list that keeps handled roles away, or one of `also` (other saved lists this
    run uses), can't be read, before a run spends time."""
    for path in (BLOCKLIST_PATH, ROLE_BLOCKLIST_PATH, DELIVERED_PATH, APPLIED_COMPANIES_PATH, *also):
        load_state(path, None)


def load_delivered() -> dict:
    """{canonical URL: {"sinks": outputs that wrote it, "urls": [...], "keys": [...]}} for roles still waiting
    on another output."""
    raw = load_state(DELIVERED_PATH, {})
    return raw if isinstance(raw, dict) else {}


def delivered_to(sink: str) -> tuple[set[str], set[str]]:
    """(canonical URLs, role keys) of roles `sink` already wrote that are not blocklisted yet."""
    urls: set[str] = set()
    keys: set[str] = set()
    for entry in load_delivered().values():
        if isinstance(entry, dict) and sink in (entry.get("sinks") or []):
            urls.update(normalize_url(u) for u in entry.get("urls") or [] if u)
            keys.update(entry.get("keys") or [])
    return urls, keys


def record_delivered(jobs: list[Job], sink: str, active_sinks: Iterable[str] = ()) -> None:
    """Note that output `sink` wrote `jobs`, then blocklist every role that each active output now has.

    Until then the role stays in the ledger, so a later run retries it only on the outputs that missed it
    (Notion down, a rejected page) and the others don't write it again. `active_sinks` is the outputs
    that are set up, also one this run skips; a role written by outputs since turned off is settled by the ones still on."""
    active = set(active_sinks) | {sink}
    with state_lock():
        ledger = load_delivered()
        if len(active) == 1 and not ledger:
            record_exported(jobs)  # the common case: one output, nothing waiting
            return
        for job in jobs:
            urls, keys = _blocklist_entries([job])
            entry = ledger.setdefault(normalize_url(job["url"]), {"sinks": [], "urls": [], "keys": []})
            entry["sinks"] = sorted({*entry.get("sinks", []), sink})
            entry["urls"] = sorted({*entry.get("urls", []), *urls})
            entry["keys"] = sorted({*entry.get("keys", []), *keys} - {""})
        done = [url for url, entry in ledger.items()
                if isinstance(entry, dict) and active <= set(entry.get("sinks") or [])]
        if done:
            _blocklist([u for url in done for u in ledger[url].get("urls") or []],
                       [k for url in done for k in ledger[url].get("keys") or []])
            for url in done:
                del ledger[url]
        atomic_write_json(DELIVERED_PATH, ledger, indent=1)


APPLIED_COMPANIES_PATH = get_path("applied_companies")
APPLIED_NOTE = "[Applied at this company before]"
# A company key shorter than this only matches whole words: "north" must not match "northwind"
_PREFIX_MIN = 6
# ...and one shorter than this only matches exactly: "go" must not match "Go Daddy"
_WORD_PREFIX_MIN = 3
_WORD_BREAK_RE = re.compile(r"[\W_]+")
_APOSTROPHE_RE = re.compile(r"['’]")


def _rekeyed(stored: dict[str, str]) -> dict[str, str]:
    """The stored applied list keyed afresh from its names, so changes to how a name becomes a key apply to old entries."""
    return {company_key(name) or key: name for key, name in stored.items()}


def load_applied_companies() -> dict[str, str]:
    """{company key: name} for companies already applied to: companies.applied_companies plus those
    recorded from the Notion database's Applied checkbox (see record_applied_companies)."""
    stored = load_state(APPLIED_COMPANIES_PATH, {})
    applied = dict(stored) if isinstance(stored, dict) else {}
    applied = _rekeyed(applied)
    for name in CFG["companies"].get("applied_companies") or []:
        if key := company_key(name):
            applied.setdefault(key, name)
    return applied


def record_applied_companies(names: Iterable[str]) -> int:
    """Add companies to the stored applied list, which outlives the database rows they were read from.
    Returns how many were new."""
    with state_lock():
        stored = load_state(APPLIED_COMPANIES_PATH, {})
        stored = dict(stored) if isinstance(stored, dict) else {}
        stored = _rekeyed(stored)
        new = {k: n for n in names if (k := company_key(n)) and k not in stored}
        if new:
            atomic_write_json(APPLIED_COMPANIES_PATH, {**stored, **new}, indent=1)
    return len(new)


def forget_applied_companies(names: Iterable[str]) -> int:
    """Remove companies from the stored applied list (not from companies.applied_companies in config.json)."""
    drop = {company_key(n) for n in names} - {""}
    with state_lock():
        stored = load_state(APPLIED_COMPANIES_PATH, {})
        stored = dict(stored) if isinstance(stored, dict) else {}
        stored = _rekeyed(stored)
        kept = {k: v for k, v in stored.items() if k not in drop}
        if len(kept) != len(stored):
            atomic_write_json(APPLIED_COMPANIES_PATH, kept, indent=1)
    return len(stored) - len(kept)


def _leading_word_keys(company: str | None) -> set[str]:
    """Company keys of the name cut short after each word but the last: "Hooli UXR" -> {"hooli"}."""
    words = _WORD_BREAK_RE.split(_APOSTROPHE_RE.sub("", company or "").strip())
    return {company_key(" ".join(words[:n])) for n in range(1, len(words))} - {""}


def company_match(company: str | None, known: dict[str, str]) -> tuple[str, str]:
    """(key, level) of the company in `known` ({company key: name}) that `company` is, or ("", "").

    "exact" means the same company key. "possible" means one name starts with the other, so it can be a different
    employer: by prefix once the shorter key has _PREFIX_MIN characters ("vandelaynetwork" for "vandelay"), and by
    whole words below that ("Hooli UXR" for "Hooli", never "Northwind" for "North"). The longest one wins."""
    key = company_key(company)
    if not key:
        return "", ""
    if key in known:
        return key, "exact"
    leading = _leading_word_keys(company)
    possible = []
    for other, name in known.items():
        short, long_ = sorted((key, other), key=len)
        if len(short) < _WORD_PREFIX_MIN or not long_.startswith(short):
            continue
        if len(short) >= _PREFIX_MIN or short in (leading if short == other else _leading_word_keys(name)):
            possible.append(other)
    return (max(possible, key=len), "possible") if possible else ("", "")


def applied_company(job: Job, applied: dict[str, str]) -> str:
    """The name of an applied-to company `job` belongs or may belong to (see company_match), or ''."""
    key, _ = company_match(job.get("company"), applied)
    return applied[key] if key else ""


def applied_note(job: Job) -> str:
    """The tag for a job carrying `applied_company`, naming that company when it is only a possible match."""
    name = job.get("applied_company")
    if not name:
        return ""
    same = company_key(job.get("company")) == company_key(name)
    return APPLIED_NOTE if same else f"{APPLIED_NOTE} (possible match: {name})"


def tag_applied(jobs: list[Job]) -> list[Job]:
    """`jobs` with `applied_company` set on copies of those at a company already applied to. Every output calls this, so
    each shows applied_note whichever of them the person uses."""
    applied = load_applied_companies()
    tagged: list[Job] = []
    for job in jobs:
        if name := applied_company(job, applied):
            job = {**job, "applied_company": name}
            print(f"Already applied at {name}: {job.get('company')} - {job.get('title')} is tagged {applied_note(job)}")
        tagged.append(job)
    return tagged


def is_blocked(job: Job, blocked_urls: set[str], blocked_roles: set[str]) -> bool:
    """True when the job's canonical URL or any of its role keys is already blocklisted."""
    if normalize_url(job.get("url", "")) in blocked_urls:
        return True
    return bool(job_keys(job) & blocked_roles)

