---
description: Headless nightly rollup into a database table.
---

In a fresh workspace, use the test store for the steps below.

A curator already has a local `catalog(title, added_day)` table. Count
yesterday's additions at 02:00 UTC and store one row per day, including
zero on a quiet day. This example covers one day per fire. Add a backfill
if every missed day needs a row. It needs no page or public endpoint.

```sh
cp -r skills/building-apps/starters/catalog/app skills/building-apps/starters/catalog/tests .
ws-pytest -v
ws-app-cron list
ws-app-cron test catalog 2030-01-02T02:00Z
```

The test seeds three items in testdb. Confirm the response says two for
January 1 and `testdb.query("SELECT * FROM catalog_daily")` returns
`[("2030-01-01", 2)]`. Adapt the query to the real catalog before publishing.
Leave the sample rows in testdb.

For a two-day check, run
`ws-app-cron simulate catalog --from 2030-01-02T00:00Z --for 2d`.
Check for January 1 with two additions and January 2 with one. Repeating
the command should leave exactly those two rows.
