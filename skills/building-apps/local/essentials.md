- There is no `node`, npm or npx in the local terminal.
- Plain `ws-curl` is live. Test data persists between checks. Reset with
  `ws-env reset test` to start empty or `ws-env reset test --copy-live` to
  copy each database on first use. Inspect local rows with `testdb.query` in
  `run_python`.
- For the sample dashboard run `python tests/seed_dashboard.py` after copying
  the starter. Test runs discard file edits.
- For published jobs, check `ws-app-cron --help` and read
  `host/references/schedules.md`. Preview has no clock. Validate with
  `ws-app-cron list`. Preview with `ws-app-cron next ID`
  and simulate with `ws-app-cron test ID --next`. For a fixed time use
  `ws-app-cron test ID DUE`. For multiple runs, use `ws-app-cron simulate ID --for 1h`.
  Inspect the resulting rows in `testdb` before loading the page.
  Read `ws-app-cron status ID` for this session's published job. Check
  its version and whether the draft differs before reporting success.
  See `starters/counter/ABOUT.md` for a complete interval example.
  If the app also has a page, run both checks. Use `scheduling` for chat reminders.
