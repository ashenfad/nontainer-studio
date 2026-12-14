# Studio database checks

Every deployed version shares the same live SQLite database. To add a
column, check `PRAGMA table_info` and apply `ALTER TABLE ... ADD COLUMN`
only when necessary. `CREATE TABLE IF NOT EXISTS` leaves existing
tables unchanged. Test migrations against a fresh copy first.

Inside ws-pytest use `from host import call, testdb`. Call `testdb.reset()`
before each test and pass `db=testdb` to `call`. Without that substitution
the handler uses the live store. For a working pair see
`starters/scores/app/api/scores.py` and `starters/scores/tests/test_scores.py`.

**Seed through the app's own handler.** For the reference scores app,
run `testdb.reset()` once in run_python. In the terminal, send one JSON
object per request and check the result.

```sh
ws-curl --bind db=testdb -X POST --json '{"name":"Ada"}' "$APP_ORIGIN/api/scores"
ws-curl --bind db=testdb "$APP_ORIGIN/api/scores"
```

The GET should include Ada. Use `bind={"db":"testdb"}` in test_app to
check the seeded page. Resetting again clears the samples.

**A browser check runs against `testdb` too, when you ask.**
`test_app(actions, bind={"db": "testdb"})` hands the handlers of the
requests that run makes `testdb` where they read `db`, so a page you click
through writes into the test store and the live one is left alone; the
report says so on its second line. `ws-curl --bind db=testdb ...` does the
same for one request, which is how to try a write (a POST, a DELETE)
without leaving a row behind. Without the binding, both reach the live
`db`. The store holds whatever the last test left, so reset it first,
from run_python. For a check that should see realistic data, copy the
live store into it: `testdb.reset(copy=True)` gives every table and row
the live `db` has right now, and nothing written to the copy reaches the
live one. For a check that needs particular rows, reset and seed:

```python
testdb.reset()
testdb.execute("CREATE TABLE IF NOT EXISTS scores (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
testdb.execute("INSERT INTO scores (name) VALUES (?)", ("ann",))
```

A handler creates its own tables on its first request, so seeding is
only for the rows a check needs to see. A migration is tried the same
way: `testdb.reset(copy=True)`, then the handler against the copy.

**Never undo your test writes on the live `db`.** A `DELETE` or `UPDATE`
to put the live store back is a guess at what it held before, and a
wrong guess loses someone's data. Bind instead, and there is nothing to
undo. `db.reset()` is refused: it would empty the live store.
