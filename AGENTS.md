# Notes for AI agents

This file is for coding agents (Claude Code, Codex, agy and others) working in this repository. Most of it covers the common job: **helping a person set up their own job search**. Changing the code is covered at the end.

The person's settings and background stay on their computer. `config.json`, `candidate_profile.md`, `.env` and `data/` are ignored by git. Never commit them, never paste their contents into an issue, pull request or other outside service, and never put personal tuning into the Python code: it belongs in `config.json`.

## Setting up a person's search

Work through these steps in order. Ask the person whenever an answer is theirs to give; don't guess it.

### 1. Check the tools

`git --version` and `uv --version` must both work. If uv is missing, point the person to the install steps in the [README Quickstart](README.md#quickstart). uv downloads a suitable Python itself, so don't install Python separately.

The first `uv run` needs internet: it downloads Python and the dependencies into `.venv`. If it fails with a DNS or connection error, your sandbox is probably blocking the network. Ask the person to allow network access for that command, or to run `uv sync` once themselves, then carry on. After that, setup works offline.

### 2. Write `config.json` with setup

Setup can run without prompts. Ask for all eight answers **before** the dry run, including the optional ones the person didn't mention (pay, years and languages especially): an omitted flag means "no limit" or "English only", which they may not intend.

| Flag | What to ask | If they have no answer |
| :--- | :--- | :--- |
| `--titles` | Job titles they want, as postings write them (comma-separated) | Required |
| `--skills` | At least 3 skills, as postings write them | Required |
| `--city` | A US city and state for local jobs, e.g. `"Austin, TX"`. A metro area (`"Minneapolis-St. Paul, MN"`) is read as its cities | Omit: remote only |
| `--nearby` | Nearby cities; no state for ones in the same state, the state after any in another (`"Beaverton, Vancouver, WA"`) | Omit |
| `--whole-state` | Whether any job in the city's state counts as local (they would commute or move anywhere in it). Saves listing every suburb | Omit: only the cities named |
| `--min-salary` | Minimum annual salary in USD | Omit: no minimum |
| `--max-years` | The most years of experience a job may ask for | Omit: no limit |
| `--languages` | Languages other than English they can work in. Jobs requiring any other language are dropped | Omit: English only |

You can suggest titles and skills from a resume the person gives you, but confirm them before writing. Never infer pay, years or languages. Write a city the way postings do: a resume's "Minneapolis-St. Paul, MN" works, since setup reads it as Minneapolis and St. Paul, and "St.", "St" and "Saint" (likewise Ft./Fort and Mt./Mount) match each other.

- **Titles match as phrases.** Setup already matches every spelling of "Full Stack", "Front End" and "Back End" ("Fullstack" = "Full-Stack" = "Full Stack"), and a longer title still matches ("Senior Product Manager" matches "Product Manager"). Spaces and punctuation between words are interchangeable, so "Software Engineer Full Stack" also matches "Software Engineer, Full Stack", "Software Engineer - Full Stack" and "Software Engineer (Full Stack)". **Titles are comma-separated, so never put a comma inside one:** write reversed titles without it. Other variants are not matched: word order ("Software Engineer Full Stack" is a separate title from "Full Stack Software Engineer"), abbreviations ("Sr.", "SWE") and shorter forms ("Full Stack Engineer" for "Full Stack Software Engineer"). Offer those and include the ones the person agrees to. Words in between are not matched either, unless the title has a `*` there: "Principal * Engineer" stands for up to three words, so it also finds "Principal Mechanical Design Engineer". Suggest a `*` where postings vary the middle of a title; never add one silently, since "Product * Manager" would also find "Product Marketing Manager".
- **Skills drive the score.** Three is the minimum, not a good number: suggest 6-10 specific skills as postings write them (frameworks, tools, domains), not only languages. A skill of several words also matches hyphenated or in the plural ("root cause analysis" finds "root-cause analysis"); a single word only as written, so offer common variants ("DFMEA", "PFMEA" beside "FMEA").
- Fix obvious typos and plurals ("Typscript", "Engineers") and tell the person what you changed.

Show the result first, then write it:

```bash
uv run job-search setup --titles "Product Manager, Project Manager" \
  --skills "planning, SQL, budgeting" --city "Austin, TX" --nearby "Round Rock, Cedar Park" \
  --min-salary 90000 --max-years 8 --dry-run      # prints the config, writes nothing
uv run job-search setup --titles ...              # same flags without --dry-run
```

Setup exits with `2` and a message on bad input, and `1` if a config already exists. **It never replaces an existing config, and neither should you:** if one exists, tell the person and ask whether to keep it, extend it (below), or move it aside themselves. Setup warns on stderr when `--city` is outside the US. Setup is for US-based searches; for other countries, see [Location rules](docs/configuration.md#location-rules).

### 3. Check it and run a first search

```bash
uv run job-search --check
mkdir -p data && uv run job-search first-run > data/first_run.log 2>&1   # in the background
```

Do this before the profile: the first search needs no profile, no AI and no accounts, so the person sees real matches within minutes. It looks back 30 days (`--lookback-days 30`), not the scheduled runs' 3, so it shows what is open now; a re-run of `first-run` after tuning does the same. Warnings about missing optional AI features are fine here. **Use exactly that command for the first run**, not `./run_job_search.sh`: the wrapper also turns on the AI review, Notion and alerts once they are set up. (`--check` suggests the right one: the first-search command until a search has run.)

The search streams over a million job-board rows and takes several minutes. Run it in the background with its output in a log as above (or with a long timeout), check the log now and then, and don't kill it and start over. It succeeded when the log ends with `Pipeline complete.` and `data/digest.html` exists. Then open the digest (`open` on macOS, `xdg-open` on Linux, `explorer.exe "$(wslpath -w data/digest.html)"` on WSL) and go through the top matches with the person.

**Zero or few matches is common on a first run. Find out why before changing anything:** with fewer than 5 matches the run prints the rules that dropped the most postings, `data/evaluated_jobs.json` lists each rule under `dropped_by_rule` with its count and up to 3 example postings with the reason, and `uv run job-search --explain 'URL'` traces one posting through every rule. The usual causes are a title spelling or word order the config doesn't have ("Software Engineer, Fullstack"), and too few skills, which leaves good postings just under the 55% score floor. Show the person the dropped postings and the reasons, then adjust the config with them, rather than the code. A `429` (rate limited) from a job board is normal: it pauses that board for a while and the other sources carry on. LinkedIn is off by default and not recommended (its User Agreement forbids scraping, and it blocks within a query or two), so don't add it to `sources.searches`; for LinkedIn roles, point the person to LinkedIn's own job-alert emails.

### Tuning titles, skills and cities

Each title lives in four fields that must stay in step (`sources.search_terms`, `titles.target_patterns`, `titles.strong_target_patterns` and `titles.hn_role_pattern`), as escaped regexes; a city lives in `location.local_metro_patterns`, `location.jd_local_metro_pattern` and `sources.searches`. Don't edit those by hand. Let setup do it, showing the change first:

```bash
uv run job-search setup --add-titles "Software Engineer Full Stack" --dry-run   # prints the updated config
uv run job-search setup --add-titles "Software Engineer Full Stack"             # writes it, keeps config.json.bak
uv run job-search setup --add-skills "PostgreSQL, GraphQL"                      # core_strengths + detect_stack_keywords
uv run job-search setup --add-nearby "Round Rock"                               # needs a local city already set
uv run job-search setup --whole-state                                           # any job in the local city's state
```

A hand-written `hn_role_pattern` or `jd_local_metro_pattern` is left alone, with a note to update it yourself. Local city names get `location.local_metro_exclude_patterns` entries so they don't match a same-named city in another state ("Portland" for Portland, OR skips "Portland, ME"); a nearby city in another state needs its state after it (`--add-nearby "Vancouver, WA"`), or it is treated as being in the home state. Removing a title or skill still means editing `config.json`: remove it from every field above.

**Which changes need a new fetch.** Titles, location and the pay floor are applied in Stage 1, during the fetch, so they need a full run (several minutes; any config change also makes the next full run re-download the ATS feed instead of using its cache). Skills, scoring weights and the Stage 3 drop rules only need a re-score of the postings already fetched, which takes seconds:

```bash
uv run job-search rescore
```

### 4. Draft `candidate_profile.md` (for AI review)

The first search doesn't need this file; the AI review does. It grades every posting against it (and `--init-config` drafts settings from it), so it needs to be accurate rather than flattering. Offer it once the first search works.

1. `cp candidate_profile.example.md candidate_profile.md`, then fill in the copy, never the template. Replace every `[bracketed]` placeholder; the notes in `<!-- -->` comments are never sent to the reviewer and can stay or go. An unedited copy is not used: the AI review stays off until it changes.
2. Draft it from the person's resume or answers. Use only facts they gave you: no invented accomplishments, numbers or years.
3. **"Skills / domains with NO experience"** matters most and is easiest to get wrong. A missing skill on a resume is not proof they lack it. Draft the list, then ask the person to confirm each item.
4. Ask them to read the whole profile, especially the years per skill, the level target and the hard blockers. Editing the profile later is fine: it makes cached reviews out of date and they are redone on the next run.

### 5. Optional: a fuller config from the profile

`uv run job-search --init-config` (optionally with up to 3 posting URLs the person would want) has the AI reviewer's CLI draft career-specific settings into `config.draft.json`. It never touches `config.json`. Go through the draft with the person and copy over only what they agree to.

### 6. Before turning on AI review, Notion or alerts

- **AI review** sends the profile and job details to the person's AI CLI provider and uses their subscription or account. Tell them that and point them to the spending caps in [Configuration](docs/configuration.md#ai-review-spend-and-caps) before running without `--no-llm-review`. By default a run reviews at most 30 postings (`llm_review.budget.max_reviews_per_run`); every other cap is off.
- **Notion and ntfy** need tokens in `.env`. The person adds secrets themselves: never ask them to paste a token into the chat, and never write one into a tracked file. See [Outputs](docs/outputs.md). Once the token is in place and they have shared a page with the integration, `uv run job-search notion-setup --parent 'PAGE LINK'` creates the database and saves its ID; every run creates another one, so run it once. If they copy `.env.example`, tell them to uncomment only the lines they use: every line ships commented out, and a line left at its example value is ignored (`--check` warns about it). An ntfy topic is public, so it needs a long, random name.
- **Scheduling** with cron is in the README ([Cron](README.md#cron)). Set it up only if they ask. If `--check` warns that cron would not find the AI CLI, set its full path in `llm_review` (`claude_path`, `codex_path` or `agy_path`).

## Changing the code

- Run `uv run python -m unittest discover -s tests -b`, `uv run ruff check .` and `uv run mypy` (which checks `core/`) before proposing a change. CI runs all three on Python 3.13 and 3.15.
- A change that alters behavior comes with a test that fails without it.
- Keep the docs in step with the code: the README, `docs/` and `config.example.json` (a test checks the template against `core/defaults.py`).
- [`docs/files.md`](docs/files.md) says what each file does. In short: `sources/` fetches and pre-filters (Stage 1), `scrape.py` fetches descriptions (Stage 2), `evaluate.py` applies the drop rules and keyword score in `rules/` (Stage 3), `review.py` runs the AI review with the parts in `ai/` (Stage 4), `outputs/` writes the digest, Notion, Obsidian and text file, `pipeline.py` runs them in order, and `commands/` holds the side tools (setup, `--check`, `--explain`, `--init-config`, calibration). `__main__.py` routes `setup` and `--check` before importing `pipeline.py`.
- Log problems with the module's `log` (`core/log.py`) and print only what the command is for. In a broad `except`, use `log_failure` from `core/http.py`.
- **Config is read once, at import**, from `$JOB_PIPELINE_CONFIG` (else `config.json`), and many modules compile its regexes at import time. So every new test module must `import _fixture_config` before any pipeline import, or it raises; see [`tests/_fixture_config.py`](tests/_fixture_config.py). To test a different setting, patch the module-level value it was read into, or run a subprocess with its own `JOB_PIPELINE_CONFIG`.
