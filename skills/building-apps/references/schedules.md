# Scheduled apps

A published app can run on a schedule with or without a page. Preview
has no clock. The human publishes the app, opens **View runs** and
chooses **Enable schedules**. Check the status before saying it is on.
Workspace `cron/` commands stay in the session and do not publish.

<!--if:no-commands-->
App schedules and their simulation require Studio's local executor.
<!--endif-->
<!--if:commands-->
## The contract

- `app/api/_cron.py` defines `get()` with no request. Return the whole
  list (up to 1,000 entries). Discovery has only `db.query`. Keep it
  quick and read-only, including at import time. Empty means remove all.
- Each entry needs a stable unique `id`, a fixed module name in `route`
  and either `cron` (five fields with optional IANA `tz`, default UTC)
  or `at` (an ISO timestamp with offset). Store a one-shot's absolute
  time once. Recomputing it from now on each read postpones it forever.
- Use private routes like `_rollup`. HTTP refuses all underscore modules.
  The host calls `post(req)` with the optional `body` as `req.json`,
  plus `req.cron.id`, nominal UTC ISO time `req.cron.due` and occurrence
  key `req.cron.fire`. Ordinary requests have `req.cron = None`.
- Jobs write through `db`. Files and cache are frozen. No agent tools or
  paid model calls. Use a unique business key or fire key to guard against
  repeated effects. Only the latest due time is considered after downtime.
  Recurring jobs start after discovery. `late` defaults to `1h`, up to `1d`.
- Studio detects committed database changes and refreshes periodically
  (five minutes). Recheck editable rows in the POST because an edit can
  race dispatch. A changed due time requests a new occurrence. Reusing an
  already claimed ID and time cannot deliver another reminder.

## Test a draft

Use one of the examples below in a fresh workspace. Keep tests outside
`app/`. Copy `references/README.md` to `/workspace/README.md` and document
the data source, schedule, side effects and test results.

1. Reset and seed `testdb` in run_python or use `testdb.reset(copy=True)`
   for a live-data copy. Bind page tests with `bind={"db": "testdb"}`.
2. `ws-app-cron list` freezes a disposable copy of the current app, reads
   definitions against testdb and validates entries and routes. Inspect
   the JSON. A failed read blocks all jobs. Invalid entries are
   reported by ID or list index. A valid peer can still run.
3. `ws-app-cron run ID DUE` reads again and simulates one matching nominal
   instant, including an offset. No waiting or publishing. A POST error
   names the handler and HTTP status. Check earlier writes in testdb even
   on failure. A 2xx response still needs a data assertion.
4. Inspect rows from run_python. Each command gets fresh claims, so repeat
   a run to test idempotence. Only writes to testdb carry over. No live
   history, holds or timers change.

## Headless catalog rollup

A curator already has a local `catalog(title, added_day)` table. Count
yesterday's additions at 02:00 UTC and store one row per day, including
zero on a quiet day. This example covers one day per fire. Add a backfill
if every missed day needs a row. It needs no page or public endpoint.

```sh
mkdir -p app/api tests
cp skills/building-apps/references/catalog/_cron.py app/api/_cron.py
cp skills/building-apps/references/catalog/_rollup.py app/api/_rollup.py
cp skills/building-apps/references/catalog/test-rollup.py tests/test_rollup.py
ws-pytest -v
ws-app-cron list
ws-app-cron run catalog 2030-01-02T02:00Z
```

The test seeds three items in testdb. Confirm the response says two for
January 1 and `testdb.query("SELECT * FROM catalog_daily")` returns
`[("2030-01-01", 2)]`. Adapt the query to the real catalog before publishing.
Leave the sample rows in testdb.

## Editable reminders

A shared page lets visitors create, move and cancel reminders by slot.
Anyone with access can edit every slot. The POST marks a reminder due
in the app. Refresh to see it. There is no external notification.

```sh
mkdir -p app/api tests
cp skills/building-apps/references/reminders/index.html app/index.html
cp skills/building-apps/references/reminders/app.jsx app/app.jsx
cp skills/building-apps/references/reminders/reminders.py app/api/reminders.py
cp skills/building-apps/references/reminders/_cron.py app/api/_cron.py
cp skills/building-apps/references/reminders/_remind.py app/api/_remind.py
cp skills/building-apps/references/reminders/test-reminders.py tests/test_reminders.py
ws-pytest -v
```

In test_app with `bind={"db": "testdb"}`, type a note into `#note` and
`2030-01-02T09:00Z` into `#due`. Click `#save` and assert the note appears.
Click `#edit-1`, change the time to `2030-01-02T10:00Z` and save again.

```sh
ws-app-cron list
ws-app-cron run reminder-1 2030-01-02T10:00Z
ws-app-cron list
```

The first list shows only the new time. The second is empty. Reopen the
bound page and assert the row says Due. Editing just the note keeps it Due. Use a new due time to rearm it.
<!--endif-->
