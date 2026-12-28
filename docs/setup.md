# Setup

[← README](../README.md)

The [README](../README.md#run-it) gets you to a first search. This page has the detail: installing on each system, tuning a first search, updating, secrets and scheduled runs.

- [Install Git and uv](#install-git-and-uv)
- [Your first search](#your-first-search)
- [Your config and profile](#your-config-and-profile)
- [Environment variables](#environment-variables)
- [Checking the setup](#checking-the-setup)
- [Scheduled runs](#scheduled-runs)
- [Updating](#updating)
- [Install options](#install-options)

## Install Git and uv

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

Run every command in these docs from the Ubuntu window. Clone into your Linux home folder (the default when Ubuntu opens), not under `/mnt/c/`, which is much slower. To open files from Windows, use `explorer.exe .` to show the current folder in File Explorer.
</details>

<details>
<summary><b>Linux</b></summary>

Install Git with your package manager (for example `sudo apt install git` on Debian or Ubuntu), then install uv: `curl -LsSf https://astral.sh/uv/install.sh | sh`.
</details>

## Your first search

`uv sync` downloads Python and the dependencies into `.venv`, which needs internet and takes a minute. `job-search setup` then asks for your job titles, skills, an optional city, pay floor, years of experience and any languages besides English you work in, shows a summary, and saves `config.json` when you confirm. Your answers are stored locally; searches send your job titles and search location to job sources.

The check may warn that optional AI features are missing; that is fine for this first search. It looks back 30 days, to show what is open now; scheduled runs then look only `sources.lookback_days` (3) back for what is new, and keep what the first search found until it is 30 days old. The search streams over a million job-board rows and usually takes **several minutes**: leave it running until it prints `Pipeline complete.` Then open `data/digest.html` in your browser: `open data/digest.html` on macOS, `explorer.exe "$(wslpath -w data/digest.html)"` on Windows (WSL), `xdg-open data/digest.html` on Linux.

### If you get few matches

The starter config matches the title phrases you entered (a longer title still matches: "Product Manager" finds "Senior Product Manager", and "Full Stack", "Front End" and "Back End" match every spelling) and scores jobs by your skills. It searches remote roles, plus local roles if you entered a city; remote roles restricted to other states or time zones are not automatically excluded. Some default sources focus on software jobs, so coverage varies by career, and the filters reject jobs requiring security clearance or a foreign language by default.

Few or no matches on a first run is common. The run prints the rules that dropped the most postings, and `uv run job-search --explain 'URL'` traces any posting through every rule. The usual fixes are more title spellings and more skills (6-10 specific ones find far more than 3), which setup adds to your existing config without hand-editing. [Which settings let more or fewer jobs through](configuration.md#which-settings-let-more-or-fewer-jobs-through) explains what each empty setting does:

```bash
uv run job-search setup --add-titles "Software Engineer Full Stack, Product Engineer"
uv run job-search setup --add-skills "PostgreSQL, GraphQL, AWS"
uv run job-search setup --add-nearby "Round Rock, Cedar Park"   # more cities that count as local
uv run job-search setup --whole-state                            # or every town in your state
```

Titles are separated by commas, so leave commas out of a title: spaces and punctuation between words are interchangeable, and "Software Engineer Full Stack" also finds "Software Engineer, Full Stack" and "Software Engineer - Full Stack". A `*` between words stands for up to three more: "Principal * Engineer" also finds "Principal Mechanical Design Engineer". Local city names skip same-named cities in other states ("Portland" for Portland, OR skips "Portland, ME"); for a nearby city in another state, put its state after it ("Vancouver, WA").

Each keeps a copy of the previous config in `config.json.bak`. New skills can be re-scored in seconds against the postings already fetched (`uv run job-search rescore`); new titles or cities need a full search. See [Configuration](configuration.md) for every other rule, or to search outside the US.

## Your config and profile

There are three ways to make `config.json`:

| You are | Use |
| :--- | :--- |
| Starting out (US search) | `uv run job-search setup`: a few questions, no AI or JSON editing |
| Ready to let the AI reviewer tune it | `--init-config` (below), once `candidate_profile.md` is written |
| Searching outside the US, or want every setting | copy `config.example.json` and edit it ([Configuration](configuration.md)) |

Setup asks its questions, shows a summary and writes a small `config.json` when you confirm; it never replaces an existing one. To skip the questions (in a script, or for an AI agent), pass the answers as flags: `--titles`, `--skills` (at least 3), and optionally `--city`, `--nearby`, `--whole-state`, `--min-salary`, `--max-years` and `--languages`; add `--dry-run` to print the config without writing it. `--help` lists them. Titles, skills and nearby cities can be added to an existing config later with `--add-titles`, `--add-skills` and `--add-nearby`, and your whole state with `--whole-state` (each with `--dry-run` too), which keep the search terms and every title and city pattern in step and save the previous version as `config.json.bak`. For anything else, edit it as described in [Configuration](configuration.md); to start over, first move or rename your existing config.

To create the full template and optional profile manually:

```bash
cp config.example.json config.json         # or draft it with --init-config (below)
cp candidate_profile.example.md candidate_profile.md
```

Run the pipeline (and cron) straight from your clone: `config.json`, `candidate_profile.md`, `.env` and `data/` (which also holds the log and the summary) are all ignored by git, so `git pull` updates the code and leaves them alone. To keep extra personal files in the clone (your own scripts or notes), list them in `.git/info/exclude`, which works like `.gitignore` but is never committed.

Edit the copies, not the templates: see [Configuration](configuration.md).

To skip most of the hand-editing, write `candidate_profile.md` first and let the AI reviewer's CLI draft the career-specific settings from it, optionally reading up to three postings you would want:

```bash
uv run job-search --init-config                       # from candidate_profile.md alone
uv run job-search --init-config URL1 URL2 URL3        # also learn from sample postings
```

It fills in `sources.search_terms`, the title patterns, `core_strengths` and their weights, `focus_keywords`, `hard_exclude_skills`, `max_min_yoe`, the AI review's `calibration_examples` and, when the profile says where you live, the location settings, on top of the template's career settings. Each field is type-checked and every regex compiled before anything is written; invalid ones are dropped and listed. The draft goes to `config.draft.json` (ignored by git), never over your `config.json`: review it, copy it over or merge in the parts you want, and run `--check`, which flags anything still at a placeholder (`sources.searches` always needs your city). It makes one call to the [configured provider](configuration.md#ai-reviewer), with up to 10 minutes to answer. Until `config.json` exists a search run stops and says how to create it. Until `candidate_profile.md` exists, and while it is still an unedited copy of the example, the AI review is skipped and matches are output on their keyword scores. Text inside `<!-- -->` comments in the profile is never sent to the reviewer.

## Environment variables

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
| `JOB_PIPELINE_PROXY` | HTTP proxy for LinkedIn, Glassdoor, ZipRecruiter and Google Jobs only, overriding `sources.proxy` (see [Data sources](data-sources.md)). | `sources.proxy` (prefer the setting to keep it) |
| `JOB_SEARCH_ENV_FILE` | Path of an extra env file read before `.env`, for secrets kept outside the clone. Set it in the environment (e.g. the crontab line), not in `.env`. |  |
| `JOB_SEARCH_LOG_MAX_BYTES` | Size at which `data/cron_job_search.log` is trimmed (default 5 MB; `0` turns trimming off). Read by `run_job_search.sh` only, from the environment (not `.env`). |  |

Every way of starting the pipeline (`run_job_search.sh`, cron, `python3 -m job_search_pipeline`, `job-search`, `--check`) reads `$JOB_SEARCH_ENV_FILE` when set and then `.env`. A value in `.env` wins over the other file, and a value in either file wins over one already exported in your shell, so a one-off `NOTIFY_URL=... uv run job-search` is overridden by a `NOTIFY_URL` in `.env`.

The AI review needs no API key: it uses the CLI's own sign-in. Don't put `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` in `.env`: the env files are passed on to the CLI the review starts, which could then bill your API account instead of your subscription.

## Checking the setup

```bash
uv run job-search --check
```

The check fetches no jobs, spends no AI quota and writes nothing. It reports, one line each: Python version and installed dependencies; which config file is read, unknown keys (with a "did you mean" for typos), career settings still at the template's placeholder values, and any pattern that is not a valid regular expression (named by its key); `.env` lines still at an example value; whether `candidate_profile.md` exists; whether the AI reviewer's CLI is found, and whether cron would find it too; when Notion is configured, whether the token works and the database has every property the sync writes (its only network call); and, when Obsidian is on, whether the vault folder exists and is writable. It reads the same env files as a run: `$JOB_SEARCH_ENV_FILE` when set, then `.env`. It exits 1 when something would make a run fail (✗), and 0 when there are only warnings (!). Its last line says what to run next: the no-AI first search until one has run, then `./run_job_search.sh` with the AI review's spending caps.

## Scheduled runs

To run at 7:10, 12:10 and 19:10:

```cron
10 7,12,19 * * * /path/to/job-search-pipeline/run_job_search.sh
```

The wrapper appends every run to `data/cron_job_search.log` and writes the latest summary table to `data/latest_job_summary.md`. When the log passes 5 MB, the wrapper keeps its newest half at the start of the next run. Set `JOB_SEARCH_LOG_MAX_BYTES` on the crontab line to change the limit, or to `0` to turn trimming off (for example, to manage the file with `logrotate` instead).

`run_job_search.sh` sets cron's `PATH` to the system folders plus `~/.local/bin`. An AI CLI installed elsewhere (through npm, nvm, or Homebrew on Apple silicon in `/opt/homebrew/bin`) is not found there, and a scheduled run then skips the AI review: set its full path in `llm_review` (`claude_path`, `codex_path` or `agy_path`; `--check` warns when this applies). On macOS, cron does not run while the laptop sleeps, and a missed run is not made up; a `launchd` agent with `StartCalendarInterval` runs it on wake instead.

The ATS feed is refreshed once a day, usually between about 15:00 and 19:00 UTC; runs before that see the previous day's snapshot, and the pipeline warns when the feed is more than `sources.feed_stale_hours` (36) old, or when it has had no new posting from one ATS (iCIMS, Workday, ...) for more than `sources.feed_ats_stale_days` (3; 0 turns this off).

## Updating

```bash
git pull origin main
uv sync              # match .venv to the pulled uv.lock (run_job_search.sh also does this on each run)
```

Your settings live in `config.json` and your background in `candidate_profile.md`. Git ignores both, so pulling never touches them. New settings arrive in the tracked template `config.example.json`; after a pull, `git diff HEAD@{1} -- config.example.json` shows what was added so you can copy the keys you want into your own file. Any key you leave out keeps its built-in default.

## Install options

The README's `uv sync` is all a run needs ([install uv](https://docs.astral.sh/uv/getting-started/installation/) first); a first `uv run` would do the same. It installs the exact versions pinned in `uv.lock` into `.venv`, the same ones CI tests, plus ruff and mypy for development (`uv sync --no-dev` leaves them out) and the `job-search` command (`uv run job-search`, or plain `job-search` with `.venv` activated), same as `python3 -m job_search_pipeline`. `run_job_search.sh` uses `.venv`'s Python automatically when it exists, even from cron, and runs `uv sync --locked` first when uv is installed, so a pull that changes `uv.lock` reaches cron on its next run.

Without uv, install into a virtualenv with pip. This resolves the version ranges in `pyproject.toml` instead of the lockfile, so it can pick newer releases than CI has tested:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e .              # runtime dependencies and the `job-search` command
pip install ruff==0.17.6 mypy==2.4.1 types-requests      # for development
```
