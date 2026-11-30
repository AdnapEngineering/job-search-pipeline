
# Job Search Pipeline

Finds job postings that fit you and sends the best ones to Notion, Obsidian, a text file or a web page, with an optional phone notification.

Each run pulls about 1.3 million postings from some 27,000 companies' job boards (through [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator)), LinkedIn, Indeed, Glassdoor (optional), Remote OK, Jobicy, Himalayas, We Work Remotely and Hacker News's monthly "Who is hiring?" thread. It drops the ones that break your location, title, pay and experience rules, fetches the full description for the rest, scores them against your skills, and has an AI command-line tool (agy, Claude Code or Codex) grade the best of them against a profile you write.

> **Credit:** the ATS listings, come from Riley Dorrington's [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator) (MIT). It indexes 1M+ active postings from 20,000+ companies' Greenhouse, Lever, Ashby, Workday and other boards, refreshed daily by GitHub Actions and published to [job-board-data](https://github.com/Riley-Dorrington/job-board-data). If this pipeline helps you, give that project a star.

Your search settings live in `config.json`, which guided setup creates for you. An optional `candidate_profile.md` describes your background for AI review. Both files stay on your computer and are ignored by git. None of the Python code is tied to one career.

Every run also writes a page of matches you can open in a browser, with no account needed. This one uses made-up data:

![The HTML digest: stat tiles, search and filters, and match cards with Match %, AI verdict, reason, gap chips and badges](docs/digest.png)

---

## Quickstart

Get a first list in your browser without Notion, an AI account, or notifications. The guided setup is for **US-based searches**; other countries need [additional configuration](docs/configuration.md#location-rules).

1. Install Git and [uv](https://docs.astral.sh/uv/getting-started/installation/) for your system ([macOS](#macos), [Windows](#windows) or [Linux](#linux) below). uv downloads a suitable Python (3.13 or newer) for you, so you don't need to install Python yourself.
2. In a terminal, paste these commands, then answer the setup questions when prompted:

```bash
git clone https://github.com/AdnapEngineering/job-search-pipeline.git
cd job-search-pipeline
uv run python -m job_search_pipeline.commands.setup
```

Setup never replaces an existing config. Your answers are stored locally; searches send your job titles and search location to job sources.

**Using an AI coding agent?** Open the clone in Claude Code, Codex or another agent and ask it to set up your search. [`AGENTS.md`](AGENTS.md) walks it through the same steps: it runs setup with flags instead of prompts, runs your first search, then drafts `candidate_profile.md` from your resume for you to check.

3. When setup finishes, paste these commands:

```bash
uv run python -m job_search_pipeline --check
uv run python -m job_search_pipeline --no-notion --no-llm-review --no-notify
```

The check may warn that optional AI features are missing; that is fine for this first search. When the search finishes, open `data/digest.html` in your browser: `open data/digest.html` on macOS, `explorer.exe "$(wslpath -w data/digest.html)"` on Windows (WSL), `xdg-open data/digest.html` on Linux.

`uv run` installs the locked dependencies into `.venv` on first use and runs each command with that environment's Python. If you prefer, run `uv sync` once, then `source .venv/bin/activate` and use `python3` in place of `uv run python`.

#### macOS

1. Open **Terminal** (Cmd+Space, type "Terminal").
2. Install Apple's command-line developer tools, which include Git: run `xcode-select --install` and click **Install** in the dialog. Skip this if `git --version` already prints a version.
3. Install uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`, then close and reopen Terminal.

Use `uv run python` as shown above rather than the system `python3`: the one bundled with Apple's developer tools can be older than 3.13.

#### Windows

The pipeline and its scheduling scripts (`run_job_search.sh`, cron) are written for macOS and Linux, so on Windows run it inside **WSL** (Windows Subsystem for Linux):

1. Right-click Start, open **Terminal (Admin)** or **PowerShell (Admin)**, run `wsl --install`, and restart when it finishes. This installs Ubuntu.
2. Open **Ubuntu** from the Start menu and create a Linux username and password when asked.
3. In the Ubuntu window, install Git and uv, then close and reopen Ubuntu:

```bash
sudo apt update && sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Run every command in this README from the Ubuntu window. Clone into your Linux home folder (the default when Ubuntu opens), not under `/mnt/c/`, which is much slower. To open files from Windows, use `explorer.exe .` to show the current folder in File Explorer.

#### Linux

Install Git with your package manager (for example `sudo apt install git` on Debian or Ubuntu), then install uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`.

The starter looks for the exact title phrases you enter and scores jobs by matching your skills. Add title variations and several specific skills for better results. It searches remote roles, plus local roles if you enter a city; remote roles restricted to other states or time zones are not automatically excluded. Some default sources focus on software jobs, so coverage varies by career. Existing filters also reject jobs requiring security clearance or a foreign language by default. See [Configuration](docs/configuration.md) to adjust these rules or search outside the US.

---

## Contents

- [Quickstart](#quickstart)
- [How it works](#how-it-works) and [how scores are calculated](#how-scores-are-calculated)
- [Setup](#setup): [updating](#updating), [install options](#install-options), [your config and profile](#your-config-and-profile), [environment variables](#environment-variables), [checking the setup](#checking-the-setup)
- [Running it](#running-it): [a search](#running-a-search), [cron](#cron), [tests](#tests)

More in [`docs/`](docs):

- [Configuration](docs/configuration.md): `candidate_profile.md`, every `config.json` setting, location rules, the AI reviewer and its spending caps
- [Outputs](docs/outputs.md): Notion, Obsidian, a text file instead of Notion, and the HTML digest
- [Usage](docs/usage.md): every flag, tracing why a posting was dropped, and troubleshooting
- [Data sources](docs/data-sources.md): where postings and job descriptions come from
- [Files](docs/files.md): what each file in the repository does

---

## How it works

```
┌────────────────────────────────────────────────────────────────────────────┐
│ 1. Fetch & filter (sources/: filter.py, linkedin_indeed.py, job_boards.py) │
│    • Streams gzipped ATS chunks (~1.3M rows), LinkedIn, Indeed, Glassdoor  │
│      (optional), Remote OK, Jobicy, Himalayas, We Work Remotely, and HN    │
│      Who's Hiring.                                                         │
│    • The ATS feed changes once a day, so its filtered result is cached     │
│      (data/github_feed_cache.json) and reused until a new snapshot or a    │
│      config change; later runs that day skip the download.                 │
│    • Applies fast pre-filters (recency, company/recruiter exclusions,      │
│      location/remote eligibility, title matching, salary floor).           │
│    • Re-points aggregator reposts (LinkedIn/Indeed) to the company's own   │
│      direct ATS URL and deduplicates against blocklist.json.               │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 2. Fetch job descriptions (scrape.py)                                      │
│    • Fetches each new posting's full description; ones that failed with    │
│      an error last time are tried again.                                   │
│    • Queries structured JSON APIs first (Ashby, Lever, Greenhouse,         │
│      BambooHR, Workday CXS) before HTML fallback.                          │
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
│    • Drops roles already in Notion blocklists before spending LLM quota.   │
│    • Grades each match against candidate_profile.md on a 12-point rubric:  │
│      hard_reqs (0–4), core_work (0–3), evidence (0–3), level (0–2).        │
│    • Verifies verbatim evidence_quote against the JD to prevent            │
│      made-up evidence; Python computes the final Match % and verdict.      │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▼
┌────────────────────────────────────────────────────────────────────────────┐
│ 5. Outputs and notifications (outputs/: notion.py, obsidian.py,            │
│    text_export.py, html_digest.py)                                         │
│    • Rewrites data/digest.html, a self-contained page of matches.          │
│    • Syncs qualified matches (>= min_score) to a Notion database, writes   │
│      them as notes in an Obsidian vault, and/or appends them to a .txt log.│
│    • Appends output URLs and company|title keys to persistent blocklists.  │
│    • Updates the Notion Callout / Obsidian summary note, saves Markdown    │
│      summary, and sends a push notification with source-health warnings.   │
└────────────────────────────────────────────────────────────────────────────┘
```

### How scores are calculated

A posting gets two scores. Stage 3 computes a **keyword score** from the JD text; Stage 4's AI review then replaces it with the final **Match %**, which is what `--min-score` and the outputs use. Default values are shown; every one is a setting in `config.json`.

| | Stage 3: keyword score (`evaluate.py`) | Stage 4: Match % (`review.py`) |
| :--- | :--- | :--- |
| **Start** | `base_score` (20) | `round(100 × (hard_reqs + core_work + evidence + level) / 12)`, graded 0–4, 0–3, 0–3, 0–2 (`llm_review.components`) |
| **Add** | Title credit: a `primary_role_groups` match (its `points`, 20) or a `strong_target_patterns` match (20); a generic title with your core stack scores 10, or 20 when the JD shows enough target work (`generic_body_signal_min`) |  |
| | `core_strengths`: 5 each (`core_strength_points`, or a skill's own weight in `core_strength_weights`), up to `core_strengths_cap` (40) |  |
| | `focus_keywords`: their weights, up to `domain_score_cap` (30); synonyms listed together in `focus_keyword_groups` count once, at the group's highest weight |  |
| **Subtract** | `soft_skill_penalty` (5) for each excluded skill listed as optional, up to `soft_skill_penalty_cap` (15); each `penalized_keywords` weight (not when the term is only offered beside an accepted skill, as in "React, Vue or Angular"); each matching `hard_ask_penalties` entry; `top_yoe_penalty` (10) when the JD asks `max_min_yoe`+ years | `pay_midpoint_penalty` (10) when the pay band's midpoint is under `min_salary` (unless its top reaches `pay_midpoint_max_cap`); an evidence grade of 3 without a verbatim quote from the JD counts as 2 |
| **Cap** | 100 | `blocker_cap` (30) when hard_reqs is 0 or logistics fail; `level_mismatch_cap` when level is 0; `core_work_caps` per core_work grade (default 30 at 0, 65 at 1); the pay-floor cap when the band tops out under `min_salary` (see [`compensation`](docs/configuration.md)) |
| **Then** | ≥ `strong_floor` (75): Strong; ≥ `secondary_floor` (55): Secondary; below: dropped. Matches ≥ `--review-min-score` (55) go to the AI review | ≥ `apply_min_score` (follows `min_sync_score`, 80): **APPLY**; ≥ `stretch_min_score` (50): **STRETCH**; below: **SKIP** (listed as filtered by AI review). APPLY is what gets synced at the default `--min-score`. Equal Match % sort by keyword score |

For example, a posting whose title matches a primary role group, that names 6 of your core strengths (5 points each) and one 15-point focus keyword, and that asks for `max_min_yoe`+ years scores 20 + 20 + 30 + 15 − 10 = **75** (Strong), so it goes to review. The reviewer grades hard_reqs 3, core_work 3, evidence 3 (with a verified quote) and level 2: 11/12 = **92%**, APPLY, synced. Had its pay midpoint been under your floor, it would be 82%: still APPLY. Had the reviewer graded hard_reqs 0, it would be capped at 30%: SKIP.

With `--no-llm-review` (or no AI reviewer installed), the keyword score is the Match %. Cached reviews are rescored from their stored grades on every run, so changing these settings never requires new reviews.

---

## Setup

The [Quickstart](#quickstart) covers cloning, dependencies and your first config. This section covers the rest: updates, install options, secrets and the setup check ([Notion](docs/outputs.md#notion) has its own page). Python 3.13+ is required.

### Updating

```bash
git pull origin main
uv sync              # match .venv to the pulled uv.lock (run_job_search.sh also does this on each run)
```

Your settings live in `config.json` and your background in `candidate_profile.md`. Git ignores both, so pulling never touches them. New settings arrive in the tracked template `config.example.json`; after a pull, `git diff HEAD@{1} -- config.example.json` shows what was added so you can copy the keys you want into your own file. Any key you leave out keeps its built-in default.

### Install options

The Quickstart's `uv sync` is all a run needs ([install uv](https://docs.astral.sh/uv/getting-started/installation/) first). It installs the exact versions pinned in `uv.lock` into `.venv`, the same ones CI tests, plus ruff for development (`uv sync --no-dev` leaves it out) and a `job-search` command, same as `python3 -m job_search_pipeline`. `run_job_search.sh` uses `.venv`'s Python automatically when it exists, even from cron, and runs `uv sync --locked` first when uv is installed, so a pull that changes `uv.lock` reaches cron on its next run.

Without uv, install into a virtualenv with pip. This resolves the version ranges in `pyproject.toml` instead of the lockfile, so it can pick newer releases than CI has tested:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .              # runtime dependencies and the `job-search` command
pip install ruff==0.17.6      # for development (see Tests)
```

### Your config and profile

For a guided first config, run `uv run python -m job_search_pipeline.commands.setup` (or `python3 -m job_search_pipeline.commands.setup` inside an activated `.venv`). It creates a small `config.json` without requiring AI or editing JSON. It does not replace an existing config. To skip the questions (in a script, or for an AI agent), pass the answers as flags: `--titles`, `--skills` (at least 3), and optionally `--city`, `--nearby`, `--min-salary` and `--max-years`; add `--dry-run` to print the config without writing it. `--help` lists them. To change it later, edit it as described in [Configuration](docs/configuration.md); to start over, first move or rename your existing config.

Alternatively, create the full template and optional profile manually:

```bash
cp config.example.json config.json         # or draft it with --init-config (below)
cp candidate_profile.example.md candidate_profile.md
```

Run the pipeline (and cron) straight from your clone: `config.json`, `candidate_profile.md`, `.env` and `data/` (which also holds the log and the summary) are all ignored by git, so `git pull` updates the code and leaves them alone. To keep extra personal files in the clone (your own scripts or notes), list them in `.git/info/exclude`, which works like `.gitignore` but is never committed.

Edit the copies, not the templates: see [Configuration](docs/configuration.md).

To skip most of the hand-editing, write `candidate_profile.md` first and let the AI reviewer's CLI draft the career-specific settings from it, optionally reading up to three postings you would want:

```bash
uv run python -m job_search_pipeline --init-config                       # from candidate_profile.md alone
uv run python -m job_search_pipeline --init-config URL1 URL2 URL3        # also learn from sample postings
```

It fills in `sources.search_terms`, the title patterns, `core_strengths` and their weights, `focus_keywords`, `hard_exclude_skills`, `max_min_yoe`, the AI review's `calibration_examples` and, when the profile says where you live, the location settings, on top of the template's career settings. Each field is type-checked and every regex compiled before anything is written; invalid ones are dropped and listed. The draft goes to `config.draft.json` (ignored by git), never over your `config.json`: review it, copy it over or merge in the parts you want, and run `--check`, which flags anything still at a placeholder (`sources.searches` always needs your city). It makes one call to the [configured provider](docs/configuration.md#ai-reviewer), with up to 10 minutes to answer. Until `config.json` exists a search run stops and says how to create it. Until `candidate_profile.md` exists the AI review is skipped (the placeholder profile is never sent to the LLM) and matches are output on their keyword scores.

### Environment variables

Secrets and machine-specific values go in `.env`, never in git:

```bash
cp .env.example .env
chmod +x run_job_search.sh
```

```bash
NOTION_TOKEN="ntn_your_secret_token"
NOTION_DATABASE_ID="your-32-char-database-id"
NOTIFY_URL="https://ntfy.sh/your-topic"
```

Every variable is optional; without them the pipeline still runs end to end and writes the HTML digest.

| Variable | What it sets | Config equivalent |
| :--- | :--- | :--- |
| `NOTION_TOKEN` | Notion integration secret (`NOTION_API_KEY` also works). | `notion.notion_token` (prefer the variable) |
| `NOTION_DATABASE_ID` | The Notion database to sync matches to. | `notion.database_id` |
| `OBSIDIAN_VAULT` | Path of the Obsidian vault to write notes to (`obsidian.enabled` must still be true). | `obsidian.vault_path` |
| `NOTIFY_URL` | `ntfy` topic URL for push notifications. | `notifications.notify_url` |
| `JOB_PIPELINE_CONFIG` | Path of a different config file, e.g. one per career. |  |
| `JOB_SEARCH_ENV_FILE` | Path of an extra env file read before `.env`, for secrets kept outside the clone. Set it in the environment (e.g. the crontab line), not in `.env`. |  |
| `JOB_SEARCH_LOG_MAX_BYTES` | Size at which `data/cron_job_search.log` is trimmed (default 5 MB; `0` turns trimming off). Read by `run_job_search.sh` only, from the environment (not `.env`). |  |

Every way of starting the pipeline (`run_job_search.sh`, cron, `python3 -m job_search_pipeline`, `job-search`, `--check`) reads `$JOB_SEARCH_ENV_FILE` when set and then `.env`. A value in `.env` wins over the other file, and a value in either file wins over one already exported in your shell.

### Checking the setup

```bash
uv run python -m job_search_pipeline --check
```

The check fetches no jobs, spends no AI quota and writes nothing. It reports, one line each: Python version and installed dependencies; which config file is read, unknown keys (with a "did you mean" for typos) and career settings still at the template's placeholder values; whether `candidate_profile.md` exists; whether the AI reviewer's CLI is found; when Notion is configured, whether the token works and the database has every property the sync writes (its only network call); and, when Obsidian is on, whether the vault folder exists and is writable. It reads the same env files as a run: `$JOB_SEARCH_ENV_FILE` when set, then `.env`. It exits 1 when something would make a run fail (✗), and 0 when there are only warnings (!).

---

## Running it

### Running a search

```bash
./run_job_search.sh
```

Or invoke the package directly with flags (`job-search` works the same after `pip install -e .`):

```bash
# Dry run: evaluate and generate Markdown without syncing to Notion or sending notifications
uv run python -m job_search_pipeline --no-notion --no-notify --md-output data/latest_job_summary.md

# Re-evaluate already-scraped jobs in data/enriched_jobs.json after tweaking config.json
uv run python -m job_search_pipeline --skip-fetch --skip-scrape --no-notion --no-notify --md-output data/latest_job_summary.md

# Skip the LLM review step (use Stage 3 keyword scores only)
uv run python -m job_search_pipeline --no-llm-review --min-score 75

# Two-pass AI review fleet: use a fast model for Pass-1 blocker triage before Pass-2 deep grading
uv run python -m job_search_pipeline --triage-model haiku

# Auto-calibrate Stage 3 rules against cached AI reviews (Mine -> Propose -> Replay & Verify)
uv run python -m job_search_pipeline --auto-calibrate
```

### Cron

To run at 7:10, 12:10 and 19:10:

```cron
10 7,12,19 * * * /path/to/job-search-pipeline/run_job_search.sh
```

The wrapper appends every run to `data/cron_job_search.log` and writes the latest summary table to `data/latest_job_summary.md`. When the log passes 5 MB, the wrapper keeps its newest half at the start of the next run. Set `JOB_SEARCH_LOG_MAX_BYTES` on the crontab line to change the limit, or to `0` to turn trimming off (for example, to manage the file with `logrotate` instead).

The ATS feed is refreshed once a day, usually between about 15:00 and 19:00 UTC; runs before that see the previous day's snapshot, and the pipeline warns when the feed is more than `sources.feed_stale_hours` (36) old.

### Tests

```bash
uv sync                                       # includes ruff, pinned to the version CI uses
uv run ruff check .
uv run python -m unittest discover -s tests
```

GitHub Actions runs the same lint and tests on Python 3.13 and 3.15 for every pull request and push to `main`, installing from `uv.lock` ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)). It fails when `pyproject.toml` changed without a matching lockfile, so run `uv lock` after editing dependencies and commit `uv.lock` with them; `uv lock --upgrade-package NAME` moves one dependency to its newest allowed version.

The tests load `tests/fixtures/search_config.json` (a made-up search) through `tests/_fixture_config.py` and write only to a temporary directory, so they pass whatever your own `config.json` says and never touch `data/`.

---

## License

[MIT](LICENSE)
