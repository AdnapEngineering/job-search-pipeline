"""The shape of a posting as the stages pass it along (in memory and in data/*.json).

Every field is optional: each stage adds its own, and rows saved by older versions lack newer ones.
"""
from typing import TypedDict


class Salary(TypedDict, total=False):
    min: float
    max: float


class AlsoOpen(TypedDict):
    """A role held back by companies.max_roles_per_run, listed on the company's top kept job."""
    title: str
    score: int
    url: str
    keys: list[str]


class Job(TypedDict, total=False):
    # Stage 1: from the source
    title: str
    company: str
    location: str
    url: str
    remote: bool
    salary: Salary | None
    ats: str
    via: str  # "watchlist" for a role read from a watched company's own board
    first_seen: str  # ISO time the pipeline (or feed) first saw it
    posted: str | None  # ISO day the employer posted it; left out when no source says (see core/posting_age.py)
    company_site: str
    # Stage 2: the description (see core/descriptions.py)
    description_full: str
    description_ai: str  # the requirements part, or the whole text when it is short
    jd_status: str
    jd_detail: str
    jd_checked: str  # ISO time the posting was last read, here or by open_check.py
    stack_detected: list[str]
    # Stage 3: the keyword score, and the keys the role is known by
    score: int
    category: str
    reason: str
    priority: str  # "Growth: a/b testing, funnel, signup" for a role with enough priority_signals
    jd_key: str
    dup_keys: list[str]
    # Stage 4: the AI review
    verdict: str
    ai_reason: str
    blockers: list[str]
    third_party: bool
    keyword_score: int
    keyword_reason: str
    employer_location: str
    review_failed: bool
    review_deferred: bool
    # Stage 5: output
    new: bool
    board_url: str  # the job board's link, once `url` points at the employer's posting
    direct_link_note: str
    applied_company: str
    also_open: list[AlsoOpen]


def due_for_review(job: Job, min_score: int) -> bool:
    """True when a match goes to the AI review: it scores at least min_score, or has enough priority signals.
    Here, not in evaluate.py: review.py must load without compiling the config's patterns, so --check can report them."""
    return job.get("score", 0) >= min_score or bool(job.get("priority"))
