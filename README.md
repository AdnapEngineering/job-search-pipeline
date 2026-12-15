
# Job Search Pipeline

Finds job postings that fit you and sends the best ones to Notion, Obsidian, a text file or a web page, with an optional phone notification.

Each run searches over a million postings from more than 20,000 companies' job boards (through [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator)), Indeed, Glassdoor (optional), Remote OK, Jobicy, Himalayas, We Work Remotely and Hacker News's monthly "Who is hiring?" thread. It drops the ones that break your location, title, pay and experience rules, fetches the full description for the rest, scores them against your skills, and has an AI command-line tool (agy, Claude Code or Codex) grade the best of them against a profile you write.

> **Credit:** the ATS listings come from Riley Dorrington's [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator) (MIT). It indexes 1M+ active postings from 20,000+ companies' Greenhouse, Lever, Ashby, Workday and other boards, refreshed daily by GitHub Actions and published to [job-board-data](https://github.com/Riley-Dorrington/job-board-data). If this pipeline helps you, give that project a star.

Your search settings live in `config.json`, which guided setup creates for you. An optional `candidate_profile.md` describes your background for AI review. Both files stay on your computer and are ignored by git. None of the Python code is tied to one career.

Every run also writes a page of matches you can open in a browser, with no account needed. This one uses made-up data:

![The HTML digest: stat tiles, search and filters, and match cards with Match %, AI verdict, reason, gap chips and badges, grouped into new this run, still open and earlier](docs/digest.png)

---

## Quickstart

Get a first list in your browser without Notion, an AI account, or notifications. The guided setup is for **US-based searches**; other countries need [additional configuration](docs/configuration.md#location-rules).

**Using an AI coding agent?** You can skip these steps: open the clone in Claude Code, Codex or another agent and ask it to set up your search. [`AGENTS.md`](AGENTS.md) walks it through the same steps: it runs setup with flags instead of prompts, runs your first search, then drafts `candidate_profile.md` from your resume for you to check.

### 1. Install Git and uv

uv downloads a suitable Python (3.13 or newer) for you, so you don't need to install Python yourself.

<details>
<summary><b>macOS</b></summary>

1. Open **Terminal** (Cmd+Space, type "Terminal").
2. Install Apple's command-line developer tools, which include Git: run `xcode-select --install` and click **Install** in the dialog. Skip this if `git --version` already prints a version.
3. Install uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`, then close and reopen Terminal.

Use `uv run` as shown below rather than the system `python3`: the one bundled with Apple's developer tools can be older than 3.13.
</details>

<details>
<summary><b>Windows</b></summary>

The pipeline and its scheduling scripts (`run_job_search.sh`, cron) are written for macOS and Linux, so on Windows run it inside **WSL** (Windows Subsystem for Linux):

1. Right-click Start, open **Terminal (Admin)** or **PowerShell (Admin)**, run `wsl --install`, and restart when it finishes. This installs Ubuntu.
2. Open **Ubuntu** from the Start menu and create a Linux username and password when asked.
3. In the Ubuntu window, install Git and uv, then close and reopen Ubuntu:

```bash
sudo apt update && sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Run every command in this README from the Ubuntu window. Clone into your Linux home folder (the default when Ubuntu opens), not under `/mnt/c/`, which is much slower. To open files from Windows, use `explorer.exe .` to show the current folder in File Explorer.
</details>

<details>
<summary><b>Linux</b></summary>

Install Git with your package manager (for example `sudo apt install git` on Debian or Ubuntu), then install uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`.
</details>

### 2. Get the code and answer the setup questions

```bash
git clone https://github.com/AdnapEngineering/job-search-pipeline.git
cd job-search-pipeline
uv sync
uv run job-search setup
```

`uv sync` downloads Python and the dependencies into `.venv`, which needs internet and takes a minute. Setup then asks for your job titles, skills, an optional city, pay floor, years of experience and any languages besides English you work in, shows a summary, and saves `config.json` when you confirm. It never replaces an existing config. Your answers are stored locally; searches send your job titles and search location to job sources.

### 3. Check it and run your first search

```bash
uv run job-search --check
uv run job-search first-run     # the last 30 days, with Notion, the AI review and notifications off
```

The check may warn that optional AI features are missing; that is fine for this first search. It looks back 30 days, to show what is open now; scheduled runs then look only `sources.lookback_days` (3) back for what is new, and keep what the first search found until it is 30 days old. The search streams over a million job-board rows and usually takes **several minutes**: leave it running until it prints `Pipeline complete.` Then open `data/digest.html` in your browser: `open data/digest.html` on macOS, `explorer.exe "$(wslpath -w data/digest.html)"` on Windows (WSL), `xdg-open data/digest.html` on Linux.

### What to expect, and if you get few matches

The starter matches the title phrases you entered (a longer title still matches: "Product Manager" finds "Senior Product Manager", and "Full Stack", "Front End" and "Back End" match every spelling) and scores jobs by your skills. It searches remote roles, plus local roles if you entered a city; remote roles restricted to other states or time zones are not automatically excluded. Some default sources focus on software jobs, so coverage varies by career, and the filters reject jobs requiring security clearance or a foreign language by default.

Few or no matches on a first run is common. The run prints the rules that dropped the most postings, and `uv run job-search --explain 'URL'` traces any posting through every rule. The usual fixes are more title spellings and more skills (6-10 specific ones find far more than 3), which setup adds to your existing config without hand-editing. [Which settings let more or fewer jobs through](docs/configuration.md#which-settings-let-more-or-fewer-jobs-through) explains what each empty setting does:

```bash
uv run job-search setup --add-titles "Software Engineer Full Stack, Product Engineer"
uv run job-search setup --add-skills "PostgreSQL, GraphQL, AWS"
uv run job-search setup --add-nearby "Round Rock, Cedar Park"   # more cities that count as local
uv run job-search setup --whole-state                            # or every town in your state
```

Titles are separated by commas, so leave commas out of a title: spaces and punctuation between words are interchangeable, and "Software Engineer Full Stack" also finds "Software Engineer, Full Stack" and "Software Engineer - Full Stack". A `*` between words stands for up to three more: "Principal * Engineer" also finds "Principal Mechanical Design Engineer". Local city names skip same-named cities in other states ("Portland" for Portland, OR skips "Portland, ME"); for a nearby city in another state, put its state after it ("Vancouver, WA").

Each keeps a copy of the previous config in `config.json.bak`. New skills can be re-scored in seconds against the postings already fetched (`uv run job-search rescore`); new titles or cities need a full search. See [Configuration](docs/configuration.md) for every other rule, or to search outside the US.

### Optional: send matches to Notion

Create an integration, put its secret in `.env` as `NOTION_TOKEN`, share a Notion page with it, and let one command build the database and save its ID ([step by step](docs/outputs.md#notion)):

```bash
uv run job-search notion-setup --parent 'https://www.notion.so/Your-Page-...'
```

---

## Contents

- [Quickstart](#quickstart)
- [How it works](#how-it-works)
- [Setup](#setup): [updating](#updating), [install options](#install-options), [your config and profile](#your-config-and-profile), [environment variables](#environment-variables), [checking the setup](#checking-the-setup)
- [Running it](#running-it): [a search](#running-a-search), [cron](#cron), [tests](#tests)

More in [`docs/`](docs):

- [How it works](docs/how-it-works.md): the five stages and how scores are calculated
- [Configuration](docs/configuration.md): `candidate_profile.md`, every `config.json` setting, location rules, the AI reviewer and its spending caps
- [Outputs](docs/outputs.md): Notion, Obsidian, a text file instead of Notion, and the HTML digest
- [Usage](docs/usage.md): every flag, tracing why a posting was dropped, and troubleshooting
- [Data sources](docs/data-sources.md): where postings and job descriptions come from
- [Files](docs/files.md): what each file in the repository does

---

## How it works

Each run goes through five stages: **fetch and filter** postings from every source on your location, title, pay and company rules; **fetch the full description** of each new one; apply **drop rules and a keyword score** from your skills; have an **AI reviewer** grade the best matches against `candidate_profile.md` (optional); and write the **outputs** (HTML digest, Notion, Obsidian, text file, phone notification). [How it works](docs/how-it-works.md) has a diagram of the stages and [how scores are calculated](docs/how-it-works.md#how-scores-are-calculated).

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

The Quickstart's `uv sync` is all a run needs ([install uv](https://docs.astral.sh/uv/getting-started/installation/) first); a first `uv run` would do the same. It installs the exact versions pinned in `uv.lock` into `.venv`, the same ones CI tests, plus ruff and mypy for development (`uv sync --no-dev` leaves them out) and the `job-search` command (`uv run job-search`, or plain `job-search` with `.venv` activated), same as `python3 -m job_search_pipeline`. `run_job_search.sh` uses `.venv`'s Python automatically when it exists, even from cron, and runs `uv sync --locked` first when uv is installed, so a pull that changes `uv.lock` reaches cron on its next run.

Without uv, install into a virtualenv with pip. This resolves the version ranges in `pyproject.toml` instead of the lockfile, so it can pick newer releases than CI has tested:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .              # runtime dependencies and the `job-search` command
pip install ruff==0.17.6 mypy==2.4.1 types-requests      # for development (see Tests)
```

### Your config and profile

There are three ways to make `config.json`:

| You are | Use |
| :--- | :--- |
| Starting out (US search) | `uv run job-search setup`: a few questions, no AI or JSON editing |
| Ready to let the AI reviewer tune it | `--init-config` (below), once `candidate_profile.md` is written |
| Searching outside the US, or want every setting | copy `config.example.json` and edit it ([Configuration](docs/configuration.md)) |

Setup asks its questions, shows a summary and writes a small `config.json` when you confirm; it never replaces an existing one. To skip the questions (in a script, or for an AI agent), pass the answers as flags: `--titles`, `--skills` (at least 3), and optionally `--city`, `--nearby`, `--whole-state`, `--min-salary`, `--max-years` and `--languages`; add `--dry-run` to print the config without writing it. `--help` lists them. Titles, skills and nearby cities can be added to an existing config later with `--add-titles`, `--add-skills` and `--add-nearby`, and your whole state with `--whole-state` (each with `--dry-run` too), which keep the search terms and every title and city pattern in step and save the previous version as `config.json.bak`. For anything else, edit it as described in [Configuration](docs/configuration.md); to start over, first move or rename your existing config.

To create the full template and optional profile manually:

```bash
cp config.example.json config.json         # or draft it with --init-config (below)
cp candidate_profile.example.md candidate_profile.md
```

Run the pipeline (and cron) straight from your clone: `config.json`, `candidate_profile.md`, `.env` and `data/` (which also holds the log and the summary) are all ignored by git, so `git pull` updates the code and leaves them alone. To keep extra personal files in the clone (your own scripts or notes), list them in `.git/info/exclude`, which works like `.gitignore` but is never committed.

Edit the copies, not the templates: see [Configuration](docs/configuration.md).

To skip most of the hand-editing, write `candidate_profile.md` first and let the AI reviewer's CLI draft the career-specific settings from it, optionally reading up to three postings you would want:

```bash
uv run job-search --init-config                       # from candidate_profile.md alone
uv run job-search --init-config URL1 URL2 URL3        # also learn from sample postings
```

It fills in `sources.search_terms`, the title patterns, `core_strengths` and their weights, `focus_keywords`, `hard_exclude_skills`, `max_min_yoe`, the AI review's `calibration_examples` and, when the profile says where you live, the location settings, on top of the template's career settings. Each field is type-checked and every regex compiled before anything is written; invalid ones are dropped and listed. The draft goes to `config.draft.json` (ignored by git), never over your `config.json`: review it, copy it over or merge in the parts you want, and run `--check`, which flags anything still at a placeholder (`sources.searches` always needs your city). It makes one call to the [configured provider](docs/configuration.md#ai-reviewer), with up to 10 minutes to answer. Until `config.json` exists a search run stops and says how to create it. Until `candidate_profile.md` exists, and while it is still an unedited copy of the example, the AI review is skipped and matches are output on their keyword scores. Text inside `<!-- -->` comments in the profile is never sent to the reviewer.

### Environment variables

Secrets and machine-specific values go in `.env`, never in git:

```bash
cp .env.example .env
```

Every line in `.env.example` is commented out: uncomment only the ones you use and put in your own values. Every variable is optional; without them the pipeline still runs end to end and writes the HTML digest. A line left at its example value (an all-zero database id, a value containing `your-`) is ignored and `--check` warns about it, so an unedited copy never turns on Notion or posts to the example ntfy topic. **ntfy topics are public:** anyone who knows the name can read it, so pick a long, random one.

| Variable | What it sets | Config equivalent |
| :--- | :--- | :--- |
| `NOTION_TOKEN` | Notion integration secret (`NOTION_API_KEY` also works). | `notion.notion_token` (prefer the variable) |
| `NOTION_DATABASE_ID` | The Notion database to sync matches to. | `notion.database_id` |
| `OBSIDIAN_VAULT` | Path of the Obsidian vault to write notes to (`obsidian.enabled` must still be true). | `obsidian.vault_path` |
| `NOTIFY_URL` | `ntfy` topic URL for push notifications. | `notifications.notify_url` |
| `JOB_PIPELINE_CONFIG` | Path of a different config file, e.g. one per career. |  |
| `JOB_PIPELINE_PROXY` | HTTP proxy for LinkedIn, Glassdoor, ZipRecruiter and Google Jobs only, overriding `sources.proxy` (see [Data sources](docs/data-sources.md)). | `sources.proxy` (prefer the setting to keep it) |
| `JOB_SEARCH_ENV_FILE` | Path of an extra env file read before `.env`, for secrets kept outside the clone. Set it in the environment (e.g. the crontab line), not in `.env`. |  |
| `JOB_SEARCH_LOG_MAX_BYTES` | Size at which `data/cron_job_search.log` is trimmed (default 5 MB; `0` turns trimming off). Read by `run_job_search.sh` only, from the environment (not `.env`). |  |

Every way of starting the pipeline (`run_job_search.sh`, cron, `python3 -m job_search_pipeline`, `job-search`, `--check`) reads `$JOB_SEARCH_ENV_FILE` when set and then `.env`. A value in `.env` wins over the other file, and a value in either file wins over one already exported in your shell, so a one-off `NOTIFY_URL=... uv run job-search` is overridden by a `NOTIFY_URL` in `.env`.

The AI review needs no API key: it uses the CLI's own sign-in. Don't put `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in `.env`: the env files are passed on to the CLI the review starts, which could then bill your API account instead of your subscription.

### Checking the setup

```bash
uv run job-search --check
```

The check fetches no jobs, spends no AI quota and writes nothing. It reports, one line each: Python version and installed dependencies; which config file is read, unknown keys (with a "did you mean" for typos), career settings still at the template's placeholder values, and any pattern that is not a valid regular expression (named by its key); `.env` lines still at an example value; whether `candidate_profile.md` exists; whether the AI reviewer's CLI is found, and whether cron would find it too; when Notion is configured, whether the token works and the database has every property the sync writes (its only network call); and, when Obsidian is on, whether the vault folder exists and is writable. It reads the same env files as a run: `$JOB_SEARCH_ENV_FILE` when set, then `.env`. It exits 1 when something would make a run fail (✗), and 0 when there are only warnings (!). Its last line says what to run next: the no-AI first search until one has run, then `./run_job_search.sh` with the AI review's spending caps.

---

## Running it

### Running a search

```bash
./run_job_search.sh
```

The wrapper runs every configured output and, once `candidate_profile.md` exists, the AI review, which uses your AI CLI's subscription or account. By default it reviews at most 30 postings a run (the rest wait for later runs); see the [spending caps](docs/configuration.md#ai-review-spend-and-caps).

Or run the package directly with flags:

```bash
# Preview: fetch and score, with no AI review, nothing sent and no role marked as output (still writes the digest)
uv run job-search --no-llm-review --no-notion --no-obsidian --no-txt-export --no-notify --md-output data/latest_job_summary.md

# Re-evaluate already-scraped jobs after tweaking config.json, with the AI review (`rescore` is the same without it)
uv run job-search --skip-fetch --skip-scrape --no-notion --no-notify --md-output data/latest_job_summary.md

# Skip the LLM review step (use Stage 3 keyword scores only)
uv run job-search --no-llm-review --min-score 75

# Two-pass AI review fleet: use a fast model for Pass-1 blocker triage before Pass-2 deep grading
uv run job-search --triage-model haiku

# Auto-calibrate Stage 3 rules against cached AI reviews (Mine -> Propose -> Replay & Verify)
uv run job-search --auto-calibrate
```

A few commands cover everyday chores ([Usage](docs/usage.md#commands) has them all):

```bash
uv run job-search rescore                 # re-score fetched postings after a skills edit, in seconds
uv run job-search watch 'URL'             # check a company's own job board on every run (see docs/data-sources.md)
uv run job-search outcomes                # which kinds of application led to interviews (see docs/usage.md)
uv run job-search dismiss 'URL'           # never show a role, or its reposts, again (applied 'URL' also tags the company)
uv run job-search sources                 # what each source brought over the last 14 runs, and which ones to drop
```

### Cron

To run at 7:10, 12:10 and 19:10:

```cron
10 7,12,19 * * * /path/to/job-search-pipeline/run_job_search.sh
```

The wrapper appends every run to `data/cron_job_search.log` and writes the latest summary table to `data/latest_job_summary.md`. When the log passes 5 MB, the wrapper keeps its newest half at the start of the next run. Set `JOB_SEARCH_LOG_MAX_BYTES` on the crontab line to change the limit, or to `0` to turn trimming off (for example, to manage the file with `logrotate` instead).

`run_job_search.sh` sets cron's `PATH` to the system folders plus `~/.local/bin`. An AI CLI installed elsewhere (through npm, nvm, or Homebrew on Apple silicon in `/opt/homebrew/bin`) is not found there, and a scheduled run then skips the AI review: set its full path in `llm_review` (`claude_path`, `codex_path` or `agy_path`; `--check` warns when this applies). On macOS, cron does not run while the laptop sleeps, and a missed run is not made up; a `launchd` agent with `StartCalendarInterval` runs it on wake instead.

The ATS feed is refreshed once a day, usually between about 15:00 and 19:00 UTC; runs before that see the previous day's snapshot, and the pipeline warns when the feed is more than `sources.feed_stale_hours` (36) old.

### Tests

```bash
uv sync                                       # includes ruff and mypy, pinned to the versions CI uses
uv run ruff check .
uv run mypy
uv run python -m unittest discover -s tests -b
```

GitHub Actions runs the same lint, type check and tests on Python 3.13 and 3.15 for every pull request and push to `main`, installing from `uv.lock` ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)). It fails when `pyproject.toml` changed without a matching lockfile, so run `uv lock` after editing dependencies and commit `uv.lock` with them; `uv lock --upgrade-package NAME` moves one dependency to its newest allowed version.

The tests load `tests/fixtures/search_config.json` (a made-up search) through `tests/_fixture_config.py` and write only to a temporary directory, so they pass whatever your own `config.json` says and never touch `data/`. `-b` hides what passing tests print; a failing test still shows its output.

---

## License

[MIT](LICENSE)
