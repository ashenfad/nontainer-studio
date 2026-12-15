from host import db


def increment(store, due):
    # The scheduler supplies UTC ISO timestamps. Count only newer ticks,
    # even when the same test sequence is run again.
    store.execute(
        "CREATE TABLE IF NOT EXISTS tick_counter("
        "id INTEGER PRIMARY KEY, value INTEGER NOT NULL, last_due TEXT NOT NULL)"
    )
    store.execute(
        "INSERT INTO tick_counter VALUES (1, 1, ?) "
        "ON CONFLICT(id) DO UPDATE SET value = value + 1, last_due = excluded.last_due "
        "WHERE excluded.last_due > tick_counter.last_due",
        (due,),
    )


def post(req):
    increment(db, req.cron.due)
    return {"ok": True}
