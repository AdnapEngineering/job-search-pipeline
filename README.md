# Job Search Pipeline

[![CI](https://github.com/AdnapEngineering/job-search-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/AdnapEngineering/job-search-pipeline/actions/workflows/ci.yml)

Searches over a million job postings, throws out the ones that don't fit you and hands you a short list of the rest. It runs on your own computer, on a schedule if you like, and works for any career.

Each run writes a page like this one, which uses made-up data. No account is needed to read it:

![The HTML digest: stat tiles, search and filters, and match cards with Match %, AI verdict, reason, gap chips and badges, grouped into new this run, still open and earlier](docs/digest.png)

## What it does

- **Searches widely.** It reads job boards from more than 20,000 companies, plus Indeed, Glassdoor (optional), Remote OK, Jobicy, Himalayas, We Work Remotely and Hacker News's monthly hiring thread.
- **Applies your rules.** Location, title, pay, years of experience and skills you don't have are settled by plain rules, and any posting can be traced through them to see why it was dropped.
- **Has AI read the best ones**, if you want it to. Claude Code, Codex or Antigravity (`agy`) grades each match against a profile you write.
- **Sends matches where you'll see them:** the page above, Notion, Obsidian or a text file, with an optional phone notification.
- **Keeps your details private.** Your settings, profile and results stay on your computer and out of git. Searches send your job titles and location to the job sites, and the AI review sends your profile to the AI service you choose.

## How it works

```
fetch and filter ──▶ get full descriptions ──▶ rules and score ──▶ AI review ──▶ digest, Notion, Obsidian, phone
  1M+ postings        only the new ones          your skills        optional
```

The cheap steps run first, so the AI only sees the few postings that got through everything else. By default it reviews at most 30 a run.

The AI doesn't get the last word on the score. It grades each posting on a 12-point rubric and has to quote the posting to back up its top evidence grade. Python checks that the quote is really there, lowers the grade if it isn't, and works out the final score itself.

Postings are text from strangers, so they're treated that way. Each one is fenced off in the prompt, and the Claude Code and Antigravity reviewers run with no access to files, commands or the web. Codex runs in a read-only sandbox.

[How it works](docs/how-it-works.md) has all five stages and how scores are calculated.

**Built with** Python, uv, pandas, aiohttp, Beautiful Soup and JobSpy. More than 690 tests run on every pull request.

## Run it

You need Git and [uv](https://docs.astral.sh/uv/getting-started/installation/), which downloads Python for you. On Windows, use WSL. [Setup](docs/setup.md#install-git-and-uv) has the steps for each system.

```bash
git clone https://github.com/AdnapEngineering/job-search-pipeline.git
cd job-search-pipeline
uv sync
uv run job-search setup        # asks for your titles, skills, location and pay
uv run job-search --check      # checks the setup; warnings about AI are fine for now
uv run job-search first-run    # searches the last 30 days
```

The first search takes several minutes. When it prints `Pipeline complete.`, open `data/digest.html` in your browser. It doesn't need Notion, an AI account or notifications.

Getting only a few matches is common the first time. The run shows which rules dropped the most postings, and [adding a few titles and skills](docs/setup.md#if-you-get-few-matches) usually fixes it. The guided setup is for searches in the US, and other countries need [a few more settings](docs/configuration.md#location-rules).

**Using an AI coding agent?** Open the folder in Claude Code, Codex or another agent and ask it to set up your search. [`AGENTS.md`](AGENTS.md) walks it through the same steps.

### After the first search

- **Turn on the AI review** by writing a [`candidate_profile.md`](docs/configuration.md#candidate_profilemd). It uses your AI tool's own sign-in, with [spending caps](docs/configuration.md#ai-review-spend-and-caps) you can set.
- **Send matches to [Notion](docs/outputs.md#notion) or [Obsidian](docs/outputs.md#obsidian).**
- **[Run it on a schedule](docs/setup.md#scheduled-runs)** with cron and `./run_job_search.sh`, which uses everything you've turned on.

| Command                             | What it does                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------- |
| `./run_job_search.sh`               | A full run, with the AI review and every output you've set up                         |
| `uv run job-search rescore`         | Scores the postings you already have again, in seconds, after a change to your skills |
| `uv run job-search --explain 'URL'` | Shows why a posting was dropped or scored as it was                                   |
| `uv run job-search dismiss 'URL'`   | Never shows a role or its reposts again                                               |
| `uv run job-search watch 'URL'`     | Checks a company's own job board on every run                                         |
| `uv run job-search sources`         | Shows what each source has brought in, and which to drop                              |
| `uv run job-search outcomes`        | Shows which kinds of application led to interviews                                    |

[Usage](docs/usage.md) has the rest.

## More detail

- [Setup](docs/setup.md): installing, tuning a first search, secrets, schedules and updating
- [Configuration](docs/configuration.md): every setting, location rules, and the AI review and its costs
- [How it works](docs/how-it-works.md): the five stages and the scoring
- [Outputs](docs/outputs.md): Notion, Obsidian, the text file and the digest page
- [Usage](docs/usage.md): every command and flag, and why a posting was dropped
- [Data sources](docs/data-sources.md): where postings and descriptions come from
- [Development](docs/development.md) and [Files](docs/files.md): tests, and what each file does

## Credit

The company job boards come from Riley Dorrington's [job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator) (MIT), which indexes over a million open postings from Greenhouse, Lever, Ashby, Workday and other boards and publishes them daily to [job-board-data](https://github.com/Riley-Dorrington/job-board-data). If this pipeline helps you, give that project a star.

## License

[MIT](LICENSE)
