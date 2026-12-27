# Usage: commands, flags, tracing drops and troubleshooting

[← README](../README.md)
## Commands

A command goes first, before any flags (`uv run job-search --help` lists them too).

| Command | What it does |
| :--- | :--- |
| `setup` | Create `config.json` from guided questions, or extend it (`--add-titles`, `--add-skills`, `--add-nearby`); see [Configuration](configuration.md). |
| `first-run` | A search of the last 30 days with Notion, the AI review and the push notification off: `--no-notion --no-llm-review --no-notify --lookback-days 30`. |
| `rescore` | Re-score the postings already fetched, in seconds, after a skills or scoring edit: `--skip-fetch --skip-scrape --no-notion --no-llm-review --no-notify`. |
| `notion-setup --parent PAGE` | Create the Notion database on a page shared with your integration and save its ID (`--save` replaces one already set); `--tracker` creates an application tracker for `outcomes` instead; `notion-setup --check` lists what an existing database is missing. See [Notion](outputs.md#notion). |
| `dismiss URL ...` | Never show these roles, or their reposts, again; `--reason TEXT` saves why they didn't fit; `--undo` lets them back. See [HTML digest](outputs.md#html-digest). |
| `applied URL ...` | The same as `dismiss`, and remember each company as applied to; `--undo` reverses both. |
| `watch URL ...` | Check a company's own job board (Ashby, Greenhouse, Lever or Workday) on every run; with no URL, list the watched companies; `--remove NAME` stops. See [Company watchlist](data-sources.md#company-watchlist). |
| `sources [--runs N]` | What each source brought over the last N runs (default 14): rows, rows kept, matches, matches at your score bar, APPLY verdicts, and runs it was blocked or cooling down, with a note on any source that returns nothing, is nearly always blocked, or brings rows but no matches. Read from `data/source_history.json`, which every run that fetches adds to. |
| `outcomes [--since DATE]` | Which kinds of application led to interviews, from your own Notion tracker; `--reached COMPANY STAGE` notes a stage the tracker no longer shows. See [What came of your applications](#what-came-of-your-applications). |

`first-run` and `rescore` take the flags below as well, for example `uv run job-search rescore --min-score 70`.

## Flags

| Flag | Description |
| :--- | :--- |
| `--check` | Check the setup and exit without running (same as `uv run python -m job_search_pipeline.commands.check`); it runs before the pipeline modules load, so a config pattern that is not a valid regex is reported by key instead of crashing; see [Checking the setup](setup.md#checking-the-setup). |
| `--explain URL` | Trace one posting through the Stage 1 filters, every Stage 3 rule and the score breakdown, then exit; see [Why was a posting dropped?](#why-was-a-posting-dropped). `--title`, `--company` and `--location` fill in a posting the pipeline has not seen; `--rescrape` fetches its description again. |
| `--calibrate` | Replay the current Stage 3 rules and keyword score over the postings the AI reviewer has already graded, with no LLM calls, then exit; see [Tuning the rules against past reviews](#tuning-the-rules-against-past-reviews). |
| `--auto-calibrate` | Run the 3-stage calibration agent workflow (**Mine → Propose → Replay & Verify**) against cached AI reviews, write `config.calibrated.json`, then exit; `--calibrate-output PATH` writes elsewhere, `--holdout FRACTION` sets the share of reviews kept from the agent for verification (default 0.3), and `--apply` updates `config.json` in place once verified. |
| `--triage-model MODEL` | Run Stage 4 AI review as a two-pass fleet: `MODEL` (overrides `llm_review.triage_model`) screens all candidates in parallel for hard blockers in Pass 1 before the primary `llm_review.model` runs deep rubric grading on survivors in Pass 2. |
| `--init-config [URL ...]` | Draft the career-specific settings from `candidate_profile.md` (and up to 3 sample postings) with the AI reviewer's CLI, write them to `config.draft.json`, then exit; see [Your config and profile](setup.md#your-config-and-profile). `--init-output PATH` writes elsewhere; `--force` overwrites an existing file there. |
| `--lookback-days N` | Look back `N` days for postings this run, instead of `sources.lookback_days`: what a first search (30 days) or a run after a long break needs. The postings it finds are kept for `N` days, through later re-scores and AI reviews, even when the runs after it look back less far. |
| `--skip-fetch` | Skip Stage 1 (`sources/filter.py`) and reuse `data/filtered_jobs.json`. |
| `--skip-scrape` | Skip Stage 2 (`scrape.py`) and reuse `data/enriched_jobs.json`. |
| `--no-llm-review` | Skip Stage 4 (`review.py`) and keep Stage 3 keyword scores. |
| `--no-notion` | Skip syncing matches to Notion. |
| `--no-notion-log` | Skip updating the Notion parent-page Callout summary block. |
| `--obsidian-vault PATH` | Write new matches as notes in the Obsidian vault at `PATH` (overrides `obsidian` in `config.json`). |
| `--no-obsidian` | Skip the Obsidian notes even when enabled in `config.json`. Cannot be combined with `--obsidian-vault`. |
| `--no-obsidian-log` | Write the Obsidian notes but skip rewriting the run-summary note. |
| `--no-notify` | Skip sending the `ntfy` push notification. |
| `--min-score INT` | Minimum Match % to sync to Notion / Obsidian / export to `.txt` (defaults to `skills_and_scoring.min_sync_score`, `80`). |
| `--review-min-score INT` | Minimum Stage 3 keyword score to send to LLM review (defaults to `55`). |
| `--md-output PATH` | Write a Markdown summary table of matches, manual reviews, and skips to `PATH`. |
| `--txt-output PATH` | Append new qualified matches to `PATH` (overrides `text_export` in `config.json`). |
| `--no-txt-export` | Skip exporting matches to a `.txt` file even when enabled in `config.json`. Cannot be combined with `--txt-output`. |
| `--html-output PATH` | Write the HTML digest to `PATH` (overrides `html_digest` in `config.json`). |
| `--no-html` | Skip the HTML digest even when enabled in `config.json`. Cannot be combined with `--html-output`. |

The terminal shows each stage, skipped steps, source counts and warnings. Source counts are rows that passed each
source's filters **before deduplication**, so they can add up to more than the combined total. The JobSpy total counts
unique URLs across its configured sites; final deduplication happens when the sources are merged. The Evaluate
counts add up to the jobs evaluated: top matches, manual reviews, duplicate copies of a role merged into one, and
rule drops.

## Examples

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

## Why was a posting dropped?

Every run counts what each deterministic rule dropped: the Stage 1 pre-filters per source (title, location, company, pay and, for LinkedIn/Indeed/Glassdoor, the keyword gate) and every Stage 3 rule (seniority, title, feed location, missing JD location, `hard_exclude_skills`, `avoid_keywords`, `conditional_require_any`, clearance, language, `specialty_reject_rules`, `max_min_yoe`, `max_min_secondary_yoe`, `off_center_role_check`, `max_senior_role_years`, scoring under `secondary_floor`, and `jd_logistics`). The HTML digest shows this as a collapsed **Dropped by deterministic rules** table, and `--md-output` as a collapsible section, each with the count per rule and an example posting with the exact phrase that matched. A rule dropping far more than you expect is the first place to look when matches dry up. Title rules run before scoring, so both also list, collapsed, the Stage 3 title drops that would have been strong matches with the 20 points a target title earns, with the pattern that fired (a run with fewer than 5 matches prints the top five too): a fitting role there (say `\bembedded\b` dropping "Fullstack Engineer - Embedded Payments") means the pattern is too broad. Stage 3 counts cover every posting in the lookback window, so a posting is counted again on each run it stays in the window. Stage 1 leaves out the ATS feed's rows older than `lookback_days`, which are most of the feed's archive.

To see exactly why one posting was dropped or scored as it was:

```bash
uv run job-search --explain 'https://jobs.lever.co/acme/123'
```

It shows when the role was posted and first seen, then prints each Stage 1 filter and Stage 3 rule with ✓ or ✗ and what matched, then the score line by line (base, title credit, each core strength and domain term with its points, each penalty), the tier it lands in, and any [priority signals](configuration.md#priority-signals) that send it to the AI review anyway. For a dropped posting it also shows what it would have scored without the rule that dropped it, which tells you whether loosening that rule would let a good match through. A posting that passes goes on to the blocklist and review-floor checks. The posting's company, title and location come from `data/enriched_jobs.json` or `data/filtered_jobs.json` when the pipeline has seen it; for a new one the company is guessed from the URL and `--title` / `--location` fill in the rest. Quote the URL, since shells treat `?` and `&` specially. It reads your current `config.json`, so you can edit a rule and run it again to see the effect.

## What came of your applications

A high Match % only says a role fits. To see which kinds of role get you interviews, keep a Notion database with one row per application, and let the pipeline compare it with the roles it sent you:

**If you don't have one,** create it on a page you have shared with your integration:

```bash
uv run job-search notion-setup --parent 'https://www.notion.so/Your-Page-0123456789abcdef0123456789abcdef' --tracker
```

This makes an "Application Tracker" database with a company, role, stage, source, applied date and referral property, using the stage names in your config, and saves its ID as `outcomes.tracker_database_id`. Add a row for each application and keep its stage up to date. Each run creates another database, so run it once.

**If you already keep one,** connect it:

1. It needs a property for the company and one for the stage. A role title, an applied date, how the application started and a referral checkbox are optional.
2. Share it with the same integration as the results database (database **••• → Connections**).
3. Put its ID in `config.json`, with your own property and stage names where they differ from the defaults:

```json
"outcomes": {
  "tracker_database_id": "0123456789abcdef0123456789abcdef",
  "properties": {"role": "Position"},
  "interview_stages": ["Phone screen", "Onsite", "Offer"]
}
```

```bash
uv run job-search outcomes                      # every application
uv run job-search outcomes --since 2026-10-01   # from a day on
```

It counts interviews, rejections and applications without a reply after `no_reply_days` (21), by how the application started, role type (your `titles.primary_role_groups`) and referral. For applications that match a role the pipeline sent you, it also groups by Match %, how old the posting was, [priority signals](configuration.md#priority-signals) and source. A group with fewer than `min_group` (10) decided applications shows its counts but no rate: one answer would change it too much to mean anything.

- **The tracker is only read, never changed.** With Notion on, every run also notes each application's interview stage in `data/tracker_stages.json`, so a later "Rejected" doesn't hide that you got a screen. For one that was rejected before you set this up, note it yourself: `uv run job-search outcomes --reached "Acme" "Phone screen"` (add `--role "growth"` when the company has several rows).
- **Roles sent** are recorded from now on in `data/synced_roles.jsonl` with their scores, grades, posting date, source and text, whether or not you use a tracker. An application is matched to one by company and title, so one you found elsewhere is only counted in the first tables.
- **Roles you turned down** (ticked as not a match in [Notion](outputs.md#notion) or [Obsidian](outputs.md#obsidian), or [dismissed](outputs.md#html-digest)) are counted by Match %, beside the roles from the pipeline that you applied to, with your latest reasons. If most of what you turn down sits just above `min_sync_score`, a higher cutoff may save you time. This part works without an application tracker.
- `cold_sources` names the values of the source property that mean you applied without a contact. The breakdowns after the first use only those, because someone who was contacted by a recruiter has already passed the first step.

## Tuning the rules against past reviews

Every AI review is cached with its grades, so the reviews you have already paid for can tune the free Python rules:

```bash
uv run job-search --calibrate
```

It matches each cached review to its posting, which is kept in `data/reviewed_postings.json` after it leaves the fetch window (a review whose posting wasn't kept is left out), and prints:

- **Keyword score vs. verdict:** APPLY / STRETCH / SKIP counts per 10-point band. If the verdicts don't improve as the score rises, the keyword score is a poor review floor; the lowest score of any APPLY or STRETCH says how low `min_review_score` can go without losing them (roles reviewed for their [priority signals](configuration.md#priority-signals) are left out of that figure, since their score didn't matter). Reviews only exist above the floor in use when they ran, so to learn about the band below it, lower `secondary_floor` and `min_review_score` for a while.
- **Hard rules that would drop reviewed postings today:** a rule that drops a role the reviewer rated APPLY or STRETCH is too strict (useful after editing `config.json`).
- **Penalties:** how often each `hard_ask_penalties`, `penalized_keywords`, optional excluded skill or years penalty fires on APPLY, STRETCH and SKIP roles. A penalty that fires almost only on skips could be a hard rule; one whose skip share is at or below the overall rate is costing good roles points.
- **Skips no rule touched:** the reviewer's blockers for skipped roles that passed every rule and drew no penalty, the candidates for new `hard_exclude_skills`, `hard_ask_penalties` or `penalized_keywords` entries.

This matters most on a small AI budget (`llm_review.budget`) or none: a few runs with the review on build the labels, and rules tuned against them keep fewer poor matches in the review queue, or in the output when it runs with `--no-llm-review`.

### Automated rule calibration and Antigravity workflows

To let an agent propose and verify rule updates automatically from your cached reviews:

```bash
uv run job-search --auto-calibrate
uv run job-search --auto-calibrate --apply   # write verified updates directly to config.json
```

`--auto-calibrate` mines false-negative gates (rules that dropped `APPLY` or `STRETCH` postings) and uncaught `SKIP` blockers, asks the configured AI reviewer CLI for minimal `config.json` changes, validates every regex and type, and **replays Stage 3 in memory**. The cached reviews are split per verdict first: the agent only sees telemetry from the training share, and 30% (`--holdout`) is held back. A proposal is rejected if it would drop more `APPLY` or `STRETCH` roles across all reviews, or if it does not cut uncaught `SKIP`s or dropped roles on the holdout, so rules that only fit the postings the agent saw never get written. With too few reviews the holdout may have nothing to measure, and the run says so. Otherwise the verified config is written to `config.calibrated.json` (or `config.json` with `--apply`).

When running inside **Antigravity**, two dynamic `run_workflow` scripts in [`workflows/`](../workflows) orchestrate parallel agent fleets directly. Their agents read job postings with the tools and permissions of your session; see [AI reviewer](configuration.md#ai-reviewer) first:

- [`workflows/auto_calibrate_workflow.py`](../workflows/auto_calibrate_workflow.py): Fans out parallel specialist agents (**Skills & Exclusions Specialist** and **Title & Experience Gates Specialist**) with structured JSON schemas, replays the merged config against cached reviews with the same holdout and gate, and runs the unit test suite before writing `config.calibrated.json`.
- [`workflows/tiered_review_workflow.py`](../workflows/tiered_review_workflow.py): Runs Stage 4 as a native two-stage Antigravity agent fleet (`flash` Pass-1 blocker triage in parallel → `inherit` Pass-2 deep 12-point rubric grading on survivors) with schema validation, updating `data/review_cache.json`, `data/evaluated_jobs.json`, and `data/digest.html`.

## Troubleshooting

**Notion returns 404 / "database not found".**
The database isn't shared with your integration: open it, choose **••• → Connections**, and add the integration. Then run `uv run job-search notion-setup --check`, which also lists missing or mistyped properties and how to fix them. See [Notion](outputs.md).

**A match shows `[AI review failed, held for retry]` or `[AI review deferred: budget cap reached, held for next run]`.**
Failed means the reviewer timed out, crashed or returned an unusable reply; deferred means a `budget` cap was reached. Either way the job is held back from Notion, Obsidian and the `.txt` export and reviewed first on the next run. See [AI reviewer](configuration.md#ai-reviewer) and [AI review spend and caps](configuration.md#ai-review-spend-and-caps).

**How do I re-sync or re-export everything from scratch?**
Delete `data/blocklist.json` and `data/blocklist_roles.json`. Every open match is then treated as new on the next run. Keep a copy of both files first, because this also:

- brings back every role you dismissed or marked applied, since those are stored in the same two files;
- adds a second Notion row for each open match that still has one, and writes it to the `.txt` export again. Existing Obsidian notes are kept, not duplicated.

To bring back a single role, use `dismiss --undo` (below).

**How do I stop a role from coming back, or mark it applied?**
`uv run job-search dismiss 'URL'` blocklists the role by URL and by `company|title` and description key, so it and its reposts are skipped from then on, whatever outputs you use. `uv run job-search applied 'URL'` does the same and remembers the company, so its later roles are tagged. The HTML digest lists these commands for the roles you marked there ([HTML digest](outputs.md#html-digest)).

**How do I let one synced or dismissed role show up again?**
Synced and exported roles go into the blocklists by URL and by `company|title` (so reposts stay out too), and deleting the Notion page or Obsidian note doesn't change that. Run `uv run job-search dismiss --undo 'URL'` (it also works for synced roles); `applied --undo` also forgets the company.

**A run stops with "Could not read ... It was left as it is".**
One of the saved lists in `data/` (the blocklists, applied companies, the watchlist, roles waiting on an output, or the AI review's spending record) is damaged, for example after a full disk. The run stops because carrying on would send every old role again, or start the day's spending cap over. Restore the file from a backup or fix its JSON; deleting it starts that list over.

**Why does a run take 15+ minutes?**
Almost all of it is the jobspy board searches (one per search term per entry in `sources.searches`, with a pause between queries to boards that block bursts, such as Glassdoor). The ATS feed takes under a minute and the JD scrape seconds. Trim `search_terms` or `searches` to speed it up.

**Is there a shorter command?**
`job-search` (run as `uv run job-search`, or directly once `.venv` is activated or after `pip install -e .`) takes the same flags as `python3 -m job_search_pipeline`. `job-search setup` runs guided setup ([Configuration](configuration.md#configjson)).

**A posting I expected never showed up.**
Run `uv run job-search --explain 'URL'`: it names the rule that dropped it, the phrase that matched, and what it would have scored otherwise. See [Why was a posting dropped?](#why-was-a-posting-dropped).

**I changed `config.json`; do I have to fetch again?**
It depends on the setting:

- **Skills, scoring and the Stage 3 drop rules:** no. `uv run job-search rescore` applies them to the postings already fetched, in seconds. To include the AI review, use `--skip-fetch --skip-scrape` instead; cached reviews are rescored under the new settings for free.
- **Titles, locations, companies, the pay floor and `sources`:** yes, run a full search. These rules run during the fetch, so a posting they dropped was never saved, and a re-score can't bring it back.

---
