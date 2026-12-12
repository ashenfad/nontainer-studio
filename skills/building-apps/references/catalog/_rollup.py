from datetime import datetime, timedelta

from host import db


def rollup(store, due):
    day = (datetime.fromisoformat(due).date() - timedelta(days=1)).isoformat()
    store.execute(
        "CREATE TABLE IF NOT EXISTS catalog_daily(day TEXT PRIMARY KEY, added INTEGER)"
    )
    store.execute(
        "INSERT OR REPLACE INTO catalog_daily(day, added) "
        "SELECT ?, count(*) FROM catalog WHERE added_day = ?",
        (day, day),
    )
    return {
        "day": day,
        "added": store.query("SELECT added FROM catalog_daily WHERE day = ?", (day,))[
            0
        ][0],
    }


def post(req):
    return rollup(db, req.cron.due)
