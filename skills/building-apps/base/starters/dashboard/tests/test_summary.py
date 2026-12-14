"""Run ws-pytest -v to create sample data and exercise the dashboard.

Once you switch to real data, replace the fixture and assertions.
Never overwrite existing rows with the example dataset.
"""

import os

import pandas as pd

from host import call

DATA = "/workspace/app/data/records.parquet"

# Small and known, and deliberately not tidy: one row has a null value,
# which has to reach the page as null.
ROWS = [
    {"category": "a", "region": "north", "year": 2023, "value": 10.0},
    {"category": "a", "region": "south", "year": 2024, "value": 20.0},
    {"category": "b", "region": "north", "year": 2024, "value": 30.0},
    {"category": "b", "region": "south", "year": 2024, "value": None},
]


def _seed():
    """Write the parquet the handler reads. The directory first —
    to_parquet will not create it, and fails with 'Cannot save file
    into a non-existent directory'."""
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    if not os.path.exists(DATA):
        pd.DataFrame(ROWS).to_parquet(DATA)


def test_summary_returns_chart_ready_json():
    _seed()

    resp = call("summary")

    assert resp.status == 200
    body = resp.json
    assert set(body) == {"options", "total", "mean_value", "chart", "rows"}
    # Options come from the UNFILTERED frame, so they stay whole as the
    # user narrows.
    assert body["options"] == {"category": ["a", "b"], "region": ["north", "south"]}
    assert body["total"] == 4
    # Aggregated server-side into parallel arrays the frontend hands
    # straight to plotly — one point per year, not one per row.
    assert body["chart"] == {"x": [2023, 2024], "y": [10.0, 50.0]}
    assert len(body["rows"]) == 4
    # The null survives as null; JSON has no NaN, and a bare one in the
    # body would make res.json() throw in the browser.
    assert body["rows"][3]["value"] is None
    # The sample's named index is its `id` column: a stable row key.
    assert [row["id"] for row in body["rows"]] == [0, 1, 2, 3]


def test_a_filter_that_matches_nothing_is_not_an_error():
    _seed()

    resp = call("summary", params={"category": "a", "region": "east"})

    assert resp.status == 200
    body = resp.json
    # The SAME shape, so the page renders an empty state instead of
    # crashing on a missing key — and mean_value is None rather than
    # 0.0, because "nothing to average" is not "the average is zero".
    assert body["total"] == 0
    assert body["mean_value"] is None
    assert body["chart"] == {"x": [], "y": []}


def test_an_unknown_category_is_a_400():
    """The sad path. `raise HttpError(400, ...)` in the handler arrives
    here as a status, and the message rides in the JSON body the
    frontend's res.json() reads."""
    _seed()

    resp = call("summary", params={"category": "nope"})

    assert resp.status == 400
    assert "nope" in resp.json["error"]
