from host import call, testdb


def test_edit_and_cancel():
    testdb.reset()
    data = {"id": 1, "note": "Return book", "due": "2030-01-02T09:00"}
    assert call("reminders", "POST", json=data, db=testdb).status == 400
    data["due"] = "2030-01-02T09:00Z"
    assert call("reminders", "POST", json=data, db=testdb).ok
    data["due"] = "2030-01-02T11:00+01:00"
    assert call("reminders", "POST", json=data, db=testdb).json == [
        {
            "id": 1,
            "note": "Return book",
            "due": "2030-01-02T10:00:00+00:00",
            "ready": False,
        }
    ]
    assert call("reminders", "DELETE", json={"id": 1}, db=testdb).json == []
