# Studio database checks

Use the live database for the user's real data. In ordinary Python,
preview and plain `ws-curl`, writes take effect immediately. Never try
to undo test writes on the live database by deleting or restoring rows.

`test_app` and `ws-pytest` use the same test environment. Handlers use
`db` as usual. Test data starts empty and persists between checks until
reset or session close. A test runs the current draft, including pending
edits. File changes made during a test disappear at the end of that run.
Create any files you need across checks in ordinary Python.

**Seed through the app's own handler.** In the scores starter, begin with
a fresh test environment and create a row through the normal endpoint.

```sh
ws-env reset test
ws-curl --env test -X POST --json '{"name":"Ada"}' "$APP_ORIGIN/api/scores"
ws-curl --env test "$APP_ORIGIN/api/scores"
```

The GET should include Ada. Open the page with `test_app` to verify the
row or run `testdb.query("SELECT name FROM scores")` in `run_python`.
In a Python test, use `from host import call` and `call("scores")`.
See `starters/scores/tests/test_scores.py` for independent test cases.

**Reset intentionally.** `ws-env reset test` clears the entire test
environment. `ws-env reset test --copy-live` starts a fresh one and copies
each live database on first use. The copies do not follow later live changes.
`testdb.reset()` resets only this app's local test database.

For a schema migration, try a copy first. Check `PRAGMA table_info` and
apply `ALTER TABLE ... ADD COLUMN` only when necessary. `CREATE TABLE IF
NOT EXISTS` leaves existing tables unchanged. Verify the migrated rows
before running the migration on live data.
