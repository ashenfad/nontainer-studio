- Studio's published schedules require the local executor. Use `scheduling` for chat reminders.
- `test_app`, `ws-pytest` and `ws-curl` use live data unless you bind a
  test store. Start empty with `testdb.reset()` or copy live rows with
  `testdb.reset(copy=True)`. Use `ws-curl --bind db=testdb` for endpoints,
  `bind={"db":"testdb"}` in test_app and `call("scores", db=testdb)` in tests.
- For the sample dashboard run `python tests/seed_dashboard.py` after copying
  the starter.
