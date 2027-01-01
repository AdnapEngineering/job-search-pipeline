# Data sources

[← README](../README.md)

The endpoints each source uses, with `curl` commands for looking at their live responses.

## job-board-aggregator

- Project: [Riley-Dorrington/job-board-aggregator](https://github.com/Riley-Dorrington/job-board-aggregator) (MIT): the multithreaded ETL that scrapes the ATS boards daily. Its output is published to [Riley-Dorrington/job-board-data](https://github.com/Riley-Dorrington/job-board-data), which this pipeline reads.
- Manifest URL: `https://riley-dorrington.github.io/job-board-data/data/chunks/jobs_manifest.json`
- Chunk base URL: `https://riley-dorrington.github.io/job-board-data/data/chunks/`
- Contents: gzipped JSON chunks, updated daily (`jobs_chunk_0.json.gz`, `jobs_chunk_1.json.gz`, ...) holding over a million postings scraped directly from company ATS boards (Workday, iCIMS, Greenhouse, Paylocity, Lever, BambooHR, Ashby, Workable and Join). It only covers the companies the aggregator knows about, so some postings on those ATSs are missing, and ATSs outside that list (SmartRecruiters, JazzHR, UKG, Dover, ...) are not covered at all. Rows carry title, company, location and link but no description; Stage 2 fetches that.
- Pay: the feed's `p25`/`median`/`p75` figures are market estimates for the job title, not the posting's own pay, so `min_salary` ignores them. Only a posting's own `max` is held to the floor (`pay_floor_taper_from` instead, when set below it), so one that states just a minimum ("From $120,000") is kept.
- Locations: a row carries only the first place its role lists, so an Ashby role open in "San Francisco; Remote (US)" arrives as "San Francisco". An Ashby row that fails on its location alone is judged again on every place the company's own board lists, and the log says how many roles that brought back. Each board is read once per snapshot; a board that can't be read leaves its rows dropped, and after 5 failures in a row the rest are skipped.
- Caching: the feed publishes one snapshot a day, so Stage 1 saves the rows that pass its filters (plus the ATS index used to re-point LinkedIn/Indeed reposts) in `data/github_feed_cache.json` (path `paths.github_feed_cache`). Later runs fetch only the manifest and reuse that result while its `last_updated` and your `config.json` are unchanged. A new snapshot, any config edit or a run where a chunk failed to download pulls the full feed again; deleting the file forces it.
- Failures: a chunk that times out is asked for once more, then left for the next run (the summary says how many failed, and a partial pull is not cached). A row the filters can't read is skipped and counted under `malformed`; a chunk where most rows can't be read counts as failed, since the feed's format has then changed. The job boards work the same way.
- Gaps: the feed can stop reading one ATS and still update daily, keeping that ATS's old rows. Each pull records the newest posting of every ATS in `data/source_stats.json`, and the run warns when one is more than `sources.feed_ats_stale_days` (default 3) behind the feed. ATSs with under 1,000 rows are left out, and 0 turns the warning off.

<details>
<summary><code>curl</code> commands</summary>

Inspect the manifest (chunk list & `last_updated` timestamp):
```bash
curl -sL "https://riley-dorrington.github.io/job-board-data/data/chunks/jobs_manifest.json" | jq .
```

Download and inspect the first 3 job records from chunk 0:
```bash
curl -sL "https://riley-dorrington.github.io/job-board-data/data/chunks/jobs_chunk_0.json.gz" \
  | gunzip \
  | jq '.[0:3]'
```

Count how many jobs are in a single chunk:
```bash
curl -sL "https://riley-dorrington.github.io/job-board-data/data/chunks/jobs_chunk_0.json.gz" \
  | gunzip \
  | jq 'length'
```

</details>

## Company watchlist

The aggregator feed doesn't cover every company, and can miss a company's whole board. The watchlist reads the boards of companies you choose directly, on every run:

```bash
uv run job-search watch 'https://jobs.ashbyhq.com/company'     # a board or posting link, or a careers page that uses one
uv run job-search watch                                        # list the watched companies
uv run job-search watch --remove 'Company'
```

- Supported boards: Ashby, Greenhouse and Lever, through their public APIs, and Workday career sites (`https://{company}.wd5.myworkdayjobs.com/...`). A careers page is searched for a link to, or an embed of, one of them; if none is found, open one of the company's postings and use its link.
- A Workday site can hold thousands of roles and its search answers 20 at a time, so it is searched for each of your `sources.search_terms` (up to 40 results a term, with a short pause between requests) instead of read whole. Its results carry no description: Stage 2 reads each from the posting's own API, along with the places of a role listed as "2 Locations". Many large employers the aggregator feed misses use Workday.
- Its roles go through the same filters, scoring, AI review and outputs as every other source, so it works with or without Notion.
- A role counts as new when the watchlist first sees it, whatever its published date, so adding a company also brings in roles it already had open. They then age out after `sources.lookback_days` like any other.
- A role the feed also offered as new that run is listed once and credited to the feed. Any other is credited to the watchlist in `uv run job-search sources`, including one the feed has had for longer than `sources.lookback_days`.
- The list lives in `data/watchlist.json`, with when each open role was first seen. With no companies on it, nothing is fetched.
- Used in: [`sources/watchlist.py`](../job_search_pipeline/sources/watchlist.py)

## Remote OK

- Endpoint: `https://remoteok.com/api`
- Used in: [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) (`fetch_remoteok()`)
- Note: element `[0]` of the array is Remote OK's legal notice; job objects start at index `[1]`. The free API lags the site by a few days, so with a short `lookback_days` it can return no recent postings; `sources.remoteok_enabled: false` turns it off.

<details>
<summary><code>curl</code> commands</summary>

Fetch and inspect the newest 2 listings on Remote OK:
```bash
curl -sL -A "Mozilla/5.0" "https://remoteok.com/api" | jq '.[1:3]'
```

</details>

## Jobicy

- Endpoint: `https://jobicy.com/api/v2/remote-jobs?count=100&geo=usa&industry=engineering`
- Used in: [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) (`fetch_jobicy()`)
- Other careers: change `industry=` in `config.json` (`sources.jobicy_url`) to match your field (e.g., `marketing`, `design-multimedia`, `data-science`, `business`, `hr`, `Customer-Support`, `finance-legal`, `management`, `copywriting`).

<details>
<summary><code>curl</code> commands</summary>

Fetch and inspect the latest Jobicy remote listings:
```bash
curl -sL -A "Mozilla/5.0" \
  "https://jobicy.com/api/v2/remote-jobs?count=5&geo=usa&industry=engineering" \
  | jq '.jobs[] | {companyName, jobTitle, jobGeo, salaryMin, salaryMax, pubDate, url}'
```

</details>

## Himalayas

- Endpoint: `https://himalayas.app/jobs/api/search` (`sources.himalayas_search_url`)
- Used in: [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) (`fetch_himalayas()`)
- One search per `sources.search_terms` entry, limited to US, full-time, newest first. It pages (20 per page, with a 1-second pause) until postings fall outside `lookback_days`, up to `sources.himalayas_max_pages` pages per term. Rows carry the full description and, often, a salary range.

<details>
<summary><code>curl</code> commands</summary>

```bash
curl -sL -A "Mozilla/5.0" \
  "https://himalayas.app/jobs/api/search?q=frontend%20engineer&country=United%20States&employment_type=Full%20Time&sort=recent&page=1" \
  | jq '.jobs[] | {companyName, title, locationRestrictions, minSalary, maxSalary, pubDate: (.pubDate | todate), guid}'
```

</details>

## We Work Remotely

- Feeds: the category RSS feeds in `sources.wwr_feeds` (front-end and full-stack programming by default)
- Used in: [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) (`fetch_wwr()`)
- Item titles are `Company: Title`. Regions such as "Europe Only" or "Asia Only" are dropped; "USA Only", "North America Only" and "Anywhere in the World" are kept. The feeds carry no salary field.

<details>
<summary><code>curl</code> commands</summary>

```bash
curl -sL -A "Mozilla/5.0" "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss" \
  | grep -E "<title>|<region>|<pubDate>" | head -20
```

</details>

## Hacker News "Who is hiring?"

- Search endpoint: `https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&query=who%20is%20hiring&hitsPerPage=5`
- Thread item endpoint: `https://hn.algolia.com/api/v1/items/{objectID}`
- Used in: [`sources/job_boards.py`](../job_search_pipeline/sources/job_boards.py) (`fetch_hn_whos_hiring()`)

<details>
<summary><code>curl</code> commands</summary>

Step 1: find the latest monthly "Ask HN: Who is hiring?" thread `objectID`:
```bash
curl -sL "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&query=who%20is%20hiring&hitsPerPage=5" \
  | jq '.hits[] | select(.title | test("^Ask HN: Who is hiring"; "i")) | {objectID, title, created_at}'
```

Step 2: fetch the thread comments (replace `<OBJECT_ID>` with the ID from Step 1):
```bash
curl -sL "https://hn.algolia.com/api/v1/items/<OBJECT_ID>" \
  | jq '.children[0:3] | map({id, created_at, text})'
```

</details>

## Indeed, Glassdoor and other jobspy boards

- Used in: [`sources/linkedin_indeed.py`](../job_search_pipeline/sources/linkedin_indeed.py)
- To see which boards earn their run time, `uv run job-search sources` adds up each source's rows, matches and blocks over the last runs ([Usage](usage.md#commands)).
- Queries each site that `sources.searches` names in parallel threads via [`python-jobspy`](https://github.com/speedyapply/JobSpy) 1.3, once per `sources.search_terms` entry. These boards can be named; only the ones with a search entry run, e.g. `["glassdoor", "United States", " remote", 30]`:

  | `site` | Board | Notes |
  | :--- | :--- | :--- |
  | `indeed` | Indeed | Country from `sources.country_indeed`. |
  | `glassdoor` | Glassdoor | Uses `country_indeed` too; links are swapped for the employer's own posting before sync. |
  | `zip_recruiter` (or `ziprecruiter`) | ZipRecruiter | US and Canada. Usually answers 403/307 and no rows without `sources.proxy`. |
  | `google` | Google Jobs | Searches "`<term>` jobs near `<location>`". Often returns nothing without a proxy. |
  | `linkedin` | LinkedIn | **Not recommended.** LinkedIn's User Agreement forbids scraping, and it usually blocks a home connection within a query or two, then again after each cooldown. Setup and the defaults leave it out; it still runs if a search names it, with the job-page pause, cap and cooldown below. For LinkedIn roles, use its job-alert emails instead. |

  Postings carry the board as their source (`ZipRecruiter`, `Google Jobs`, ...). jobspy's regional boards (Bayt, Naukri, BDJobs, HelloWork) are not supported, and a search naming one is skipped with a warning. ZipRecruiter and Google Jobs are throttled like LinkedIn and Glassdoor (pause, block cooldown and the proxy below).
- Caches LinkedIn job detail pages (description, pay, seniority) in `data/linkedin_details_cache.json` across runs to avoid `HTTP 429` rate limits, and uses `job_url_direct` when a site gives an offsite company ATS link.
- Drops a LinkedIn role whose job page shows LinkedIn's "No longer accepting applications" banner (counted as `closed` in the drop counts). The banner sits outside the description jobspy reads, so without this a closed role arrived with its full JD; the closed state is kept in the details cache too.
- LinkedIn, Glassdoor, ZipRecruiter and Google Jobs queries are spaced `linkedin_pause_seconds` apart (default 10), and the first block from one of them (a 429 or 403, a ZipRecruiter 307 redirect, or Google Jobs returning no job data) skips its remaining queries for the run (a source warning says how many).
- Uncached LinkedIn job pages are fetched `linkedin_detail_pause_seconds` apart, a random wait in that range (default `[6, 12]`). jobspy itself fetches them back to back, and that burst is what trips the 429. A 429 on a job page counts as a block just like one on a search page: no further job pages are requested and the query stops there.
- A run fetches at most `linkedin_max_detail_fetches` uncached LinkedIn job pages (default 15; 0 turns the cap off), since LinkedIn tends to block after a few dozen however far apart they are. Reaching the cap ends the current query and leaves the remaining LinkedIn queries for the next run. It is not a block, so it starts no cooldown. Fetched pages are cached, so the next run skips them and gets further. The digest shows `LinkedIn N (job-page cap reached, M queries left for the next run)`. Queries run in `search_terms` order, so put the terms you care most about first.
- A block also puts that site on a cooldown: later runs skip it completely for `block_cooldown_hours` (default 24), so the block can expire instead of being renewed by every scheduled run. Each block in a row doubles the wait, up to 4× (96h at the default), and the first clean run clears it. The cooldown is kept in `data/throttle_state.json` (path `paths.throttle_state`); delete that file to try the site again sooner. While a site is cooling down the digest shows `LinkedIn 0 (cooling down)` and a warning with the time of the next try.
- `sources.proxy` (default empty) sends LinkedIn, Glassdoor, ZipRecruiter and Google Jobs requests through an HTTP proxy, such as a VPN container's built-in proxy (`http://127.0.0.1:8888` for gluetun). Indeed and the other sources stay direct. For a single run, set it from the environment instead: `JOB_PIPELINE_PROXY=http://127.0.0.1:8888 ./run_job_search.sh`. Proxied requests have their own cooldown (key `linkedin via proxy` in `throttle_state.json`), so a block on your own IP doesn't skip a proxied run, and the reverse. Shared VPN addresses are often blocked faster than a home connection.

## Job descriptions from ATS APIs

[`scrape.py`](../job_search_pipeline/scrape.py) gets descriptions from the public JSON APIs of Ashby, Lever, Greenhouse, BambooHR, Workday and Workable, and parses the page's HTML for other career sites. Job-board rows already carry a description; when one links to a Greenhouse, Lever or Ashby posting, only the employer's location is read from that API.

A posting whose description can't be fetched is tried again on every run, with two exceptions. One that is gone from the company's Greenhouse board, while the board lists other jobs, is marked expired, even when the company's own page still opens. One whose link names a foreign place is given up on once it is older than `sources.lookback_days`.

A description is fetched once, so before the AI review [`open_check.py`](../job_search_pipeline/open_check.py) asks again whether each match is still open, unless its posting was read in the last 12 hours. A role that has closed is taken out of the matches, named in the console log, and marked expired in `enriched_jobs.json` together with its job-board copies, so later runs drop it too. Only a clear answer counts: the ATS no longer has the posting, its page is gone (404 or 410) or says it closed, or its link leads back to the job board. A role whose board can't be read stays, and so does one that is only on a job board such as Indeed. `job-search rescore` and `--skip-scrape` skip this check.

<details>
<summary><code>curl</code> commands for each ATS</summary>

1. **Ashby Posting API**
   - URL pattern: `https://api.ashbyhq.com/posting-api/job-board/{org}`
   ```bash
   curl -sL "https://api.ashbyhq.com/posting-api/job-board/<org_slug>" \
     | jq '.jobs[0] | {id, title, location, jobUrl}'
   ```

2. **Lever Postings API**
   - URL pattern: `https://api.lever.co/v0/postings/{org}/{job_id}`
   ```bash
   curl -sL "https://api.lever.co/v0/postings/<org_slug>/<job_uuid>" \
     | jq '{text, categories, descriptionPlain}'
   ```

3. **Greenhouse Boards API**
   - URL pattern: `https://boards-api.greenhouse.io/v1/boards/{org}/jobs/{gh_jid}`
   ```bash
   curl -sL "https://boards-api.greenhouse.io/v1/boards/<org_slug>/jobs/<job_id>" \
     | jq '{title, location, updated_at, content}'
   ```

4. **BambooHR Career Detail JSON**
   - URL pattern: `https://{company}.bamboohr.com/careers/{job_id}/detail`
   ```bash
   curl -sL -H "Accept: application/json" \
     "https://<company>.bamboohr.com/careers/<job_id>/detail" \
     | jq '.result.jobOpening | {jobOpeningName, location, locationType, description}'
   ```
   - `locationType` (`0` on-site, `1` remote, `2` hybrid) is added to the description as a `Workplace: ...` line. Many BambooHR rows reach the feed with no location and a JD that never says "remote", so without it the `jd_location` rule would drop remote roles. Ashby and Lever's `workplaceType` is added the same way.

5. **Workday CXS API**
   - URL pattern: `https://{tenant}.wd1.myworkdayjobs.com/wday/cxs/{tenant}/{site}/job/{job_slug}`
   ```bash
   curl -sL -H "Accept: application/json" \
     "https://<tenant>.wd1.myworkdayjobs.com/wday/cxs/<tenant>/<site>/job/<job_slug>" \
     | jq '.jobPostingInfo | {title, location, additionalLocations, timeType, jobDescription}'
   ```
   - A role posted in several places reaches the feed with a location of only "2 Locations", and some roles reach it with none ("Not specified"). Stage 1 lets both through as unspecified, and Stage 2 replaces the location with the reply's `location` and `additionalLocations`, so the location rules judge the real places. When the reply has none, the `jd_location` rule reads the description instead.
   - A 403 with `"errorCode": "S22"` is how Workday answers for a posting it has taken down, so the role is marked expired. An unknown job ID is a 404 with `S21`, and any other 403 counts as a failed call and is tried again next run.

6. **Workable board API**
   - URL pattern: `https://apply.workable.com/api/v1/widget/accounts/{account}?details=true`
   ```bash
   curl -sI "https://apply.workable.com/j/<job_id>" | grep -i '^location'   # /<account>/j/<job_id>
   curl -sL "https://apply.workable.com/api/v1/widget/accounts/<account>?details=true" \
     | jq '.jobs[0] | {title, shortcode, telecommuting, published_on, description}'
   ```
   - The feed's links (`https://apply.workable.com/j/{job_id}`) don't name the company, so one is followed first to learn its account name. The reply holds every role on the company's board, so its other roles cost no more requests.
   - Workable throttles callers that hurry, so it is asked for one thing at a time, and left alone for the rest of the run after 3 failed requests in a row. The first run to meet a few hundred Workable roles spends about a minute on them. Roles that could not be read are tried again next run. The page itself holds no text without JavaScript, so there is no HTML fallback.
   - A role whose link leads to `/oops`, or that is missing from its company's board, is marked expired. An employer can publish an open role again under a new ID, and the board then lists only that one, so a missing role is first looked up at `https://apply.workable.com/api/v1/accounts/{account}/jobs/{job_id}`, which gives its current ID. A board that lists nothing is not taken as proof that a role closed: the role goes to manual review.
   - The feed cuts a Workable role's places to one, with a country code (`Remote, PK (+5 more)`). The board repeats the role for each place with the country spelled out, so all of them are saved as `employer_location`, and a role posted only abroad is dropped.
   - `telecommuting` is added to the description as `Workplace: Remote`. The board doesn't tell hybrid from on-site, so nothing is added for the others.

7. **The posting's own page**, for Paylocity, iCIMS and any other site without an API above, or when an API call fails
   - At most 3 pages are read at once per site. Paylocity answers a faster burst with HTTP 429 and `Retry-After: 3`.
   - After a 429, every request to that site waits as long as it asks, and the page is tried up to 3 times. A site that refuses 3 postings in a row that way, or asks for more than 10 seconds, is left alone for the rest of the run. Those postings are tried again next run.
   - The run ends Stage 2 with one warning that counts the descriptions it could not read by site and reason, such as `recruiting.paylocity.com HTTP 429 x14`. Each posting's own reason is in `jd_detail` in `data/enriched_jobs.json`.

</details>

## Posting dates

Every role carries two dates. `first_seen` is when a source first noticed it, and `sources.lookback_days` goes by that one. `posted` is when the employer posted it, which can be months earlier: the ATS feed often lists a long-open role as just found.

| Source | Where `posted` comes from |
| :--- | :--- |
| Greenhouse | `first_published` (not `updated_at`, which moves with every edit) |
| Ashby | `publishedAt` |
| Lever | `createdAt`, when the posting was created |
| BambooHR | `datePosted` |
| Workday | `startDate` |
| Workable | `published_on` |
| iCIMS, Paylocity and other career pages | `datePosted` in the page's [JobPosting](https://schema.org/JobPosting) markup |
| Indeed, Glassdoor | The board's date, or the employer's when the row links to an earlier Greenhouse, Lever or Ashby posting |
| Remote OK, Jobicy, Himalayas, We Work Remotely, Hacker News | The post's own date |

- The date comes with the description, so it costs no extra request. A role fetched before this was added gets one when it is next fetched.
- iCIMS fills in a missing date with the current moment minus two years, so that value is ignored.
- A role with no date is shown as "Posting date unknown", never as posted on the day it was found.
- Some boards move the date forward when a posting is refreshed, so `posted` is never later than `first_seen`. A role that was closed and posted again starts over with a new date.
- Age only labels and orders roles: nothing is dropped for being old.

## Notion and ntfy

<details>
<summary><code>curl</code> commands</summary>

Test creating a page in your Notion Job Prospects database:
```bash
curl -X POST "https://api.notion.com/v1/pages" \
  -H "Authorization: Bearer ${NOTION_TOKEN}" \
  -H "Notion-Version: 2022-06-28" \
  -H "Content-Type: application/json" \
  -d '{
    "parent": { "database_id": "'"${NOTION_DATABASE_ID}"'" },
    "properties": {
      "Company & Stage": { "title": [{ "text": { "content": "Example Corp" } }] },
      "Role Title & Compensation": { "rich_text": [{ "text": { "content": "Senior Specialist" } }] },
      "Location": { "rich_text": [{ "text": { "content": "Remote" } }] },
      "Why It Matches": { "rich_text": [{ "text": { "content": "APPLY: Strong skill alignment" } }] },
      "Match %": { "rich_text": [{ "text": { "content": "92%" } }] },
      "Link": { "url": "https://example.com/jobs/123" },
      "Date Posted": { "date": { "start": "2026-11-13" } }
    }
  }'
```

Test sending a push notification via `ntfy`:
```bash
curl -X POST "${NOTIFY_URL}" \
  -H "Title: Job Search: 3 Qualified Matches" \
  -H "Priority: 3" \
  -d "3 matches found (3 synced to Notion)."
```

</details>

---
