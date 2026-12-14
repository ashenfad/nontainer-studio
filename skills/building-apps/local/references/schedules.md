# Scheduled apps

A published app can run on a schedule with or without a page. Preview
has no clock. The human publishes the app, opens **View runs** and
chooses **Enable schedules**. Check the status before saying it is on.
Workspace `cron/` commands stay in the session and do not publish.

Read `references/schedules.md` for the route contract. In Studio,
discovery can only use `db.query`. Scheduled handlers can write through
`db`. Neither can invoke agent tools or paid model calls.

- Studio detects committed database changes and refreshes periodically
  (five minutes). Recheck editable rows in the POST because an edit can
  race dispatch. A changed due time requests a new occurrence. Reusing an
  already claimed ID and time cannot deliver another reminder.

## Test a draft

Use `starters/catalog/ABOUT.md` or `starters/reminders/ABOUT.md` in a fresh workspace. Keep tests outside
`app/`. Copy `starters/dashboard/README.md` to `/workspace/README.md` and document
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
