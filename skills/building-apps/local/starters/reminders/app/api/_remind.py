from host import db


def post(req):
    # An edit or cancellation after discovery must win. Match the UTC
    # instant saved by the public handler in the write itself.
    db.execute(
        "UPDATE reminders SET ready = 1 WHERE id = ? AND due = ? AND ready = 0",
        (req.require("id", int), req.cron.due),
    )
    return {"ok": True}
