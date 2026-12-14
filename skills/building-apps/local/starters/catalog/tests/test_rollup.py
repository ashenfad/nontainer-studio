from app.api._rollup import rollup
from host import testdb


def test_yesterday_once():
    testdb.reset()
    testdb.execute("CREATE TABLE catalog(title TEXT, added_day TEXT)")
    testdb.executemany(
        "INSERT INTO catalog VALUES (?, ?)",
        [("Clay", "2030-01-01"), ("Ink", "2030-01-01"), ("Wood", "2030-01-02")],
    )
    for _ in range(2):
        assert rollup(testdb, "2030-01-02T02:00:00+00:00") == {
            "day": "2030-01-01",
            "added": 2,
        }
    assert testdb.query("SELECT * FROM catalog_daily") == [("2030-01-01", 2)]
