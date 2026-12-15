from host import db


def get(req):
    # Before the first tick there is no table. Reads never initialize it.
    if not db.query(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tick_counter'"
    ):
        return {"value": 0, "last_due": None}
    rows = db.query("SELECT value, last_due FROM tick_counter WHERE id=1")
    value, last_due = rows[0] if rows else (0, None)
    return {"value": value, "last_due": last_due}
