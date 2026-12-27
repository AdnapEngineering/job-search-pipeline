# Outputs: Notion, Obsidian, text, HTML and notifications

[← README](../README.md)

When one output fails (a rejected token, a missing vault, or none of the new roles getting through), the others are still written. The failure is in the alert and at the top of the HTML digest, the run ends with exit code 1, and the roles it missed are tried again on the next run. When only some roles don't get through, they are in the log and are tried again too.

## Notion

Notion is optional (see [Obsidian](#obsidian) and [other platforms](#without-notion)). To use it:

1. Create an integration at [notion.so/my-integrations](https://www.notion.so/my-integrations) and copy its secret into `NOTION_TOKEN`.
2. Pick or create a Notion page to hold the database and share it with the integration: open the page, choose **••• → Connections** and add your integration. Skipping this is the usual cause of 404 errors.
3. Create the database on that page. Copy the page's link and keep the quotes around it:

   ```bash
   uv run job-search notion-setup --parent 'https://www.notion.so/Your-Page-0123456789abcdef0123456789abcdef'
   ```

   This creates a "Job Prospects" database with every property below and saves its ID as `notion.database_id` in `config.json` (the previous version is kept in `config.json.bak`). If an ID is already set there, the new one is only printed; add `--save` to switch to it. Each run creates another database, so run it once. `NOTION_DATABASE_ID` in `.env` wins over `config.json`, so leave it unset or update it.
4. Run `uv run job-search --check`. It confirms the token works, the database is reachable, and every property the sync needs exists with the right type.

**Using a database you already have.** Put its ID (the 32 characters in its URL) in `NOTION_DATABASE_ID` or `notion.database_id`, share it with the integration the same way, and run `uv run job-search notion-setup --check`. It changes nothing: it lists each property that is missing or has the wrong type, and how to fix it. The names must match exactly; any other properties are left alone:

| Property | Type |
| :--- | :--- |
| `Company & Stage` | Title |
| `Role Title & Compensation` | Text |
| `Location` | Text |
| `Why It Matches` | Text |
| `Match %` | Text |
| `Link` | URL |
| `Date Posted` | Date |
| `Originally Posted` | Date (optional) |
| `Applied` | Checkbox (optional) |
| `Not a Match` | Checkbox (optional) |
| `Mismatch Reason` | Text (optional) |

The first run also adds a run-summary Callout below the database on its parent page, and remembers it in `notion.summary_block_id`. Later runs update it in place. If you delete it, the next run adds a new one; a temporary Notion error just skips that run's update, so it never leaves a stale second Callout.

`Date Posted` is the day the pipeline found the role, and `Originally Posted` is the day the employer posted it, which can be months earlier. It stays empty when no source gives a date; see [Posting dates](data-sources.md#posting-dates).

Without the optional `Originally Posted` column, the first page Notion refuses for it is sent again without it, and the rest of the run leaves it out.

**When Notion doesn't confirm a page.** After a timeout, a dropped connection or a server error (5xx), the page may or may not exist. The role is noted in `data/notion_pending.json`, and the next run searches the database for its `Link` before creating anything. If the page is there, the role counts as synced; if not, the page is created; if the search fails, the role waits for another run. After 7 days without an answer the page is created without the search. Keep the `Link` column as the pipeline wrote it, since the search needs an exact match.

**Roles at companies you already applied to.** Tick a row's optional `Applied` checkbox when you apply. On every run with Notion on, the pipeline reads the ticked rows and remembers their companies in `data/applied_companies.json`, so it still knows after you delete the row. A later role at one of those companies is still synced, but its `Why It Matches` starts with `[Applied at this company before]`, so you can check the earlier application first. When one name only starts with the other ("Hooli UXR" and "Hooli"), it may be a different employer, so the tag adds the name it matched: `(possible match: Hooli)`. Companies you applied to outside the pipeline can be listed in `companies.applied_companies`.

**Roles you turn down.** Tick a row's optional `Not a Match` checkbox, and say why in `Mismatch Reason` if you like. Every run with Notion on saves the ticked rows and reasons in `data/not_a_match.json`, so you can delete the row afterwards. A reason you add or change later is picked up while the row is still there. [`job-search outcomes`](usage.md#what-came-of-your-applications) shows them beside the roles you applied to. They change no score and drop no role, and unticking a row doesn't remove a saved one. [Obsidian](#obsidian) notes have the same two fields, and [`job-search dismiss`](#html-digest) does this for any output.

To follow each application through its stages, and see which kinds lead to interviews, keep an [application tracker](usage.md#what-came-of-your-applications); `notion-setup --tracker` creates one.

## Obsidian

Instead of (or as well as) Notion, the pipeline can write each new match as a note in an Obsidian vault. The vault is just a folder, so Obsidian doesn't need to be running, and the notes sync like any others (Obsidian Sync, iCloud, Syncthing, git).

Turn it on in `config.json`, or set `OBSIDIAN_VAULT` in `.env` in place of `vault_path`:

```json
"obsidian": {
  "enabled": true,
  "vault_path": "~/Documents/MyVault",
  "folder": "Job Prospects",
  "summary_note": "Job Search Run Summary",
  "tag": "job-prospect"
}
```

Or per run: `./run_job_search.sh --obsidian-vault ~/Documents/MyVault`. For Obsidian only, also leave Notion unset (see below) or pass `--no-notion`.

Each match at or above `--min-score` becomes `<folder>/<Company> - <Title>.md`. Its frontmatter holds the same fields as the Notion database, shown as Obsidian Properties:

```markdown
---
company: "Example Corp"
role: "Senior Specialist"
location: "Remote"
match: 92
link: "https://example.com/jobs/123"
date_added: 2026-11-16
originally_posted: 2026-11-12
status: Prospect
applied: false
not_a_match: false
mismatch_reason: ""
tags:
  - job-prospect
---

## Why It Matches

APPLY: Strong skill alignment (keyword score 85%)
```

Change `status` or add your own notes freely: an existing note is never overwritten.

**Roles at companies you already applied to.** Tick a note's `applied` property (Obsidian shows it as a checkbox), or set `status` to `Applied`. Every run with Obsidian on reads the notes in the folder and its subfolders and remembers those companies, just as it does for [ticked Notion rows](#notion), so a later role there starts with `[Applied at this company before]` even after you delete the note. Notes written before this property existed can use `status`.

**Roles you turn down.** Tick a note's `not_a_match` property, and say why in `mismatch_reason` if you like. It works just as in [Notion](#notion): both are saved in `data/not_a_match.json`, and the note can go. Add the two properties yourself to a note written before they existed.

To get a table like the Notion database, create a Base (or a Dataview `TABLE company, role, match, status FROM #job-prospect SORT match DESC`). Each run also rewrites `<folder>/Job Search Run Summary.md` with the same counts, top matches and recent runs as the Notion Callout (`--no-obsidian-log` skips it).

Written roles go into the same blocklists as Notion and the `.txt` export. When several outputs are on, a role is blocklisted once every one of them has it: one that fails to reach Notion is retried there next run, and no output writes it twice (the waiting roles are kept in `data/delivered.json`, next to the blocklist). The same goes for an output that is set up but skipped for one run (`--no-notion`, or `rescore`, which includes it): it gets the role on its next run. `--check` reports whether the vault folder exists and is writable.

## Without Notion

Notion is optional. If you use Obsidian, see [above](#obsidian). If you track applications somewhere else (Confluence, a wiki, a spreadsheet, a plain notes folder), turn off Notion writes and have the pipeline write matches to a text file instead.

To turn off Notion:

| Scope | How |
| :--- | :--- |
| One run | Pass `--no-notion` (skips both the database sync and the run-summary Callout; the next run without it syncs those matches). Pass `--no-notion-log` to keep the sync but skip only the Callout. |
| Permanently | Leave `notion.database_id` empty in `config.json` and don't set `NOTION_DATABASE_ID` / `NOTION_TOKEN`. Both Notion steps then skip themselves with a notice, and no token is needed. |

Matches still reach the [HTML digest](#html-digest) with no setup. To also write them to a `.txt` file, turn it on in `config.json`:

```json
"paths": { "text_export": "data/job_matches.txt" },
"text_export": { "enabled": true }
```

Or per run from the command line:

```bash
# Text file only, no Notion
uv run job-search --no-notion --txt-output ~/Documents/job_matches.txt

# Through the cron wrapper (arguments passed to the wrapper replace its default --md-output)
./run_job_search.sh --no-notion --txt-output ~/Documents/job_matches.txt --md-output data/latest_job_summary.md
```

Each run appends a timestamped block containing only matches at or above `--min-score` that haven't been output before. `Why` starts with `[Applied at this company before]` for a company you already applied to, and a `Careers page` line says what the [careers-page check](configuration.md) found:

```text
===== Job Search Run 2026-11-13 09:25 — 2 new match(es) (min score 80%) =====

[92%] Example Corp — Senior Specialist
    Location: Remote
    Posted: 2026-11-12
    Why: APPLY: Strong skill alignment (keyword score 85%)
    Link: https://example.com/jobs/123

[84%] Another Co — Target Role 1
    Location: Your City, ST
    Posted: 2026-11-11
    Why: STRETCH: Matches core work; one tool gap. Gaps: tool_b.
    Link: https://jobs.example.org/456
```

Roles are matched by `company|title`, and also by JD text plus title, so the same posting under another company name (a brand and its parent, a reposter) is one role. Notes in brackets on place, job type or requisition number ("(Remote)", "(Austin, TX)", "(Contract)") are ignored, while a team or level ("(Growth)", "(L3)") makes it a different role. Exported roles are added to the same URL and role blocklists (`data/blocklist.json`, `data/blocklist_roles.json`) that Notion sync uses, so a role is written once and reposts on other boards are skipped. If Notion or Obsidian is also active, a role is blocklisted once every active output has it, so one that fails to reach Notion is retried there on the next run without being appended to the `.txt` again (roles waiting on an output are kept in `data/delivered.json`). To re-export everything from scratch, delete those two blocklist files; that also brings back dismissed and applied roles (see [Troubleshooting](usage.md#troubleshooting)).

For other formats, `--md-output PATH` writes the full Markdown table (matches, manual reviews, AI skips, location drops, title-rule near misses, drop counts per rule), overwritten each run. `data/evaluated_jobs.json` holds the raw Stage 3 results as JSON for custom integrations.

## HTML digest

Every run writes `data/digest.html`, a single page with no external scripts that works offline. The [screenshot](../README.md#job-search-pipeline) at the top shows one. Open it with:

```bash
xdg-open data/digest.html   # Linux
open data/digest.html       # macOS
explorer.exe "$(wslpath -w data/digest.html)"   # Windows (WSL)
```

It lists matches in three groups: **New this run**, **Still open** (seen before and again now), and **Earlier** (no longer in the run because the posting closed or was already sent to Notion, Obsidian or the `.txt` export; kept for `keep_days`). A repost of a listed role under a new URL (the same company and title, or the same description) takes over the earlier card, keeping its first-seen date and a **Reposted** badge, instead of showing up as new. Each card shows the Match %, the AI verdict and reason, the gaps, how long ago the employer posted it (or "Posting date unknown"), and badges for roles open 30 days or more, [priority signals](configuration.md#priority-signals), third-party posters, roles already in Notion, Obsidian or the `.txt` export, and held reviews. A role checked on the company's careers page shows what was found there. Among equal scores, the newest posting comes first. Search, a minimum-match filter and a "hide third-party" toggle sit at the top. Below the matches are this run's AI-filtered roles, location drops, failed scrapes, title-rule near misses (roles a title pattern dropped although their keyword score would reach `strong_floor` with the points a target title earns: a title to add, or a sign the pattern is too broad) and the [drop counts per rule](usage.md#why-was-a-posting-dropped), plus source counts, source warnings and AI review spend.

**Mark applied** and **Hide** remember your choice in that browser only (local storage), and follow the role when it is reposted. To make them stick, the page lists the matching commands above the matches, with a Copy button; run them in the pipeline folder:

```bash
uv run job-search dismiss 'URL' ['URL' ...]          # never show these roles (or their reposts) again
uv run job-search dismiss 'URL' --reason 'Asks for Go'  # the same, and save why it didn't fit
uv run job-search applied 'URL' ['URL' ...]          # the same as dismiss, and remember the company as applied to
uv run job-search dismiss --undo 'URL'               # let a role come back (applied --undo also forgets the company)
```

Both add the role's URL and its `company|title` and description keys to the blocklists, so every later run and every output skips it, and save the choice in the match store, so the digest shows it in every browser. A dismissed role is also saved as turned down for [`job-search outcomes`](usage.md#what-came-of-your-applications), with your `--reason` if you give one. A company marked applied tags its later roles: "Applied at … before" on the digest card, and `[Applied at this company before]` in Notion, Obsidian and the `.txt` export. Each command works on any posting URL from the digest, Notion or Obsidian; one that isn't among recent matches is blocked by URL only. The matches behind the page are kept in `paths.digest_store` (`data/digest_matches.json`), so the page keeps matches from earlier runs even though each run only finds new ones.

To open the page from your phone, serve the folder (for example `python3 -m http.server -d data 8080` on your home network, or any static host) and set `html_digest.url` to its address. The push notification then opens the digest when tapped; without a `url`, the notification shows the file path.

## Push notifications

With `NOTIFY_URL` (or `notifications.notify_url`) set, every run sends one [ntfy](https://ntfy.sh) notification. It leads with what is **new**: roles no earlier run found, plus any sent to Notion, Obsidian or the `.txt` export on this run. Its title counts the new ones at your `min_score` ("Job Search: 2 New Match(es) at 80%+"), and it lists only new roles, marking any the employer posted 30 days ago or more (`[open 3 months]`). Roles still open from earlier runs are counted on one line, not listed again, and a repost of one under a new URL is not new. A run that finds nothing new still sends, so a silent pipeline gets noticed, but titled "No New Matches" at low priority (no sound); source warnings and a skipped AI review keep high priority.

What counts as seen comes from the digest's match store (`paths.digest_store`), which is kept even when the HTML page is off, so this works with every output turned off.
