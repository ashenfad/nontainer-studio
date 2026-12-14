from datetime import datetime, timezone

from host import db


def get(req):
    if not db.query(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'"
    ):
        return []
    return [
        {"id": key, "note": note, "due": due, "ready": bool(ready)}
        for key, note, due, ready in db.query(
            "SELECT id, note, due, ready FROM reminders ORDER BY id"
        )
    ]


def post(req):
    key = req.require("id", int)
    note = req.require("note").strip()
    if not (1 <= key <= 100 and 1 <= len(note) <= 200):
        raise HttpError(400, "Choose slot 1–100 and enter a note of 1–200 characters")
    try:
        instant = datetime.fromisoformat(req.require("due"))
        if instant.utcoffset() is None:
            raise ValueError
        due = instant.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise HttpError(
            400, "Use an ISO timestamp with an offset, e.g. 2030-01-02T09:00Z"
        )
    db.execute(
        "CREATE TABLE IF NOT EXISTS reminders("
        "id INTEGER PRIMARY KEY, note TEXT, due TEXT, ready INTEGER)"
    )
    # Editing the note alone must not reopen a claimed occurrence.
    db.execute(
        "INSERT INTO reminders(id, note, due, ready) VALUES (?, ?, ?, 0) "
        "ON CONFLICT(id) DO UPDATE SET note = excluded.note, due = excluded.due, "
        "ready = CASE WHEN reminders.due = excluded.due THEN reminders.ready ELSE 0 END",
        (key, note, due),
    )
    return get(req)


def delete(req):
    if not get(req):
        return []
    db.execute("DELETE FROM reminders WHERE id = ?", (req.require("id", int),))
    return get(req)
