from host import db


def get():
    # Discovery can precede the first visit. It cannot create the table.
    if not db.query(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'"
    ):
        return []
    return [
        {
            "id": f"reminder-{key}",
            "at": due,
            "route": "_remind",
            "body": {"id": key},
        }
        for key, due in db.query(
            "SELECT id, due FROM reminders WHERE ready = 0 ORDER BY id"
        )
    ]
