# Notes for AI agents

This file is for coding agents (Claude Code, Codex, agy and others) working in this repository. Most of it covers the common job: **helping a person set up their own job search**. Changing the code is covered at the end.

The person's settings and background stay on their computer. `config.json`, `candidate_profile.md`, `.env` and `data/` are ignored by git. Never commit them, never paste their contents into an issue, pull request or other outside service, and never put personal tuning into the Python code: it belongs in `config.json`.

## Setting up a person's search

Work through these steps in order. Ask the person whenever an answer is theirs to give; don't guess it.

### 1. Check the tools

`git --version` and `uv --version` must both work. If uv is missing, point the person to the install steps in the [README Quickstart](README.md#quickstart). uv downloads a suitable Python itself, so don't install Python separately.

The first `uv run` needs internet: it downloads Python and the dependencies into `.venv`. If it fails with a DNS or connection error, your sandbox is probably blocking the network. Ask the person to allow network access for that command, or to run `uv sync` once themselves, then carry on. After that, setup works offline.

### 2. Write `config.json` with setup

Setup can run without prompts. Ask for all six answers **before** the dry run, including the optional ones the person didn't mention (pay and years especially): an omitted flag means "no limit", which they may not intend.

| Flag | What to ask | If they have no answer |
| :--- | :--- | :--- |
| `--titles` | Job titles they want, as postings write them (comma-separated) | Required |
| `--skills` | At least 3 skills, as postings write them | Required |
| `--city` | A US city and state for local jobs, e.g. `"Austin, TX"` | Omit: remote only |
| `--nearby` | Nearby city names without the state | Omit |
| `--min-salary` | Minimum annual salary in USD | Omit: no minimum |
| `--max-years` | The most years of experience a job may ask for | Omit: no limit |

You can suggest titles and skills from a resume the person gives you, but confirm them before writing. Never infer pay or years.

- **Titles match as exact phrases.** "Fullstack Software Engineer" does not match "Full Stack Software Engineer" or "Full-Stack Engineer". Offer the common spellings and shorter forms of each title and include the ones the person agrees to. A longer title still matches ("Senior Fullstack Software Engineer" matches "Fullstack Software Engineer").
- **Skills drive the score.** Three is the minimum, not a good number: suggest 6-10 specific skills as postings write them (frameworks, tools, domains), not only languages.
- Fix obvious typos and plurals ("Typscript", "Engineers") and tell the person what you changed.

Show the result first, then write it:

```bash
uv run python -m job_search_pipeline.commands.setup --titles "Product Manager, Project Manager" \
  --skills "planning, SQL, budgeting" --city "Austin, TX" --nearby "Round Rock, Cedar Park" \
  --min-salary 90000 --max-years 8 --dry-run      # prints the config, writes nothing
uv run python -m job_search_pipeline.commands.setup --titles ...   # same flags without --dry-run
```

Setup exits with `2` and a message on bad input, and `1` if a config already exists. **It never replaces an existing config, and neither should you:** if one exists, tell the person and ask whether to keep it, edit it, or move it aside themselves. Setup is for US-based searches; for other countries, see [Location rules](docs/configuration.md#location-rules).

### 3. Check it and run a first search

```bash
uv run python -m job_search_pipeline --check
uv run python -m job_search_pipeline --no-notion --no-llm-review --no-notify
```

Do this before the profile: the first search needs no profile, no AI and no accounts, so the person sees real matches within minutes. Warnings about missing optional AI features are fine here. Then open `data/digest.html` (`open` on macOS, `xdg-open` on Linux, `explorer.exe "$(wslpath -w data/digest.html)"` on WSL) and go through the top matches with the person. The search streams over a million job-board rows and can take several minutes: run it in the background or with a long timeout, and don't kill it and start over.

**Zero or few matches is common on a first run. Find out why before changing anything:** `data/evaluated_jobs.json` lists each drop under `dropped_by_rule` with the posting and the reason, and `uv run python -m job_search_pipeline --explain 'URL'` traces one posting through every rule. The usual causes are a title spelling or word order the config doesn't have ("Software Engineer, Fullstack"), and too few skills, which leaves good postings just under the 55% score floor. Show the person the dropped postings and the reasons, then adjust the titles and skills in `config.json` ([Configuration](docs/configuration.md)) with them, rather than the code. A LinkedIn `429` (rate limited) on a first run is normal: it pauses LinkedIn for a while and the other sources carry on.

### 4. Draft `candidate_profile.md` (for AI review)

The first search doesn't need this file; the AI review does. It grades every posting against it (and `--init-config` drafts settings from it), so it needs to be accurate rather than flattering. Offer it once the first search works.

1. `cp candidate_profile.example.md candidate_profile.md`, then fill in the copy, never the template.
2. Draft it from the person's resume or answers. Use only facts they gave you: no invented accomplishments, numbers or years.
3. **"Skills / domains with NO experience"** matters most and is easiest to get wrong. A missing skill on a resume is not proof they lack it. Draft the list, then ask the person to confirm each item.
4. Ask them to read the whole profile, especially the years per skill, the level target and the hard blockers. Editing the profile later is fine: it makes cached reviews out of date and they are redone on the next run.

### 5. Optional: a fuller config from the profile

`uv run python -m job_search_pipeline --init-config` (optionally with up to 3 posting URLs the person would want) has the AI reviewer's CLI draft career-specific settings into `config.draft.json`. It never touches `config.json`. Go through the draft with the person and copy over only what they agree to.

### 6. Before turning on AI review, Notion or alerts

- **AI review** sends the profile and job details to the person's AI CLI provider and uses their subscription or account. Tell them that and point them to the spending caps in [Configuration](docs/configuration.md) before running without `--no-llm-review`.
- **Notion and ntfy** need tokens in `.env`. The person adds secrets themselves: never ask them to paste a token into the chat, and never write one into a tracked file. See [Outputs](docs/outputs.md).
- **Scheduling** with cron is in the README ([Cron](README.md#cron)). Set it up only if they ask.

## Changing the code

- Run `uv run python -m unittest discover -s tests` and `uv run ruff check .` before proposing a change. CI runs both on Python 3.13 and 3.15.
- A change that alters behavior comes with a test that fails without it.
- Keep the docs in step with the code: the README, `docs/` and `config.example.json` (a test checks the template against `defaults.py`).
- [`docs/files.md`](docs/files.md) says what each file does.
