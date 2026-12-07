# Data licence

The code in this repository is MIT (see `LICENSE`). The data is not:

- **Board lists** (`boards/*.ndjson`) and the **published snapshots** (`postings.jsonl.gz`, `manifest.json`,
  `boards-state.json`, `board-health.json` on the `snapshot` release) are licensed under
  **Creative Commons Attribution 4.0 International (CC BY 4.0)**, https://creativecommons.org/licenses/by/4.0/.
- `boards/registry.ndjson` is adapted from the career-ops employer registry (CC BY 4.0) and from the open lists
  inside it. Their credits are in `THIRD-PARTY-NOTICES.md` and must be kept when you redistribute these files.

## How to attribute

When you reuse or redistribute the data, credit both sources and link the licence, for example:

> Job board list and postings from job-scanner (https://github.com/ahmed5145/job-scanner), CC BY 4.0, including the
> career-ops employer registry by Santiago Fernández de Valderrama and the career-ops contributors, CC BY 4.0.

Say if you changed the data. Don't add terms or technical measures that stop others from doing what CC BY 4.0
allows.

## What the postings are

Each posting is a pointer to an employer's own public job page: company, title, location, URL, the ATS's job id
and dates. No job description text is copied; the descriptions belong to the employers. Postings can close at any
time: always follow the URL to the employer's page before relying on one.
