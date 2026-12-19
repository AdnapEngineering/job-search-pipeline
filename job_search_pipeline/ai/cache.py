"""Reviews already paid for (data/review_cache.json): which still apply, which cover a repost, and the archived postings."""
import hashlib

from job_search_pipeline.ai.grading import (
    PROMPT,
    VERDICTS,
    norm_quote,
    strip_html,
    triage_rules,
)
from job_search_pipeline.core.blocklist import role_key
from job_search_pipeline.core.config import (
    CFG,
    atomic_write_json,
    get_path,
    load_json,
)
from job_search_pipeline.core.descriptions import OK, description_of
from job_search_pipeline.core.pay import band_from_pair
from job_search_pipeline.core.urls import normalize_url

_LLM_CFG = CFG["llm_review"]

CACHE_PATH = get_path("review_cache")
ARCHIVE_PATH = get_path("reviewed_postings")
# A cached review is reused for a repost (new URL, same company and title) when the JD texts are this similar
REPOST_SIMILARITY = float(_LLM_CFG["repost_similarity"])
SIGNATURE_SIZE = 64
SHINGLE_WORDS = 5
MIN_JD_CHARS = 200  # a shorter description is never sent to the reviewer
REVIEW_VERSION = str(_LLM_CFG["review_version"])


def profile_hash(profile, model, provider):
    """Cache key for full reviews. The triage model is left out on purpose: a full review reads the same
    with or without triage in front of it, so turning triage on or off keeps every paid-for review."""
    cache_input = profile + "|" + model + "|" + PROMPT + "|" + REVIEW_VERSION
    if provider != "agy":
        cache_input += "|cli|" + provider
    return hashlib.sha256(cache_input.encode()).hexdigest()[:16]


def usable(hit, phash, triage_model=""):
    """True if a cache entry can stand in for a review now: same profile/prompt/model/provider, and for a
    Pass-1 triage skip, made by the triage model in use and still blocked by the current triage rules
    (turn triage off, change its model, or relax pay/third-party rules, and those postings get a fresh review)."""
    if not isinstance(hit, dict) or hit.get("profile") != phash:
        return False
    result = hit.get("result")
    if not isinstance(result, dict) or result.get("verdict") not in VERDICTS:
        return False
    if result.get("triaged_out"):
        if not (triage_model and hit.get("triage") == triage_model):
            return False
        parts = result.get("components")
        if isinstance(parts, dict) and "hard_reqs" in parts:
            raw_pay = result.get("pay")
            pay = band_from_pair(raw_pay[0], raw_pay[1]) if isinstance(raw_pay, (list, tuple)) and len(raw_pay) == 2 else None
            return bool(triage_rules(parts["hard_reqs"], parts.get("logistics_ok") is not False,
                                      pay, bool(result.get("third_party"))))
    return True


def _jd_hash(jd):
    norm = norm_quote(strip_html(jd or ""))
    return hashlib.sha256(norm.encode()).hexdigest()[:16] if norm else ""


def jd_signature(jd):
    """Bottom-k sketch of the JD's 5-word shingles: a few dozen numbers that estimate how much of two
    JDs' text is shared, so a repost with small edits still matches its earlier review."""
    words = norm_quote(strip_html(jd or "")).split()
    shingles = {" ".join(words[i:i + SHINGLE_WORDS]) for i in range(max(1, len(words) - SHINGLE_WORDS + 1))}
    # 52-bit hashes stay exact as JSON numbers
    hashes = {int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big") >> 12
              for s in shingles if s}
    return sorted(hashes)[:SIGNATURE_SIZE]


def signature_similarity(a, b):
    """Estimated Jaccard similarity (0-1) of the two JDs a and b were taken from."""
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    union = sorted(sa | sb)[:SIGNATURE_SIZE]
    return sum(1 for h in union if h in sa and h in sb) / len(union)


def find_repost(job, jd, cache, phash, triage_model=""):
    """Key of a current-profile cached review of the same posting under another URL, or None:
    the same JD text, or the same company|title with JD text at least REPOST_SIMILARITY alike."""
    own_key = url_key(job)
    h, role = _jd_hash(jd), role_key(job.get("company"), job.get("title"))
    sig = None
    for key, hit in cache.items():
        if key == own_key or not usable(hit, phash, triage_model) or not location_matches(hit, job):
            continue
        if h and hit.get("jd") == h:
            return key
        if role and hit.get("role") == role and hit.get("sig"):
            sig = sig if sig is not None else jd_signature(jd)
            if signature_similarity(sig, hit["sig"]) >= REPOST_SIMILARITY:
                return key
    return None


def url_key(job):
    return normalize_url(job.get("url", ""))


def jd_matches(hit, jd):
    """True unless both the cache entry and current input have reviewable JDs that no longer match."""
    if not jd or len(jd) < MIN_JD_CHARS or not hit.get("jd"):
        return True
    if hit["jd"] == _jd_hash(jd):
        return True
    return bool(hit.get("sig")) and signature_similarity(jd_signature(jd), hit["sig"]) >= REPOST_SIMILARITY


def location_matches(hit, job):
    """False when the job now carries an employer posting location its cached review was not graded with."""
    employer = job.get("employer_location") or ""
    return not employer or hit.get("employer_location", "") == employer


def cache_entry(phash, result, job, jd, triage_model=""):
    """The cache record for one review; a Pass-1 triage skip also records the triage model that made it."""
    entry = {"profile": phash, "result": result, "role": role_key(job.get("company"), job.get("title")),
             "jd": _jd_hash(jd), "sig": jd_signature(jd)}
    if result.get("triaged_out"):
        entry["triage"] = triage_model
    if job.get("employer_location"):
        entry["employer_location"] = job["employer_location"]
    return entry


def archive_postings(cache, enriched_path, archive_path=None, limit=None):
    """Keep a copy of each reviewed posting in data/reviewed_postings.json, keyed like the review cache.

    filtered/enriched_jobs.json only hold the last `sources.lookback_days` of postings, so without this a
    review outlives its posting text within days and `--calibrate` can no longer replay the rules on it.
    Entries follow the cache (a pruned review drops its posting) and the newest `limit` are kept
    (llm_review.posting_archive_max; 0 turns archiving off). Returns the number of postings archived.
    """
    archive_path = archive_path or ARCHIVE_PATH
    limit = int(_LLM_CFG.get("posting_archive_max", 1000)) if limit is None else limit
    if limit <= 0:
        return 0
    archive = load_json(archive_path, default={})
    archive = archive if isinstance(archive, dict) else {}
    before = dict(archive)
    for job in load_json(enriched_path, default=[]) or []:
        key = url_key(job) if isinstance(job, dict) else ""
        if key and key in cache and key not in archive and job.get("description_full") \
                and description_of(job).status == OK:
            archive[key] = {k: v for k, v in job.items() if k != "score"}
    archive = {k: v for k, v in archive.items() if k in cache and isinstance(v, dict)}
    if len(archive) > limit:
        newest = sorted(archive, key=lambda k: archive[k].get("first_seen") or "", reverse=True)[:limit]
        archive = {k: archive[k] for k in newest}
    if archive != before:
        atomic_write_json(archive_path, archive)
    return len(archive)


def save_cache(cache, phash, changed, triage_model=""):
    """Drop entries that can never be read again (another profile, prompt, model or provider, or a triage
    skip from a triage model no longer in use or that the current triage rules no longer block), and write the cache when anything changed."""
    stale = [key for key, hit in cache.items() if not usable(hit, phash, triage_model)]
    if not (changed or stale):
        return
    for key in stale:
        del cache[key]
    atomic_write_json(CACHE_PATH, cache, indent=1)
    if stale:
        print(f"[AI review] pruned {len(stale)} cached review(s) from an older profile or prompt.")


def load_cache(phash, triage_model):
    """(the review cache keyed by canonical URL, whether any key had to be changed)."""
    raw_cache = load_json(CACHE_PATH, default={})
    raw_cache = raw_cache if isinstance(raw_cache, dict) else {}
    cache, changed = {}, False
    for raw_key, hit in raw_cache.items():
        norm_key = normalize_url(raw_key) or raw_key
        if norm_key != raw_key:
            changed = True
        if norm_key not in cache or usable(hit, phash, triage_model):
            cache[norm_key] = hit
    return cache, changed
