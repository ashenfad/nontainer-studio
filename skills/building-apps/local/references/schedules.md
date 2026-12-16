# Scheduled apps

Use `"every": "7m"` for elapsed time or five-field cron for calendar jobs.
Check `ws-app-cron --help` for this host's live and test limits first.
Studio defaults to `"every": "5s"`. Only one interval under a minute
can run per deployment. Calendar cron runs at most once per minute.
An absolute `at` time can include seconds and runs once. If a requested
cadence is unsupported, explain the limit before offering an approximation.

For six counters staggered by ten seconds, use one `"every": "10s"` job
and select the counter with `int(datetime.fromisoformat(req.cron.due).timestamp()) // 10 % 6`
using `from datetime import datetime`. Guard each write by its due time.
Avoid generating rolling lists of one-shots for recurring work.

Schedules run automatically with or without a page. Write handlers first,
then commit `app/api/_cron.py`. Run `ws-app-cron status ID` before saying
a job is active. Check `source`, `version` and `draft_differs` first.

- `working` follows committed app files while no publication exists.
  Forks run independently against the same live database. Test commands
  use test data, but a commit can also change live behavior.
- `published` follows the served version, including rollbacks. Draft commands
  still test edits. Publish to make them live. Unpublishing hands scheduling
  back to the working app if the authoring session still exists.

`enabled` is app-wide. Check the job's `state`, `hold`, `error`,
`deferred.reason`, `last` and `next_due` in the JSON response. Times are
UTC. If discovery is pending, check again after a clock poll. For
`no_schedule_file`, check the active source for `app/api/_cron.py`.
To stop a job, remove its definition from the active version.

Use one POST route for related jobs and switch on `req.cron.id`. Never
sleep to stagger jobs. Studio has two workers and a 20-second execution
timeout. If discovery reports an invalid scheduled module, inspect that
file for Python syntax errors, including unexpanded shell variables.
Workspace `cron/` commands stay in the session and do not publish.

Sub-minute intervals and one-shots share one start per second with a
burst of two. A batch can wait. Check **View runs** for the reason.
Keep stable IDs and allow enough time in the late window. Do not create
new IDs to retry waiting reminders or chain one-shots for a faster cadence.

Read `references/schedules.md` for the route contract. In Studio,
discovery can only use `db.query`. Scheduled handlers can write through
`db`. Neither can invoke agent tools or paid model calls.

- Studio detects committed database changes and refreshes periodically
  (five minutes). Recheck editable rows in the POST because an edit can
  race dispatch. A changed due time requests a new occurrence. Reusing an
  already claimed ID and time cannot deliver another reminder.

## Test a draft

In a fresh workspace, start with `starters/counter/ABOUT.md` for intervals,
`starters/catalog/ABOUT.md` for calendar jobs or `starters/reminders/ABOUT.md`
for one-shot events. Keep tests outside
`app/`. Copy `starters/dashboard/README.md` to `/workspace/README.md` and document
the data source, schedule, side effects and test results.

1. Start with `ws-env reset test` or `ws-env reset test --copy-live`.
   Seed reminders using `test_app` or `ws-curl --env test`. Keep that
   data for the next steps.
2. `ws-app-cron list` reads the current draft's `app/api/_cron.py` with
   test data. Check the JSON for the expected IDs, routes and times.
   A discovery failure blocks every job. An invalid entry is reported
   by ID or index. Other valid entries can still run.
3. Check for test-only intervals and inspect future UTC times with `ws-app-cron next ID`
   and use `ws-app-cron test ID --next` to send one POST immediately.
   For a specific occurrence, including a past reminder, supply an offset
   as in `ws-app-cron test reminder-1 2030-01-02T10:00Z`. Simulated jobs
   receive the nominal time as `req.cron.due`. Wall time stays unchanged.
4. Check the result in `test_app` or inspect rows in `run_python` with
   `testdb.query(...)`. A successful POST still needs a data assertion.
   Failed requests may have written earlier rows. Each simulation starts
   with fresh scheduling state, so a repeat can expose duplicate writes.
   No live timers, holds or history change.

## Check a sequence

Use `ws-app-cron simulate ID --from 2030-01-02T00:00Z --for 2d`.
Omitting ID runs all jobs. Check the resulting test rows before loading
the page. A read handler could hide a broken schedule by writing data.
The schedule clock advances without waiting. Use `req.cron.due` for time
inside the job. Each invocation gets fresh scheduling history and keeps
test data. Reset deliberately if you want a clean replay.
