- `db` is LIVE. The published app, its versions and delegates use the
  same store. Never undo test writes on the live database.
- Reset `testdb` with `testdb.reset()` or copy live rows with
  `testdb.reset(copy=True)`. Use `ws-curl --bind db=testdb` for endpoints,
  `bind={"db":"testdb"}` in test_app and `call("scores", db=testdb)`
  inside ws-pytest. See `host/references/database.md` for seeds and migrations.
- For more than a few thousand rows or a download, read
  `host/references/returns.md` first. For parquet and empty filters see
  `host/references/data.md`.
- Put tests in `tests/`, never under `app/`. Use `ws-curl` for app requests.
  Plain curl reaches the network.
- Fill in `README.md` beside `app/` using `starters/dashboard/README.md`.
  Include test counts and explain skipped checks. For a page, also capture
  a screenshot after the interaction checks.
