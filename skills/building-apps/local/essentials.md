- There is no `node`, npm or npx in the local terminal.
- For a published job, read `host/references/schedules.md`. Preview has no
  clock. Check `app/api/_cron.py` with `ws-app-cron list`, simulate with
  `ws-app-cron run ID DUE` and inspect the resulting rows in `testdb`.
  If the app also has a page, run both checks. Use `scheduling` for chat reminders.
