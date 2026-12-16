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

For a test-only ten-second cadence, reset with `ws-env reset test`,
change `"every": "1m"` to `"every": "10s"` in `app/api/_cron.py` and run
`ws-app-cron simulate tick --from 2030-01-02T00:00Z --for 35s`.
Expect three ticks ending at `00:00:30`. Restore `"1m"` and check
`ws-app-cron next tick`. A ten-second interval is invalid live. Verify the
restored schedule with `ws-app-cron status tick` and inspect **View runs**.
The first live tick is one interval after discovery. Refresh the page to
see the current value. Once published, the served version owns the job.
