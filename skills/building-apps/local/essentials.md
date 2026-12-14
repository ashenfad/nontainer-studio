- There is no `node`, npm or npx in the local terminal.
- Plain `ws-curl` is live. Test data persists between checks. Reset with
  `ws-env reset test` to start empty or `ws-env reset test --copy-live` to
  copy each database on first use. Inspect local rows with `testdb.query` in
  `run_python`.
- For the sample dashboard run `python tests/seed_dashboard.py` after copying
  the starter. Test runs discard file edits.
- For a published job, read `host/references/schedules.md`. Preview has no
  clock. Check `app/api/_cron.py` with `ws-app-cron list`, simulate with
  `ws-app-cron test ID DUE` and inspect the resulting rows in `testdb`.
  If the app also has a page, run both checks. Use `scheduling` for chat reminders.
