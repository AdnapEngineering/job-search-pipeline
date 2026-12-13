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
    posted: str | None  # ISO date the employer published it
    company_site: str
    # Stage 2: the description (see core/descriptions.py)
    description_full: str
    description_ai: str  # the requirements part, or the whole text when it is short
    jd_status: str
    jd_detail: str
    stack_detected: list[str]
    # Stage 3: the keyword score, and the keys the role is known by
    score: int
    category: str
    reason: str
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
