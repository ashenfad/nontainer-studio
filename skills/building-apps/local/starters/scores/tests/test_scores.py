"""Run ws-pytest -v. The handler already uses the test database.

Reset the app's local test database between cases. The call helper
takes a JSON body with json= and returns .status and .json.
"""

from host import call, testdb


def test_a_posted_name_is_the_first_one_back():
    testdb.reset()
    assert call("scores", "POST", json={"name": "ann"}).status == 200
    assert call("scores", "POST", json={"name": "bo"}).status == 200
    resp = call("scores", params={"limit": "1"})
    assert resp.status == 200
    assert resp.json == {"scores": ["bo"]}


def test_an_empty_store_answers_with_no_scores():
    testdb.reset()
    resp = call("scores")
    assert resp.status == 200
    assert resp.json == {"scores": []}


def test_a_malformed_limit_is_the_callers_error():
    testdb.reset()
    resp = call("scores", params={"limit": "many"})
    assert resp.status == 400
    assert "limit" in resp.json["error"]


def test_a_blank_name_is_refused_and_nothing_is_stored():
    testdb.reset()
    assert call("scores", "POST", json={"name": "   "}).status == 400
    assert call("scores").json == {"scores": []}


def test_a_name_that_is_not_text_is_refused():
    testdb.reset()
    resp = call("scores", "POST", json={"name": 7})
    assert resp.status == 400
    assert "name" in resp.json["error"]
