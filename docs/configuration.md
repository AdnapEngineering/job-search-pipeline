# Configuration

[← README](../README.md)

## candidate_profile.md
Create it from the template first if you have not already (`cp candidate_profile.example.md candidate_profile.md`). Describe your background honestly; the AI review grades every posting against it. Editing the file makes the cached reviews out of date, so open matches are reviewed again on the next run. Include:
- Your total years of experience, and years with each core tool or skill.
- The tools, certifications and specialties you don't have.
- Specific accomplishments ("Strongest Evidence") that a well-matched job description would mirror.
- The levels you're aiming for, and anything that rules a job out.

## config.json
For a US-based first search, run `uv run job-search setup` and answer the questions; it shows a summary to confirm before saving. This creates a small config without AI, and refuses to replace an existing one (including the path selected by `JOB_PIPELINE_CONFIG`). To answer with flags instead of prompts, see `--help` (`--titles`, `--skills`, `--city`, `--nearby`, `--whole-state`, `--min-salary`, `--max-years`, `--languages`, `--dry-run`). It searches remote jobs and optionally your city, matches the title phrases you provide (every spelling of "Full Stack", "Front End" and "Back End", with spaces and punctuation between words interchangeable, and a `*` between words standing for up to three more), excludes namesakes of your local cities in other states (`local_metro_exclude_patterns`), reads a metro area ("Minneapolis-St. Paul, MN") as its cities and matches "St.", "St" and "Saint" (and Ft./Fort, Mt./Mount) alike, with `--whole-state` counts every town in your city's state as local, and sets the output score threshold to 55. It leaves state and time-zone remote restrictions off; check eligibility yourself. The starter retains the default clearance and foreign-language filters; the languages you give are written to `experience.spoken_languages`. Some sources target software jobs. To add titles, skills or nearby cities later, run `uv run job-search setup --add-titles ...`, `--add-skills ...`, `--add-nearby ...` or `--whole-state`: they update every field derived from them and keep the previous file as `config.json.bak`. For other changes, edit `config.json`, or move it aside and run setup again.

Alternatively, copy `config.example.json` and edit it, or use `--init-config` to draft settings with an AI CLI. The template [`config.example.json`](../config.example.json) lists every setting: the built-in default for the general ones, a placeholder or example for the career-specific ones (`PERSONAL_KEYS` in [`core/defaults.py`](../job_search_pipeline/core/defaults.py), which holds every default; a test keeps the two in step). Your file is laid over the defaults, so delete any setting you leave at its default: only what you change needs to be there, and later default improvements reach you. Inside a section a setting's value replaces the default whole (a list is not appended to).

| Section | What to set |
| :--- | :--- |
| `paths` | Where data files (`filtered_jobs`, `enriched_jobs`, `evaluated_jobs`, `blocklist`, `role_blocklist`, `review_cache`, `reviewed_postings`, `run_history`, `source_stats`, `llm_spend`, `text_export`, `html_digest`, `digest_store`, ...) and `candidate_profile` live. Relative paths resolve from the repository directory; `~` is expanded. |
| `sources` | `lookback_days` (how far back each run looks for new postings; `first-run` and `--lookback-days` widen it for one run), Indeed/Glassdoor `search_terms` and `searches` (`[site, location, suffix, count]`, site one of `indeed`, `glassdoor`, `zip_recruiter`, `google`, or `linkedin`, which is not recommended; see [Data sources](data-sources.md#indeed-glassdoor-and-other-jobspy-boards)), the `*_enabled` switches, the `jobicy_url` industry parameter, `himalayas_max_pages`, and the We Work Remotely `wwr_feeds` RSS list. |
| `location` | `allow_remote`, your metro (`local_metro_patterns`, `local_metro_exclude_patterns`), `home_states` / `home_timezones` for state- or zone-limited remote roles, and the foreign-place lists. See [Location rules](#location-rules). |
| `compensation` | `min_salary` (annual USD floor; `min_salary: 0` disables pay filtering), `pay_midpoint_max_cap` and `pay_midpoint_penalty`, and `pay_floor_taper_from` to soften the floor's cap.<sup>1</sup> |
| `experience` | `max_min_yoe` (most years a JD may ask), `max_min_secondary_yoe`, `reject_clearance` with `clearance_ignore_terms` (e.g. `["public trust"]`) and `clearance_obtainable_ok` (let through a clearance you would obtain later, such as "willingness to pursue security clearance", while one that must already be held still rejects), and `reject_foreign_language_req` with `spoken_languages` (languages you work in, e.g. `["spanish"]`, which never reject a posting; `"chinese"` covers Mandarin and Cantonese).<sup>2</sup> |
| `titles` | `target_patterns` (Stage 1 pre-filter), `strong_target_patterns`, `primary_role_groups` (title bonus), `primary_role_patterns`, and the lists that reject titles: `exclude_seniority_patterns`, `exclude_tech_patterns`, `exclude_role_patterns` and `soft_exclude_role_patterns`.<sup>3</sup> |
| `companies` | `exclude_companies`, `exclude_recruiters` (staffing agencies/aggregators), `allow_recruiters`, `company_aliases` (parent company → brand), and `max_roles_per_run`, the most roles from one company output in a run (default `0`, no limit). It applies to Notion, Obsidian and the text export; the HTML digest still lists every role. With `1`, a company posting nine matching roles at once gives one row, its highest scored; the others are named on that row ("Also open at this company: …") and blocklisted with it. `applied_companies` lists companies you already applied to; a new role at one of them is tagged `[Applied at this company before]` in Notion rather than dropped (rows ticked in the Notion database's optional `Applied` checkbox, and roles marked with `job-search applied`, are added automatically; see [Outputs](outputs.md#notion)). |
| `skills_and_scoring` | Skills match as whole terms. One of several words also matches hyphenated, run together or in the plural ("root cause analysis" finds "root-cause analysis", "medical device" finds "medical devices"); a single word matches only as written, so list variants such as "DFMEA" for "FMEA" yourself. `core_strengths` (with optional per-skill `core_strength_weights`), `focus_keywords` (with `focus_keyword_groups` for synonyms), `hard_exclude_skills`, `hard_ask_penalties`, `off_center_role_check`, `priority_signals` ([below](#priority-signals)), and the score floors and caps in [How scores are calculated](how-it-works.md#how-scores-are-calculated). |
| `llm_review` | `provider`, `model` and optional `triage_model` (Pass-1 blocker triage model), `rubric_descriptions` and 3–8 `calibration_examples` for your career, score caps and verdict thresholds, `hide_third_party`, spending limits in `budget` and prices in `pricing`.<sup>4</sup> |
| `url_normalization` | `aggregator_hosts` (job boards whose links are re-pointed to the employer's posting), `extra_tracking_params`, and `resolve_direct_hosts` (job boards, Glassdoor by default, whose links on roles about to be synced are looked up on the company's own Greenhouse, Lever or Ashby board and swapped for that posting; a role missing from the company's board, or listed there only in another country, keeps its link and gets a note instead, shown in every output). When the AI review is on, the same lookup first gives the reviewer the location the employer's own posting lists, ahead of the job board's label, and a cached review graded without that location is redone. The defaults suit most searches. |
| `careers_check` | Before a role is written to any output, checks it on the company's own careers page when its link doesn't already prove it. `trusted_hosts` lists the applicant tracking systems whose links are taken as the employer's own (Greenhouse, Lever, Ashby, BambooHR, Workday and others), as is a link to the company's own site. Any other link is looked up on the company's Greenhouse, Lever or Ashby board, which replaces the link when it has the role, then on its careers page. The result is a note on the role in every output: "Listed on", "Not found on" (only when a list of jobs could be read) or "Couldn't confirm". No role is dropped. Workable is left off the list, so its postings are checked too; add `workable.com` to trust them. `enabled: false` turns the check off. |
| `notion` | `database_id` (or `NOTION_DATABASE_ID`), and optionally `summary_page_id` for the run-summary Callout. `summary_block_id` is filled in automatically. See [Notion](outputs.md). |
| `outcomes` | `tracker_database_id`, the Notion database where you track applications, with its `properties` and stage names, for `job-search outcomes`. See [What came of your applications](usage.md#what-came-of-your-applications). |
| `obsidian` | `enabled`, `vault_path` (or `OBSIDIAN_VAULT`), `folder`, `summary_note` and `tag`. See [Obsidian](outputs.md#obsidian). |
| `text_export` | `enabled: true` appends new qualified matches to `paths.text_export` (`data/job_matches.txt`). |
| `html_digest` | On by default, written to `paths.html_digest` (`enabled: false` turns it off); set `title`, `keep_days` (default 30) and `url` if you host the page. See [HTML digest](outputs.md#html-digest). |

<sup>1</sup> A posting whose band tops out below `min_salary` is capped at `llm_review.blocker_cap`. With `pay_floor_taper_from` (a figure below `min_salary`), the cap instead rises in a straight line from `blocker_cap` at `pay_floor_taper_from` to 100 at `min_salary`; `0` keeps the cliff. The fetch drops a posting whose own band tops out below `min_salary`, or below `pay_floor_taper_from` when that is set below it. The cap applies to the keyword score too when the source lists the pay, so a posting it puts under `secondary_floor` is dropped without an AI review; pay named only in the description is read, and capped, by the review.

<sup>2</sup> For years of experience, a range such as "5-8+ years" counts as its lower bound, and figures quoted for another level, as "ideally"/nice-to-have, "in lieu of a degree" or about the company's own history ("for over 20 years, we...") are ignored. A clearance listed only under a preferred or "ways to stand out" section does not reject a posting, nor does a form field saying "Security clearance: none". A foreign language that is only a plus doesn't either. A `hard_exclude_skills` entry counts as optional, costing `soft_skill_penalty` instead of rejecting the posting, when it is nice-to-have, offered beside a skill you have ("Ruby or TypeScript", "a language such as Ruby or Java"), waived ("we don't require experience in our stack") or only describes the team's background.

<sup>3</sup> `primary_role_groups` give their `points` (default +20); `primary_role_patterns` boost LinkedIn/Indeed titles by 20. `exclude_role_patterns` reject a title outright; `soft_exclude_role_patterns` reject it unless it also matches `strong_target_patterns`, so there's no need to repeat them in both.

<sup>4</sup> `apply_min_score` is the Match % at which the verdict reads APPLY; leave it out to follow `skills_and_scoring.min_sync_score`, so APPLY always means "will be synced". `level_mismatch_cap` caps a role graded level 0 (under- or over-leveled), so strong skill overlap cannot lift a junior or executive role to APPLY; it defaults to 65, and 100 turns it off. `core_work_caps` does the same per core_work grade, so mostly-backend or off-target work cannot reach APPLY on requirement and domain overlap alone; it defaults to `{"0": 30, "1": 65}`, and `{}` turns it off. `hide_third_party: true` drops postings flagged as coming from a staffing agency, recruiter or aggregator, as if skipped; the default `false` only labels them. Tune `repost_similarity` too; see [AI review spend and caps](#ai-review-spend-and-caps).

### Less common settings

Most searches never need these. The defaults are in [`config.example.json`](../config.example.json) or, for career-specific ones, in [`core/defaults.py`](../job_search_pipeline/core/defaults.py).

| Setting | What it does |
| :--- | :--- |
| `sources.github_feed_enabled`, `jobspy_enabled`, `job_boards_enabled` | Turn off the ATS feed, the jobspy boards (Indeed, Glassdoor, ...) or all the public job boards at once. `remoteok_enabled`, `jobicy_enabled`, `himalayas_enabled`, `wwr_enabled` and `hn_enabled` turn off one board each. |
| `sources.hn_thread_max_age_days` | Ignore a "Who is hiring?" thread older than this many days (40). |
| `sources.chunk_concurrency` | How many ATS feed files download at once (20). |
| `sources.github_feed_manifest_url`, `github_feed_base_chunk_url`, `remoteok_url`, `hn_search_url`, `hn_item_url` | The addresses each source is read from. Change one only if the source moves. |
| `location.local_display_name` | Your city as shown on local roles, "Denver, CO". `setup --add-nearby` also reads your state from it. |
| `location.local_state_only_pattern` | Counts a feed location that names only your state ("Colorado, US") as local. |
| `location.global_eligible_pattern` | Regions that include your country ("worldwide", "North America"), so a remote role open to them is kept. |
| `experience.secondary_yoe_context_pattern`, `primary_yoe_context_pattern` | A years requirement whose text matches the secondary pattern and not the primary one ("5+ years of backend") is held to `max_min_secondary_yoe` instead of `max_min_yoe`. |
| `experience.yoe_field_terms_pattern` | The field words that make "8+ years in software" count as an experience requirement when it doesn't say "experience". Set it to your field's words. |
| `titles.generic_role_patterns`, `generic_role_required_skills` | Titles too general to earn the full title bonus ("Software Engineer"). They earn 10 points when the posting names one of the required skills (or when you list none). |
| `titles.generic_body_signal_patterns`, `generic_body_signal_min` | Phrases that show a generic title is really your target role. With at least the minimum number of mentions (2), it earns 20 points instead. |
| `skills_and_scoring.accepted_alternative_skills` | Skills you have that make an excluded one optional when offered beside it ("Ruby or TypeScript"). Empty means your `core_strengths`. |
| `llm_review.quote_match_ratio` | How much of the reviewer's evidence quote must appear word for word in the posting (0.85) for the top evidence grade. |
| `llm_review.review_version` | Change it to any new value to have every cached review redone. |
| `notion.notion_version` | The Notion API version sent with each request. |

### Which settings let more or fewer jobs through

A small config does not simply mean more jobs. Some lists only remove jobs, others are what jobs must match:

| Setting | When it is empty or short |
| :--- | :--- |
| `exclude_role_patterns`, `soft_exclude_role_patterns`, `exclude_tech_patterns`, `hard_exclude_skills`, `avoid_keywords`, `exclude_companies`, `exclude_recruiters` | More jobs: nothing is dropped for them. They start empty. |
| `exclude_seniority_patterns` (titles) | More jobs when it is `[]`, which setup writes. **Left out, it is not empty:** it drops titles with staff, principal, director, manager, managing, VP, head, architect or lead. If you write `config.json` yourself and want one of those ("Product Manager"), set this list. |
| `min_salary`, `max_min_yoe`, `home_states`, `home_timezones` | More jobs: no pay floor, no limit on years, and roles limited to other states or zones are kept. |
| `target_patterns` (titles) | Fewer jobs: only matching titles are kept. Left out, it matches "engineer" and "developer", which is wrong for most careers. |
| `core_strengths`, `focus_keywords` (skills) | Fewer jobs: they add points, so a short list leaves good jobs under `secondary_floor` (55). |
| `local_metro_patterns` (your city) | Fewer jobs: only remote roles are kept. This matters most in careers that are mostly on-site. |

Start with every form of your job title, including abbreviations ("RN", "Registered Nurse"), 6-10 skills as postings word them, and your city unless you only want remote work. Add exclusions after you see what comes through. The US-only location, security clearance and foreign language rules are on from the start.

### Priority signals

Some postings describe the work you want most without naming the skills the keyword score counts, so they fall under `secondary_floor` and you never see them. `skills_and_scoring.priority_signals` sends those to the AI review whatever their keyword score:

```json
"priority_signals": {
  "label": "Growth",
  "patterns": ["a/b test(?:s|ing)?", "\\bfunnels?\\b", "sign[- ]?ups?\\b", "\\bactivation\\b", "user onboarding"],
  "min_hits": 3
}
```

A posting counts when at least `min_hits` **different** patterns match its title or description (regular expressions, any case). Use phrases that belong to the work itself: "growth" alone also matches "career growth". Every other rule still applies (location, pay, years, excluded skills), these roles are reviewed first when a spending cap is on, and the HTML digest shows what matched. The list starts empty, which turns the rule off. Without the AI review, such a role stays in the digest at its keyword score.

### Location rules

- Set `home_states` (e.g. `["CO"]`) and `home_timezones` (any of `eastern`, `central`, `mountain`, `pacific`) to drop remote roles restricted to other states or zones ("Remote - TX", "must reside in MA, IN, or TX", "must be located in the Eastern time zone") before the LLM review. Both rules are off while the lists are empty.
- A feed location that is missing, or only names your country ("United States"), doesn't decide anything: the role is kept only when the posting itself says it is remote or in your metro. An employer's own workplace type (remote, hybrid, on-site) outranks remote or hybrid wording in the text. That type comes from the job board's own field, or from a `#LI-Remote`, `#LI-Hybrid` or `#LI-Onsite` tag in the posting.
- Feed locations such as "Home based", "Work from home" and "Any location, United States" count as remote, and a region that includes the US ("North America & Europe") does not count as abroad.
- When a job-board row links straight to the employer's Greenhouse, Lever or Ashby posting, the location given there outranks the board's label: a role the employer lists only abroad ("Spain", "Remote, EMEA/LATAM") is dropped even if the board says "San Francisco, CA". A list that also names a US place ("London; New York, NY") is kept.
- A country in brackets in a job-board title ("Developer (Mexico)") outranks the board's "Remote, USA" label.
- `foreign_places` (countries, regions, provinces) rules out a feed location or title that names one and not your country, JD residency wording ("remote within Canada", "anywhere in Australia") and a JD `Location:` line. Residency wording that lists your country too ("based in Mexico or the United States") or is part of a privacy notice doesn't count. `foreign_cities` rules out a JD `Location:` line and a feed location ("Warsaw, Remote"), unless the location also names your country, a US state or a large US city, since a city name alone can be a town in your country (Dublin, OH). Entries are lower-case regex fragments matched as whole words.
- `local_metro_exclude_patterns` sets aside a place named like one in your metro but in another state. Setup's entries catch "Portland, ME", a longer name in another state ("Rochester Hills, MI" for Rochester, MN), and the state written first ("NY - Rochester", "US-MI-Plymouth"). In a location that lists several places (separated by `;` or `|`), each is judged on its own, so "Rochester, NY; Minneapolis, MN" still counts as local.
- If you're searching from outside the US: both foreign lists default to a US-based search (shown in the template). Set `allowed_country_pattern` and `country_token_pattern` to your own country and replace both lists.

### Where the config is read from

- The pipeline reads `config.json` from the repository directory. It is your own copy of the tracked template `config.example.json` and is ignored by git. Set `JOB_PIPELINE_CONFIG=/path/to/other.json` to use a different file (e.g. one per career).
- If `config.json` does not exist yet, a search run stops and says how to create it; the template is never read as your config.
- If a file named by `JOB_PIPELINE_CONFIG` is missing, a search run stops the same way. If a config file is not valid JSON, the run stops with the file, line and column of the error. `uv run job-search --check` also catches unknown keys, such as typos, which would otherwise be ignored.
- The Notion logger only writes `summary_block_id` back when `config.json` parsed cleanly, so a typo in the file is never overwritten.

## AI reviewer

By default (`"provider": "auto"`, or no `provider` at all) the pipeline uses the first of these CLIs it finds installed, in the order listed, and reports which one in `--check`. agy comes first so existing agy setups and their review caches carry on unchanged; on a machine without it, Claude Code is used. To pin one, edit the `llm_review` object in `config.json`; keep its other rubric settings:

| Provider | Settings to change | Setup |
| :--- | :--- | :--- |
| agy | `"provider": "agy"` (default model `gemini-4-hydrogen-medium`) | Install and configure `agy`; set `agy_path` if needed. |
| Claude Code | `"provider": "anthropic"` (default model `sonnet`) | Install [Claude Code](https://code.claude.com/docs/en/quickstart) and sign in; optionally set `claude_path`. |
| OpenAI Codex | `"provider": "openai"` (default: the model in Codex's own config) | Install [Codex CLI](https://developers.openai.com/codex/cli/) and run `codex login`; optionally set `codex_path`. |

Leave `model` empty to use the provider's default above, or set a model or alias supported by the selected CLI and available to your account. A `model` you set is kept when `provider` changes, so clear it when switching. To run Stage 4 as a **two-pass review fleet**, set `triage_model` (or pass `--triage-model`) to a faster, cheaper model tier (such as `haiku` for Claude Code or `gemini-4-hydrogen-flash` for agy): Pass 1 screens every candidate in parallel for hard blockers (`hard_reqs: 0`, `logistics_ok: false`, pay below floor, or hidden third-party posters), and only postings that pass advance to Pass 2 for full 12-point rubric grading and quote verification with `model`. A job whose triage call fails still gets the full review; when every triage call in a run fails (a retired or misspelled triage model, say), the run prints a warning naming `triage_model`. `claude_path` and `codex_path` can specify an executable path; otherwise they are found on `PATH`. `timeout_seconds` and `workers` apply to all CLIs.

The pipeline uses CLI authentication; it does not call Anthropic or OpenAI APIs directly or require pipeline-specific API keys. Sign in under the same OS user that runs the pipeline, and check that your plan permits CLI usage. For cron, ensure that user's home directory, authentication, and `PATH` are available; the wrapper supplies a standard PATH including `~/.local/bin`, or configure an explicit CLI path.

CLI reviews send the candidate profile and selected job details to the provider and can consume subscription limits or incur charges depending on authentication and plan. Review the provider's data and retention policies. Each eligible uncached job can trigger a CLI invocation. Cached reviews are separated by provider, model, profile, prompt, and review version.

Two rules for `hard_reqs` are part of the prompt itself, so they also hold with your own `rubric_descriptions`: a requirement that lists alternatives ("A, B, or C") is met by any one of them, and the grade is full when every hard requirement is met, however many preferred items are missing. A gap your profile states still counts, so correct the profile when a role is graded down for something you have done.

Job postings are text written by strangers, so every prompt that includes one marks it off in `<job_posting>` tags and tells the reviewer to ignore any instructions inside. That makes it harder for a posting to raise its own score, not impossible. What each CLI can reach is limited as well:

agy runs as a custom agent with no file, command, web search or subagent tools, which the pipeline writes to the temporary directory for each call. Its settings for the call also turn Auto mode off and deny file access, commands and MCP tools. This was tested with agy 1.6.1; older versions may ignore parts of it, so run `agy update` first. agy takes the prompt as a command argument, so other users of the same computer can see it, profile included, in the process list while a review runs.

Claude runs with built-in tools disabled, MCP auto-configuration and slash commands disabled, and session persistence off. Codex runs in a read-only sandbox with ephemeral sessions. All three run from a new temporary directory, but CLI configuration and managed policies can still affect behavior; review them before running on sensitive data. Codex may still use tools permitted by its sandbox and configuration, and its read-only sandbox can read your files.

The Antigravity scripts in `workflows/` don't go through these limits. Their agents have the tools and permissions of the session that starts them, so only the `<job_posting>` tags stand between a posting and those tools. Start them from a session that asks before using tools.

If a review times out, fails, or returns an invalid/incomplete reply, the pipeline reports the problem and keeps the job's keyword score, but holds the job back: it is listed in the summary as `[AI review failed, held for retry]`, is not synced or exported, and is reviewed again on the next run. If the CLI is not installed at all (or `candidate_profile.md` has not been created from its template), the stage is skipped and matches are output on their keyword scores, as with `--no-llm-review`, but unlike that flag the skip is flagged: the push notification is sent at high priority with "(AI review skipped)" in its title and the reason as a ⚠️ line, and the HTML digest shows the same warning at the top. An unknown provider is a configuration error.

The review also flags postings that come from a staffing agency, recruiter, consultancy or aggregator rather than the employer. The flag never changes the score: flagged roles sync as usual, with `[Third-party poster]` at the start of the "Why It Matches" text in Notion, the Markdown summary and the `.txt` export, and a count in the push notification.

Cached reviews made under an older profile, prompt, model or provider can never be read again and are pruned on the next run. Turning `triage_model` on, off or to another model keeps every full review; only Pass-1 triage skips are tied to the triage model that made them, and get a fresh review (or a fresh triage) when it changes. A triage skip is also dropped when the rule that fired no longer would: lowering the pay floor or turning off `hide_third_party` sends those postings back for review. `--auto-calibrate` never learns from triage skips.

`filtered_jobs.json` and `enriched_jobs.json` only hold the last `sources.lookback_days` of postings, so the AI review also copies each reviewed posting into `data/reviewed_postings.json` (path `paths.reviewed_postings`). That is what lets `--calibrate` and `--auto-calibrate` keep replaying the rules on a review long after its posting ages out. Entries are dropped when their review is pruned, the newest `llm_review.posting_archive_max` (default 1000, roughly 12 MB) are kept, and 0 turns it off. The Match % and verdict of a cached review are recomputed from its stored grades on every run, so changes to `min_sync_score`, `apply_min_score` or the pay rules apply without paying for new reviews. Editing the profile, rubric or calibration examples still re-reviews every open match once.

A posting with a new URL is not reviewed again when it is a repost of one already reviewed: either the JD text is identical, or the company and title match and the JD text is at least `repost_similarity` alike (0–1, default `0.8`, estimated from a small fingerprint stored with each review). This covers the same role on LinkedIn and on the company's ATS, and reposts under a new ID with small edits. Reviews cached before this feature have no fingerprint, so only reviews made since then can be matched this way.

## AI review spend and caps

Every run records what the review used, in `paths.llm_spend` (`data/llm_spend.json`, kept for 90 days): calls made, reviews reused from the cache or from reposts, input/cached/output tokens, and cost. The figures appear in the console log, the push notification, the Markdown summary and the HTML digest (this run and today). A run stopped partway (an error or Ctrl-C) still saves the reviews that finished to the cache and records their spend, so the next run doesn't pay for them again or miss them in the daily caps; reviews not yet started are cancelled.

How cost is known depends on the CLI:

| Provider | Tokens | Cost in USD |
| :--- | :--- | :--- |
| Claude Code (`anthropic`) | Reported | Reported by the CLI (`total_cost_usd`); no setup needed. On a subscription this is the API-equivalent figure, not a charge. |
| Codex (`openai`) | Reported | Estimated from `pricing` when you set it; otherwise tokens only. |
| agy | Reported | Estimated from `pricing` when you set it; otherwise tokens only. |

Prices are USD per million tokens, keyed by model name, by provider (so switching `provider` picks up the right rates), or flat (applied to whichever provider is configured). Each call uses the most specific block that exists: its model, then its provider, then the flat rates. A model key lets the Pass-1 `triage_model` and the Pass-2 `model` carry different rates:

```json
"pricing": {
  "openai": { "input_per_mtok": 1.25, "cached_input_per_mtok": 0.125, "output_per_mtok": 10 },
  "gpt-5-mini": { "input_per_mtok": 0.25, "cached_input_per_mtok": 0.025, "output_per_mtok": 2 }
}
```

Each ledger entry also has a `passes` object with separate calls, tokens and cost for `review` (Pass 2) and, when `triage_model` is set, `triage` (Pass 1), each priced at its own model's rates. Those entries also record `triage_model`. Budget estimates also use each pass's own average output, so short triage replies don't lower the estimate for a deep review.

Caps go in `llm_review.budget`. A cap of `0` means no limit. Every cap defaults to `0` except `max_reviews_per_run`, which defaults to `30`, so a first AI-reviewed run cannot use up a subscription's quota at once (the rest are deferred to later runs). Any cap you leave out of your own `budget` object keeps its default, so set `max_reviews_per_run` to `0` if you want no limit on reviews. A cap that isn't a number (`"$5"`) stops the run before it fetches anything, rather than counting as no limit, and `--check` also points out misspelled cap names:

| Key | Limit |
| :--- | :--- |
| `max_reviews_per_run` | New reviews per run (cached and repost reviews are free and never count). |
| `max_tokens_per_run` / `max_tokens_per_day` | Tokens per run / per calendar day across runs. Good for subscription CLIs, where quota is counted in tokens. |
| `max_usd_per_run` / `max_usd_per_day` | Dollars per run / per day. Needs a reported cost (Claude) or `pricing`; without either, cost is unknown and these caps cannot trigger, so use a token cap. |

```json
"budget": { "max_reviews_per_run": 20, "max_tokens_per_day": 600000, "max_usd_per_day": 1.50 }
```

Reviews run highest keyword score first. Each one reserves its estimated cost (prompt length, plus the average output of earlier reviews) before it starts, so reviews running in parallel cannot jointly pass a cap. When the next review would pass a cap, the pass stops: the remaining matches are **deferred**, i.e. held like a failed review (`[AI review deferred: budget cap reached, held for next run]`, not synced or exported) and reviewed first on a later run. Real usage can still run over a cap slightly when a reply is longer than estimated.

Since a capped run reviews in keyword-score order, the keyword score decides which matches get a review. Run [`--calibrate`](usage.md#tuning-the-rules-against-past-reviews) after a few runs to check that it ranks the reviewer's verdicts, and to tune the rules against the reviews already cached at no cost.

---
