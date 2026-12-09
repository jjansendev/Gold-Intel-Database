# Gold Intel Database

Hourly auction-house snapshots for **World of Warcraft: Forever (US)**, fetched from the Blizzard Battle.net API by a GitHub Action. [Gold Intel](https://github.com/jjansendev/forever-gold-intelligence) reads them, so its users don't need their own Blizzard API keys.

**Attribution:** auction data from the Blizzard Battle.net API. Not affiliated with or endorsed by Blizzard Entertainment. Free to use; never sold.

If this data helps you, you can [sponsor its upkeep on GitHub](https://github.com/sponsors/jjansendev).

## What's here
- `main` branch: `fetch.py` and `recipes.py` (stdlib Python), `publish.sh`, the workflow `.github/workflows/snapshot.yml` and `tests/`.
- `data` branch, replaced on every run (always exactly one commit, so the branch stays the size of one data set):
  - `manifest.json`: houses, the list of snapshots (house, `items`/`commodities`, Blizzard's Last-Modified time, sha256 of the uncompressed bytes, size), fetch health per house and scope, and any errors from the last run. See "Manifest" below.
  - `snapshots/<house>/<scope>-<ms>.json.gz`: the API response as Blizzard sent it, gzipped.
  - `items.json.gz`: item name, quality, level and vendor price for every item seen. Each entry is refreshed within 25 days.
  - `history/<house>/<day>.json.gz`: one row per item per finished UTC day: min, p10, median, mean, max, market value, units and listings (per snapshot), snapshot count, outliers removed and a thin-market flag, plus demand (units of auctions gone with 12h+ left, time covered, snapshot pairs). Computed by the same rules as Gold Intel's own daily rollups. Listed under `history` in the manifest with sha256.
  - `history/partial/<house>/<day>.json.gz`: the day in progress; folded into the above about 3 hours after the day ends (UTC).

Snapshots are kept for 24 hours (`KEEP_HOURS`), daily history for 30 days (`HISTORY_DAYS`), item metadata is refreshed within 25 days. Blizzard's API terms require data to be refreshed or deleted within 30 days. An item that Blizzard's static data doesn't have is recorded as `{"missing": true}`: no name and no price is ever guessed for it.

## Manifest
`"format": 1` is the breaking version: a reader must refuse a format it doesn't know. Within a format, keys are only ever **added** and readers must ignore keys they don't know; `format_minor` counts the additions.

| | keys |
|---|---|
| 1.0 | `format`, `generated_at`, `region`, `ruleset`, `keep_hours`, `attribution`, `houses`, `snapshots`, `history_days`, `history`, `items` (`path`, `count`, `sha256`, `pending`), `recipes`, `errors` |
| 1.1 (additive) | `format_minor`, `health`, `pipeline`, `history_partial`, `items.missing` |

- `generated_at`: the last run that fetched something. A run where every request failed leaves it unchanged (so "how fresh is the data" stays true for 1.0 readers) and moves `health.checked_at` instead.
- `health`: `status` (`ok` / `partial` / `failed`), `checked_at`, `last_success_at`, `consecutive_failed_runs`, `index` and `history` (`ok` or an error class), and `scopes`: one entry per house and scope with `status` (`ok` / `failing` / `missing`), `last_ok` (last successful fetch), `last_new` (last fetch that brought a new snapshot), `last_modified`, `consecutive_failures`, `last_error` (a class such as `HTTP503`, `RateLimited`, `NetworkError`, `InvalidPayload`, `DeadlineExceeded`, `MissingFromIndex`; never a URL, header or credential) and `last_error_at`.
- `pipeline`: `fetcher`, `history_format`, `demand_version` and `lifecycle_sha256` (the demand classifier that computed the history files; Gold Intel compares it with its own copy).
- `history_partial`: the days in progress (`house_id`, `day`, `snapshots` so far). Their files are not listed: a day is published once, about 3 hours after it ends, and never rewritten.
- `houses`: Blizzard's house list, plus any house whose files are still published.

## Reliability
- One house or scope failing never drops the others: it keeps its earlier snapshots, is reported under `health` and `errors`, and is fetched again on the next run.
- Requests are tried at most 4 times with exponential backoff (2, 4, 8 s, each wait capped at 60 s). `Retry-After` is honoured (seconds or a date); when it asks for more than 60 s nothing more is requested in that run. A round stops starting requests after `MAX_RUN_MINUTES`.
- A response that isn't an auction document (an error page, a cut-off body) is a failed fetch and is never published.
- The fetch step exits non-zero only when nothing at all could be fetched; the workflow run fails (GitHub then e-mails the owner) only when no round fetched or published anything. Partial failures are in the manifest and in the run's summary.
- `publish.sh` pushes only while the `data` branch is where the job last saw it, so two runs can never interleave their files; the workflow never starts from an empty directory because the download of the `data` branch failed.
- Each run starts its successor (the `continue` job), because GitHub's scheduler skips most of the cron's slots; set the repository variable `CHAIN_RUNS` to `off` to rely on the cron alone. The same job re-enables the workflow through the API, which is what keeps GitHub from disabling the schedule after 60 days without repository activity.

## Tests
`python3 -m unittest` (or `python3 -m pytest`) in the repository root: standard library only, no network. They cover retries and rate limits, partial failures and recovery, the manifest contract of format 1.0 and 1.1, retention, daily history, secrets never reaching logs, `publish.sh` against a local repository, and static checks on the workflow file.

## Setup (owner)
1. **Settings → Secrets and variables → Actions → New repository secret:** add `BLIZZARD_CLIENT_ID` and `BLIZZARD_CLIENT_SECRET` (from develop.battle.net).
2. **Actions → Auction snapshot → Run workflow** once (one round). After that the schedule starts it and each run hands over to the next, with a snapshot every hour.
3. In Gold Intel: **Settings → Shared data repo**, enter `jjansendev/Gold-Intel-Database`.

Secrets are masked in the public logs, and the scripts never print them (error messages carry the request path and an error class only; the recipe step and the `continue` job get no Blizzard credentials). If GitHub ever pauses the schedule anyway (it does for repos with no activity for 60 days), re-enable it on the Actions tab.

## Use from any tool
`https://raw.githubusercontent.com/jjansendev/Gold-Intel-Database/data/manifest.json`, then each snapshot's `path` under the same base. Blizzard's house → realm type/faction mapping isn't published; Gold Intel works it out by comparing with your own in-game scans.
