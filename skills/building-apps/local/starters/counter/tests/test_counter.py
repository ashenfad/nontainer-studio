from app.api._tick import increment
from host import call, testdb


def test_only_new_ticks_count():
    testdb.reset()
    assert call("counter").json == {"value": 0, "last_due": None}
    assert not testdb.query("SELECT name FROM sqlite_master WHERE name='tick_counter'")
    first = "2030-01-02T00:01:00+00:00"
    second = "2030-01-02T00:02:00+00:00"
    for due in (first, first, second, first):
        increment(testdb, due)
    assert call("counter").json == {"value": 2, "last_due": second}
    testdb.reset()
