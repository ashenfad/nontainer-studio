---
description: Count scheduled POSTs with a read-only page and check three ticks without waiting.
---

Copying this starter into a private workspace starts live schedules on
commit. Only the private scheduled route writes. The page can stay closed.
One row counts successful ticks, even across retries. Skipped ticks do
not increase the count. Start in a fresh workspace with empty test data.

```sh
cp -r skills/building-apps/starters/counter/app skills/building-apps/starters/counter/tests .
ws-pytest -v
ws-app-cron list
ws-app-cron simulate tick --from 2030-01-02T00:00Z --for 3m
```

Before opening the page, use `run_python` to check
`testdb.query("SELECT value, last_due FROM tick_counter")`. Expect
`[(3, "2030-01-02T00:03:00+00:00")]`. Repeat the same simulation and
expect the same row. Open the page with `test_app` in the test environment
and check that `#count` reads 3 before and after clicking `#refresh`.

For a faster demo, check `ws-app-cron --help` for the live minimum.
Studio defaults to five seconds. Reset with `ws-env reset test`, change
`"every": "1m"` to `"every": "5s"` in `app/api/_cron.py` and run
`ws-app-cron simulate tick --from 2030-01-02T00:00Z --for 16s`.
Expect three ticks ending at `00:00:15`. Committing this change also
updates a private app's live cadence. Check `ws-app-cron next tick`
for test-only warnings and verify with `ws-app-cron status tick`
and **View runs**.
The first live tick is one interval after discovery. Refresh the page to
see the current value. Once published, the served version owns the job.
