# NumDeck

Public number and SMS radar for the Temp Number public API. Polls the public
endpoints, stores everything in SQLite, and serves a localhost dashboard with
live updates, OTP extraction, watchlist alerts, search and CSV export.

## Run

```bash
chmod +x run.sh
./run.sh
```

Then open `http://127.0.0.1:8765`.

Requires Python 3.10+ and its standard library. The SQLite database is created
and populated automatically on first run.

Environment overrides:

- `NUMDECK_HOST` (default `127.0.0.1`)
- `NUMDECK_PORT` (default `8765`)
- `NUMDECK_DB` (default `numdeck.sqlite3` next to `run.sh`)

On Tessera, the launcher tile **NumDeck** runs `run.sh` in the foreground and
opens `http://127.0.0.1:8765/` in the in-app browser.

## Features

- Continuously refreshes the full public number list (10-minute full pass,
  20-second top-page incremental checks) under the upstream 60 req/min limit.
- Backfills SMS for numbers, prioritising the newest numbers and numbers whose
  message count just increased.
- Extracts verification codes from SMS bodies and shows copyable code chips.
- Watchlist with unread counters; new SMS on watched numbers arrive as live
  toasts over server-sent events.
- Country, status, text search across numbers and all stored SMS, code filter,
  sort by latest / last SMS / most messages / released / phone.
- Deep links: `/#number=99157` opens a number's SMS directly.
- CSV export for the current number filter and for a number's messages.
- Local JSON API and SQLite database.

## Layout

- `app.py` — poller, SQLite layer, JSON/CSV API and SSE stream.
- `static/` — dashboard HTML, CSS and JS.
- `run.sh` — launcher with host/port/database environment overrides.
- `test_numdeck.py` — unit tests (`python3 -m unittest -v test_numdeck.py`).

Local runtime files (`numdeck.sqlite3*`, `__pycache__/`, logs) are gitignored.

## API

- `GET /healthz`
- `GET /api/stats` / `GET /api/status`
- `GET /api/countries`
- `GET /api/numbers` — `country_code`, `country_name`, `q`, `status` (`Active`
  default, `Inactive`, `all`), `sort` (`latest`, `last_sms`, `messages`,
  `released`, `phone`), `only_with_sms`, `only_new`, `only_code`,
  `watched_only`, `unread_only`, `page`, `per_page` (max 200).
- `GET /api/numbers/{id}`
- `GET /api/numbers/{id}/messages` — `refresh=1` fetches upstream, `seen=1`
  clears watchlist unread, `page`, `per_page`.
- `GET /api/messages/recent?limit=8`
- `GET /api/watchlist`
- `POST /api/watchlist/{id}` / `DELETE /api/watchlist/{id}`
- `POST /api/watchlist/{id}/seen`
- `POST /api/refresh`
- `GET /api/export/numbers.csv` — same filters as `/api/numbers`.
- `GET /api/export/numbers/{id}/messages.csv`
- `GET /api/stream` — server-sent events (`refresh`, `messages`, `watch`,
  `countries`).
