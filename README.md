# job-scanner

An open dataset and toolkit for **entry-level and graduate software job postings**, read directly from employers'
own public job boards.

Three times a day, job-scanner polls about 33,000 company job boards on nine applicant-tracking systems (ATSes). It
keeps the postings whose titles look like early-career software roles and publishes them as one JSON Lines file.
Every row links to the employer's own posting, never to an aggregator.

- **Code:** MIT (`LICENSE`).
- **Data:** CC BY 4.0 (`LICENSE-DATA.md`), including the career-ops employer registry it builds on
  (`THIRD-PARTY-NOTICES.md`).

## What it polls

| ATS | Endpoint (public, no credentials) |
|---|---|
| Greenhouse | `boards-api.greenhouse.io/v1/boards/<board>/jobs` |
| Lever | `api.lever.co/v0/postings/<board>?mode=json` |
| Ashby | `api.ashbyhq.com/posting-api/job-board/<board>` |
| SmartRecruiters | `api.smartrecruiters.com/v1/companies/<company>/postings` |
| Workable | `apply.workable.com/api/v1/widget/accounts/<account>` |
| Recruitee | `<company>.recruitee.com/api/offers/` |
| Teamtailor | `<company>.teamtailor.com/jobs.rss` (Teamtailor's documented public RSS feed) |
| Personio | `<company>.jobs.personio.de/xml` (Personio's documented XML feed) |
| Workday | `<tenant>.<wdN>.myworkdayjobs.com/wday/cxs/<tenant>/<site>/jobs` (newest postings, last 7 days) |

The board list is in `boards/`:

- `registry.ndjson` comes from the career-ops employer registry.
- `discovered.ndjson` holds boards found in public job links, and boards whose URLs appear in the Common Crawl
  URL index (`"source": "common crawl index"`; only the ATS and board name are taken from a URL). Boards that
  turn out dead retire after 404/410 on 4 polls, and empty ones are flagged, like any other board.

Each line is one board, for example:

```json
{"ats": "greenhouse", "company": "Acme", "slug": "acme", "source": "career-ops registry", "countries": ["US"]}
{"ats": "workday", "company": "Acme", "wd_host": "acme.wd5", "wd_tenant": "acme", "wd_site": "External", "source": "discovered"}
```

### Politeness

- **User-Agent:** every request sends `job-scanner/<version> (+<this repository's URL>; ...)`.
- **Concurrency:** each runner caps itself at 32 concurrent requests in total. Per ATS: Greenhouse and Ashby 8,
  Lever and SmartRecruiters 6, Teamtailor 3, Workable 2.
- **Recruitee and Personio:** each sits behind one shared API, so neither is spread over the shards. One paced
  job polls each of them on its own runner, one request at a time across the whole run, at least 2 s apart for
  Recruitee and 1 s for Personio, with the backoff and stop described for Workday below.
- **Workday:** boards are grouped by cluster (the `wdN` in
  `<tenant>.<wdN>.myworkdayjobs.com`), and each cluster is its own paced job on its own runner: one request at a time, at
  least 12 s apart. A 429 doubles that cluster's gap (up to 2 minutes) and any other answer resets it; after 6
  429s in a row the cluster stops for the pass and its remaining boards are reported as skipped. The search
  sends Workday's own `searchText` ("engineer"), so most boards take one page.
- **Clusters not called from GitHub:** wd1, wd3, wd5 and wd103 refused every request from GitHub's runner IPs
  in a test (robots.txt included, at slow pacing too), so the scanner doesn't call them from GitHub Actions.
  Their boards are listed as `needs_other_ip` in `manifest.json` (count per cluster) and `board-health.json`
  (board list per cluster). They are not failed and not empty. `SCANNER_WORKDAY_SKIP` overrides the list on
  another network (a comma list, or `none`).
- **Backoff:** a 429 or 503 pauses that whole ATS on the runner, using `Retry-After` when the server sends one,
  otherwise 5 s doubling to 2 minutes. The board is retried once.
- **Throttle breaker:** after 6 polls in a row of one ATS end throttled, the runner stops sending that ATS
  requests for 5 minutes, then tries one. The skipped boards are reported as failed (status 429), never as
  empty, and are polled again next pass.
- **Cadence:** every board that isn't retired is polled on every pass, three times a day.
- **Retirement:** a board that answers 404 or 410 on 4 polls in a row is retired and no longer polled.
- **Empty boards:** a board that answers but lists 0 jobs on 6 good polls in a row is flagged in
  `board-health.json`. A failed poll (429, any other non-2xx, a timeout) never counts as empty.

## The title filter

`data/title-filter.json`. A title is kept when it names a software or engineering role and either:

- carries an early-career signal ("New Grad", "Associate", "Engineer I", "Early Career", a cohort year), or
- names a technology graduate scheme, or
- is a plain software-role title with no seniority word ("Backend Engineer").

Support-engineer titles ("Support Engineer", "Technical Support Engineer") are also kept, under their own `match`
kind, `support`. The title can't tell a coding role from a help desk one, so read the description before using them.
IT support, help desk, desktop, field, hardware, call center and night-shift titles are dropped.

Senior, staff, lead, manager and level II+ titles are dropped, as are internships, co-ops, working-student and
placement roles, and non-software engineering disciplines (mechanical, civil, hardware ...). The filter is
deliberately broad: it errs towards keeping a title. Apply your own stricter rules downstream.

## Output

Every run replaces the assets on the release named **`snapshot`**:

| File | What it is |
|---|---|
| `postings.jsonl.gz` | Every matching posting open on the boards this pass (gzip, one JSON object per line) |
| `manifest.json` | When the pass ran; boards listed, polled, OK, failed, skipped by the throttle breaker and retired; Workday boards needing a non-GitHub IP, per cluster; whether the paced job reported; counts per ATS; postings carried over |
| `board-health.json` | Retired boards (with the reason), boards flagged as empty, and Workday boards needing a non-GitHub IP (per cluster) |
| `boards-state.json` | Per-board bookkeeping the next pass reads (first and last polled, streaks) |

A posting:

```json
{"id": "greenhouse:4728001005", "board": "greenhouse:acme", "ats": "greenhouse", "company": "Acme",
 "title": "Software Engineer, New Grad", "location": "New York, NY",
 "url": "https://job-boards.greenhouse.io/acme/jobs/4728001005", "ats_job_id": "4728001005",
 "posted_at": "2026-12-01", "posted_at_approx": false, "match": "strong",
 "first_seen": "2026-12-01T09:41:12Z", "last_seen": "2026-12-07T17:44:03Z"}
```

- `id`: `<ats>:<ats_job_id>`, or `url:<url>` when the ATS gives no id. Stable across runs.
- `posted_at`: the ATS's own date when it gives one. Workday gives "Posted 3 Days Ago", so its dates are
  approximate (`posted_at_approx: true`).
- `match`: `strong` for an early-career signal, `generic` for a plain software title, `support` for a
  support-engineer title. Filter on `strong` and `generic` for software roles only.
- `first_seen` / `last_seen`: when this dataset first and last saw the posting. When a board's poll fails, its
  postings from the previous snapshot are carried over (with their old `last_seen`) for up to 3 days, so one
  failed poll doesn't make postings vanish.

### Using it

```sh
curl -sL https://github.com/ahmed5145/job-scanner/releases/download/snapshot/postings.jsonl.gz | gunzip | head
curl -sL https://github.com/ahmed5145/job-scanner/releases/download/snapshot/manifest.json
```

```python
import gzip, json, urllib.request
url = "https://github.com/ahmed5145/job-scanner/releases/download/snapshot/postings.jsonl.gz"
rows = [json.loads(x) for x in gzip.decompress(urllib.request.urlopen(url).read()).splitlines()]
new_grad = [r for r in rows if r["match"] == "strong"]
```

Check `manifest.json`'s `generated_at` before relying on a snapshot; runs can be delayed or fail. Postings close
without notice, so always open the employer's page.

## Running it yourself

```sh
pip install requests
python -m jobscanner poll --shard 0 --shards 400 --out out/        # one small slice of the boards
python -m jobscanner merge --shards 400 --in out/ --publish publish/
python -m unittest discover -s tests
```

- **Scheduled run:** `.github/workflows/scan.yml` runs 4 shards in parallel at minute 37 of hours 1, 9 and 17
  UTC, then a publish job merges them and replaces the release assets.
- **Board lists:** rebuild the registry list with `python -m jobscanner import-registry <career-ops>/employers`.

## Contributing

- **Boards:** add a line to `boards/discovered.ndjson` (pointer fields only). Please don't add boards for sites
  whose terms forbid automated access.
- **Takedowns:** to remove a board, open an issue. It will be removed from the list and not polled again.

## Attribution

If you use the data, credit "job-scanner, CC BY 4.0" with a link to this repository, and keep the credits in
`THIRD-PARTY-NOTICES.md` for the career-ops employer registry and the lists inside it. `LICENSE-DATA.md` has a
ready-made line.
