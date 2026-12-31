# Files

[← README](../README.md)

```
job-search-pipeline/
├── job_search_pipeline/      the code (run with `uv run job-search`)
│   ├── pipeline.py           run(): the five stages in order, and the CLI flags
│   ├── sources/              Stage 1: where postings come from
│   ├── scrape.py             Stage 2: full job descriptions
│   ├── evaluate.py           Stage 3: applies the rules, scores and merges copies
│   ├── rules/                Stage 3: the rules, by what they read
│   ├── review.py             Stage 4: plans and runs the AI review
│   ├── ai/                   Stage 4: prompts and grading, CLIs, budget, cache
│   ├── direct_links.py       employer ATS lookup: location before review, link before output
│   ├── open_check.py         asks whether each match is still open, before the AI review
│   ├── careers_check.py      company careers-page lookup before output
│   ├── outputs/              Stage 5: where matches go
│   ├── core/                 shared by every stage: config, defaults, .env, URLs, blocklist
│   └── commands/             setup, --check, --explain, --calibrate, --init-config, dismiss / applied, watch, sources
├── workflows/                Antigravity multi-agent workflow scripts
├── tests/
├── docs/                     the rest of the documentation, and README images
├── run_job_search.sh         cron wrapper
├── AGENTS.md                 setup and contribution notes for AI coding agents (CLAUDE.md imports it)
├── config.example.json       every setting, with defaults; copy to config.json to start
├── candidate_profile.example.md
├── pyproject.toml            package metadata, dependency ranges, ruff and mypy settings
└── uv.lock                   the exact dependency versions `uv sync`, cron and CI install
```

Your own files sit next to these, ignored by git: `config.json`, `candidate_profile.md`, `.env` and `data/` (run data, the cron log and the latest summary).

**At the repository root**

| File | Purpose |
| :--- | :--- |
| [`run_job_search.sh`](../run_job_search.sh) | Shell wrapper that runs `uv sync --locked` when uv is installed and then `.venv`'s Python when present, with its own concurrency lock around `uv sync` and the log (`flock`, or a `mkdir` lock on macOS; the pipeline also takes its run lock in `core/locks.py`); appends each run to `data/cron_job_search.log`, trimmed to its newest half past 5 MB. |
| [`AGENTS.md`](../AGENTS.md) | Instructions for AI coding agents: setting up a person's search step by step (setup flags, drafting and confirming `candidate_profile.md`, the first run) and the checks to run before changing code. [`CLAUDE.md`](../CLAUDE.md) imports it for Claude Code. |
| [`config.example.json`](../config.example.json) | Tracked template for the career-agnostic configuration (sources, locations, pay, titles, skills, LLM rubric). |
| `config.json` | Your own copy of the template, ignored by git; this is the file the pipeline reads and the one you edit. |
| `config.draft.json` | Written by `--init-config` for you to review, ignored by git; the pipeline never reads it. |
| `data/reviewed_postings.json` | Copy of every posting the AI review graded, kept after it ages out of `enriched_jobs.json` so `--calibrate` can replay it; follows the review cache, capped by `llm_review.posting_archive_max`. |
| `data/github_feed_cache.json` | The GitHub feed rows that passed Stage 1 and its ATS index, tagged with the feed snapshot and a hash of the config; reused until either changes, so only the first run after the daily refresh downloads the full feed. Delete it to force a full pull. |
| `data/applied_companies.json` | Companies read from ticked `Applied` rows in the Notion database or marked with `job-search applied`, kept after the rows are deleted, so a later role at one of them is tagged in Notion and the digest. Delete it to forget them. |
| `data/notion_pending.json` | Roles whose Notion page was sent but never confirmed (timeout, dropped connection or 5xx). The next run looks each one up by `Link` before creating a page; entries are dropped once settled or after 7 days. |
| `data/text_export_pending.json` | Roles a run was about to append to the `.txt` export, there only if it stopped before recording them, so the next run does not write them twice. |
| `data/watchlist.json` | Companies added with `job-search watch`, and when each of their open roles was first seen. |
| `data/source_history.json` | One entry per fetching run (the last 90): each source's rows, rows kept, blocks and cooldowns, and the open matches, matches at the score bar and APPLY verdicts it brought. `job-search sources` reports on it. |
| `data/synced_roles.jsonl` | Every role sent to Notion, Obsidian or the text file, one per line, with what was known about it then: scores, grades, posting date, source and text. `job-search outcomes` reads it. |
| `data/not_a_match.json` | The roles you turned down in Notion, in Obsidian or with `job-search dismiss`, with their Match % and your reason. `job-search outcomes` reads it. |
| `data/tracker_stages.json` | The furthest interview stage each row of your application tracker has been seen at. |
| `data/digest_matches.json` | The match store (`paths.digest_store`): every open match of the last `html_digest.keep_days` days with when it was first and last seen, so the digest and the push notification know what is new. Kept even with the HTML page off. |
| `data/throttle_state.json` | When LinkedIn, Glassdoor, ZipRecruiter or Google Jobs last blocked the pipeline and when its cooldown ends (`sources.block_cooldown_hours`); delete it to query a cooling site again on the next run. |
| `config.calibrated.json` | Written by `--auto-calibrate` after replay verification against cached AI reviews, ignored by git; copy to `config.json` or pass `--auto-calibrate --apply`, which keeps the previous version in `config.json.bak` and stops if the rules were edited meanwhile. |
| [`workflows/`](../workflows) | Antigravity `run_workflow` scripts (`auto_calibrate_workflow.py` for parallel specialist rule tuning and `tiered_review_workflow.py` for two-stage agent fleet review). |
| [`candidate_profile.example.md`](../candidate_profile.example.md) | Tracked template for the candidate profile. |
| `candidate_profile.md` | Your own copy of the template, ignored by git; read by `review.py` during Stage 4 rubric grading. |
| [`pyproject.toml`](../pyproject.toml) | Package metadata, the runtime dependency ranges and the `dev` group (ruff, mypy), the optional `job-search` command, and ruff and mypy settings. |
| [`uv.lock`](../uv.lock) | The exact versions of every dependency, written by `uv lock`; `uv sync`, `run_job_search.sh` and CI install from it. |
| [`tests/`](../tests) | Unit and regression tests, run against the generic `tests/fixtures/search_config.json`. |
| [`docs/`](../docs) | These pages, starting with [Setup](setup.md), and the README's image (`digest.png` is rendered from made-up data). |

**In [`job_search_pipeline/`](../job_search_pipeline)**, in run order, then the shared helpers and the other commands

| File | Purpose |
| :--- | :--- |
| [`__main__.py`](../job_search_pipeline/__main__.py) | Entry point for `job-search` and `python3 -m job_search_pipeline`: runs `setup` and `--check` before importing the pipeline (so a bad config regex or missing dependency gets a message, not a traceback), loads the env files, then runs `pipeline.py`. |
| [`pipeline.py`](../job_search_pipeline/pipeline.py) | End-to-end orchestrator and CLI flags, source-health monitor, pre-LLM blocklist filter, and notifier. |
| [`sources/filter.py`](../job_search_pipeline/sources/filter.py) | Stage 1 async downloader for the GitHub ATS chunk feed, the location/title/salary filters, and orchestrator for the other sources. |
| [`sources/linkedin_indeed.py`](../job_search_pipeline/sources/linkedin_indeed.py) | Stage 1 LinkedIn, Indeed & Glassdoor scraper (`python-jobspy`): LinkedIn job-page cache and per-run page cap, 429 detection, cooldowns after a block, optional proxy, and remote evidence checks. |
| [`sources/watchlist.py`](../job_search_pipeline/sources/watchlist.py) | Stage 1 connector for the companies on the watchlist: every open role on their Ashby, Greenhouse or Lever board, and the roles a Workday career site's search finds for your search terms. |
| [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) | Stage 1 connector for Remote OK, Jobicy, Himalayas, We Work Remotely, and Hacker News "Who is hiring?". |
| [`scrape.py`](../job_search_pipeline/scrape.py) | Stage 2 async JD enricher supporting Ashby, Lever, Greenhouse, BambooHR, Workday CXS, Workable, and HTML fallback. |
| [`evaluate.py`](../job_search_pipeline/evaluate.py) | Stage 3: puts each posting through the rules in order, drops or scores it, records why it was dropped, and merges copies of a role. |
| [`rules/location.py`](../job_search_pipeline/rules/location.py) | Stage 3 location rules: remote, onsite, hybrid, state and time zone wording, and foreign places. |
| [`rules/experience.py`](../job_search_pipeline/rules/experience.py) | Stage 3 years-of-experience rules. |
| [`rules/skills.py`](../job_search_pipeline/rules/skills.py) | The configured skills and terms, and whether a posting requires them, offers them as one of several, or waives them. |
| [`rules/requirements.py`](../job_search_pipeline/rules/requirements.py) | Stage 3 clearance, language, specialty and adjacent-role rules, and the order the hard rejects are checked in. |
| [`rules/scoring.py`](../job_search_pipeline/rules/scoring.py) | The Stage 3 keyword score and the priority signals. |
| [`rules/wording.py`](../job_search_pipeline/rules/wording.py) | Whether an ask is soft ("nice to have") or sits under a nice-to-have heading; the other rules use it. |
| [`review.py`](../job_search_pipeline/review.py) | Stage 4: decides which matches need an AI review, runs triage and full reviews in parallel within the budget, and applies the results. |
| [`ai/grading.py`](../job_search_pipeline/ai/grading.py) | The AI review's prompts and rubric, quote verification, and the Match % and verdict worked out from the model's grades. |
| [`ai/cli.py`](../job_search_pipeline/ai/cli.py) | Finds and runs the reviewer's CLI (agy, Claude Code or Codex) and reads its reply and token usage. |
| [`ai/budget.py`](../job_search_pipeline/ai/budget.py) | The AI review's spending caps, prices and spending record (`data/llm_spend.json`). |
| [`ai/cache.py`](../job_search_pipeline/ai/cache.py) | The cache of reviews already paid for, reuse of a review for a repost, and the archive of reviewed postings. |
| [`direct_links.py`](../job_search_pipeline/direct_links.py) | Before the AI review, reads the location the employer's own Greenhouse, Lever or Ashby posting gives for job-board roles (Glassdoor by default), since boards can mislabel it; before output, swaps those links for the employer's posting, unless that posting is in another country. |
| [`open_check.py`](../job_search_pipeline/open_check.py) | Before the AI review, asks each match's ATS or page whether the posting is still open, and drops the closed ones. |
| [`careers_check.py`](../job_search_pipeline/careers_check.py) | Before output, looks up roles whose link isn't a known applicant tracking system or the company's own site on the company's careers page, and notes whether they are listed there. |
| [`outputs/notion.py`](../job_search_pipeline/outputs/notion.py) | Stage 5 Notion database syncer (records synced roles in the blocklists, and looks up unconfirmed pages before creating them again) and Callout dashboard logger. |
| [`outputs/obsidian.py`](../job_search_pipeline/outputs/obsidian.py) | Stage 5 Obsidian alternative to Notion: one note per new match with Notion-like Properties, plus a run-summary note; records written roles in the blocklists. |
| [`outputs/html_digest.py`](../job_search_pipeline/outputs/html_digest.py) | Stage 5 self-contained HTML page of matches (`data/digest.html`), with a store that keeps earlier runs' matches for `keep_days` and folds reposts into the earlier card. |
| [`outputs/markdown.py`](../job_search_pipeline/outputs/markdown.py) | The Markdown summary of a run (`--md-output`; the cron wrapper writes it to `data/latest_job_summary.md`), and the one-line AI-skip reason the Notion and Obsidian summaries share. |
| [`outputs/text_export.py`](../job_search_pipeline/outputs/text_export.py) | Stage 5 plain-text alternative to Notion: appends new qualified matches to a `.txt` log and records them in the blocklists. |
| [`core/config.py`](../job_search_pipeline/core/config.py) | Central loader for `config.json` (laid over `core/defaults.py`), path resolution (relative `paths` entries resolve from the repository root), shared JSON read/atomic-write helpers, and regex compilation helpers. |
| [`core/defaults.py`](../job_search_pipeline/core/defaults.py) | The built-in default of every setting, which `config.json` is laid over, and `PERSONAL_KEYS`, the career-specific settings whose template value is a placeholder. |
| [`core/env.py`](../job_search_pipeline/core/env.py) | Reads `$JOB_SEARCH_ENV_FILE` and `.env` into the environment. |
| [`core/urls.py`](../job_search_pipeline/core/urls.py) | Canonical URL normalizer (strips tracking parameters, redundant `gh_jid`, and fragments). |
| [`core/pay.py`](../job_search_pipeline/core/pay.py) | Reads pay bands and works out the Match % cap for pay under `min_salary`, for Stages 3 and 4. |
| [`core/places.py`](../job_search_pipeline/core/places.py) | US state names and abbreviations, and large US cities, for the rules that read locations. |
| [`core/blocklist.py`](../job_search_pipeline/core/blocklist.py) | Shared dedup state: `company\|title` role keys plus the URL and role blocklists used by every stage, and the delivery ledger (`data/delivered.json`) of roles written to some outputs but not yet all of them. |
| [`core/types.py`](../job_search_pipeline/core/types.py) | The fields of a posting (`Job`), by the stage that adds them. |
| [`core/posting_age.py`](../job_search_pipeline/core/posting_age.py) | When the employer posted a role and how long it has been open, kept apart from the day it was found. |
| [`core/descriptions.py`](../job_search_pipeline/core/descriptions.py) | Whether a posting's description was fetched (`jd_status`: ok, expired or failed, with the reason in `jd_detail`), also for rows saved with the older text markers. |
| [`core/http.py`](../job_search_pipeline/core/http.py) | Plain GETs of job-board APIs and feeds, the headers every fetcher sends, `public_socket` (keeps posting links, and their redirects, off the local network), and `log_failure` (a network error is one line, anything else keeps its traceback). |
| [`core/log.py`](../job_search_pipeline/core/log.py) | Sets up `logging` to stderr for diagnostics; a command's own output is printed to stdout. |
| [`core/errors.py`](../job_search_pipeline/core/errors.py) | The errors for a damaged saved state file, which ends a command with a message, and for an output that could not be written, which the run reports. |
| [`core/locks.py`](../job_search_pipeline/core/locks.py) | File locks for every way the pipeline is started: a run lock, so a second run (cron, `uv run job-search`, a side script) exits quietly while one is going, and a state lock around each write to the blocklists, applied companies, the match store, `data/notion_pending.json` and `config.json`'s `summary_block_id`. Both live next to the blocklist (`data/.pipeline_run.lock`, `data/.state.lock`). |
| [`core/source_history.py`](../job_search_pipeline/core/source_history.py) | The per-run source history (`data/source_history.json`): each fetching run's rows, blocks and matches per source, and the report `job-search sources` prints. |
| [`core/synced_roles.py`](../job_search_pipeline/core/synced_roles.py) | The record of every role an output took (`data/synced_roles.jsonl`). |
| [`core/passed_over.py`](../job_search_pipeline/core/passed_over.py) | The record of roles the person turned down (`data/not_a_match.json`). |
| [`tracker.py`](../job_search_pipeline/tracker.py) | Reads your application tracker in Notion, remembers interview stages and decides what became of each application. |
| [`commands/setup.py`](../job_search_pipeline/commands/setup.py) | Dependency-free first-run setup (`uv run job-search setup`): asks a few questions and confirms a summary, or takes the answers as flags (`--titles`, `--skills`, ..., `--dry-run`), and writes a starter `config.json`. `--add-titles`, `--add-skills` and `--add-nearby` extend an existing config, keeping every derived field in step. |
| [`commands/check.py`](../job_search_pipeline/commands/check.py) | Setup check (`--check`): dependencies, config typos and placeholders, profile, AI reviewer CLI, Notion database properties, Obsidian vault, outputs. |
| [`commands/notion_setup.py`](../job_search_pipeline/commands/notion_setup.py) | `job-search notion-setup`: creates the Notion database from the property names in `outputs/notion.py` and saves its ID; `--check` audits an existing one. |
| [`commands/explain.py`](../job_search_pipeline/commands/explain.py) | `--explain URL`: traces one posting through the Stage 1 filters, the Stage 3 rules and the score breakdown. |
| [`commands/calibrate.py`](../job_search_pipeline/commands/calibrate.py) | `--calibrate` and `--auto-calibrate`: replays the Stage 3 rules and keyword score over cached AI reviews, reports discrepancies, and optionally runs a 3-stage agent workflow (Mine → Propose → Replay & Verify) to tune `config.json`. |
| [`commands/init_config.py`](../job_search_pipeline/commands/init_config.py) | `--init-config`: drafts the career-specific settings from `candidate_profile.md` with the AI reviewer's CLI and validates them into `config.draft.json`. |
| [`commands/marks.py`](../job_search_pipeline/commands/marks.py) | `job-search dismiss` / `job-search applied` (and `--undo`): blocklist roles by URL and role keys, record applied companies, and save the choice in the digest's match store. |
| [`commands/watch.py`](../job_search_pipeline/commands/watch.py) | `job-search watch`: add, list and remove watched companies, finding the job board behind a link or careers page. |
| [`commands/sources.py`](../job_search_pipeline/commands/sources.py) | `job-search sources`: prints the per-source report from `core/source_history.py`. |
| [`commands/outcomes.py`](../job_search_pipeline/commands/outcomes.py) | `job-search outcomes`: matches applications to the roles that were sent and prints the report. |

---
