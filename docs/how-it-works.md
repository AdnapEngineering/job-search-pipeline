# How it works

[← README](../README.md)

```
┌────────────────────────────────────────────────────────────────────────────┐
│ 1. Fetch & filter (sources/: filter.py, linkedin_indeed.py, job_boards.py) │
│    • Streams gzipped ATS chunks (1M+ rows), Indeed, Glassdoor              │
│      (optional), Remote OK, Jobicy, Himalayas, We Work Remotely, and HN    │
│      Who's Hiring.                                                         │
│    • The ATS feed changes once a day, so its filtered result is cached     │
│      (data/github_feed_cache.json) and reused until a new snapshot or a    │
│      config change; later runs that day skip the download.                 │
│    • Applies fast pre-filters (recency, company/recruiter exclusions,      │
│      location/remote eligibility, title matching, salary floor).           │
│    • Re-points aggregator reposts (Indeed/Glassdoor) to the company's own  │
│      direct ATS URL and deduplicates against blocklist.json.               │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 2. Fetch job descriptions (scrape.py)                                      │
│    • Fetches each new posting's full description; ones that failed with    │
│      an error last time are tried again.                                   │
│    • Queries structured JSON APIs first (Ashby, Lever, Greenhouse,         │
│      BambooHR, Workday CXS, Workable) before HTML fallback.                │
│    • Reads at most 3 pages at once per site in the fallback, and waits     │
│      when a site answers HTTP 429.                                         │
│    • Detects closed/expired postings, separates requirements sections      │
│      from company boilerplate, and extracts matched skills.                │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 3. Rules and keyword scoring (evaluate.py)                                 │
│    • Runs 19 drop rules over the full description; the first that fails    │
│      is recorded (dropped_by_rule, --explain URL).                         │
│    • Screens JD body for hidden onsite/hybrid/foreign-residency rules,     │
│      and remote roles limited to other states/time zones.                  │
│    • Distinguishes hard requirements from "nice-to-have / preferred"       │
│      sections and multi-language alternatives ("Skill A or Skill B").      │
│    • Enforces YOE ceilings (ignoring degree-equivalency boilerplate).      │
│    • Computes a 0–100% keyword score and deduplicates by company|title.    │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 4. AI review (review.py)                                                   │
│    • Reuses cached reviews (also for reposts), records token/USD spend,    │
│      and stops at the configured per-run / per-day caps.                   │
│    • Optional two-pass fleet (triage_model): fast Pass-1 triage screens    │
│      out hard blockers before Pass-2 runs deep 12-point rubric grading.    │
│    • Drops already-blocklisted roles before spending LLM quota, and        │
│      matches whose posting has closed since it was found (open_check.py).  │
│    • Grades each match against candidate_profile.md on a 12-point rubric:  │
│      hard_reqs (0–4), core_work (0–3), evidence (0–3), level (0–2).        │
│    • Verifies verbatim evidence_quote against the JD to prevent            │
│      made-up evidence; Python computes the final Match % and verdict.      │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 5. Outputs and notifications (outputs/: notion.py, obsidian.py,            │
│    text_export.py, html_digest.py)                                         │
│    • Looks up matches whose link isn't a known ATS or the company's site   │
│      on the company's careers page, and notes what it finds.               │
│    • Rewrites data/digest.html, a self-contained page of matches.          │
│    • Syncs qualified matches (>= min_score) to a Notion database, writes   │
│      them as notes in an Obsidian vault, and/or appends them to a .txt log.│
│    • Appends output URLs and company|title keys to persistent blocklists.  │
│    • Updates the Notion Callout / Obsidian summary note, saves Markdown    │
│      summary, and sends a push notification led by roles new this run,     │
│      with source-health warnings.                                          │
└────────────────────────────────────────────────────────────────────────────┘
```

## How scores are calculated

A posting gets two scores. Stage 3 computes a **keyword score** from the JD text; Stage 4's AI review then replaces it with the final **Match %**, which is what `--min-score` and the outputs use. Default values are shown; every one is a setting in `config.json`.

| | Stage 3: keyword score (`evaluate.py`) | Stage 4: Match % (`review.py`) |
| :--- | :--- | :--- |
| **Start** | `base_score` (20) | `round(100 × (hard_reqs + core_work + evidence + level) / 12)`, graded 0–4, 0–3, 0–3, 0–2 (`llm_review.components`) |
| **Add** | Title credit: a `primary_role_groups` match (its `points`, 20) or a `strong_target_patterns` match (20); a generic title with your core stack scores 10, or 20 when the JD shows enough target work (`generic_body_signal_min`) |  |
| | `core_strengths`: 5 each (`core_strength_points`, or a skill's own weight in `core_strength_weights`), up to `core_strengths_cap` (40) |  |
| | `focus_keywords`: their weights, up to `domain_score_cap` (30); synonyms listed together in `focus_keyword_groups` count once, at the group's highest weight |  |
| **Subtract** | `soft_skill_penalty` (5) for each excluded skill listed as optional, up to `soft_skill_penalty_cap` (15); each `penalized_keywords` weight (not when the term is only offered beside an accepted skill, as in "React, Vue or Angular"); each matching `hard_ask_penalties` entry; `top_yoe_penalty` (10) when the JD asks `max_min_yoe`+ years | `pay_midpoint_penalty` (10) when the pay band's midpoint is under `min_salary` (unless its top reaches `pay_midpoint_max_cap`); an evidence grade of 3 without a verbatim quote from the JD counts as 2 |
| **Cap** | 100 | `blocker_cap` (30) when hard_reqs is 0 or logistics fail; `level_mismatch_cap` when level is 0; `core_work_caps` per core_work grade (default 30 at 0, 65 at 1); the pay-floor cap when the band tops out under `min_salary` (see [`compensation`](configuration.md)) |
| **Then** | ≥ `strong_floor` (75): Strong; ≥ `secondary_floor` (55): Secondary; below: dropped. Matches ≥ `--review-min-score` (55) go to the AI review, and so does any posting with enough [priority signals](configuration.md#priority-signals), even under the floor | ≥ `apply_min_score` (follows `min_sync_score`, 80): **APPLY**; ≥ `stretch_min_score` (50): **STRETCH**; below: **SKIP** (listed as filtered by AI review). APPLY is what gets synced at the default `--min-score`. Equal Match % sort by keyword score |

For example, a posting whose title matches a primary role group, that names 6 of your core strengths (5 points each) and one 15-point focus keyword, and that asks for `max_min_yoe`+ years scores 20 + 20 + 30 + 15 − 10 = **75** (Strong), so it goes to review. The reviewer grades hard_reqs 3, core_work 3, evidence 3 (with a verified quote) and level 2: 11/12 = **92%**, APPLY, synced. Had its pay midpoint been under your floor, it would be 82%: still APPLY. Had the reviewer graded hard_reqs 0, it would be capped at 30%: SKIP.

The reviewer reads the whole posting up to `llm_review.jd_chars` (30,000) characters. A longer one is cut to its opening (`jd_head_chars`) and its requirements section.

With `--no-llm-review` (or no AI reviewer installed), the keyword score is the Match %. Cached reviews are rescored from their stored grades on every run, so changing these settings never requires new reviews.
