- In preview and ordinary Python `db` is LIVE. The published app, its versions
  and delegates share the store. Keep test writes out of live data.
- See `host/references/database.md` for test data and migrations.
- For more than a few thousand rows or a download, read
  `host/references/returns.md` first. For parquet and empty filters see
  `host/references/data.md`.
- Put tests in `tests/`, never under `app/`. Use `ws-curl` for app requests.
  Plain curl reaches the network.
- Fill in `README.md` beside `app/` using `starters/dashboard/README.md`.
  Include test counts and explain skipped checks. For a page, also capture
  a screenshot after the interaction checks.
