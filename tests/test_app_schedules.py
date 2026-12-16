"""Studio lifecycle over real frozen publications, workers and SQLite."""

import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime

import pytest
from starlette.testclient import TestClient

from nontainer_studio.app_schedules import DiscoveryDb
from nontainer_studio.server import build_app
from nontainer_studio.session import ReservedSessionError
from nontainer_studio.sessions import Registry


def studio(path):
    registry = Registry(store=path, model_factory=lambda *a: None)
    registry._build_agent = lambda *a, **kw: None
    return registry


def seed(session):
    session.db.execute("CREATE TABLE writes (fire TEXT)")
    session.db.execute("CREATE TABLE reminders (id TEXT, due TEXT)")
    session.ws.files.write(
        "app/api/_cron.py",
        """from host import db

def get():
    return [{"id": key, "at": due, "route": "_send"} for key, due in db.query("SELECT * FROM reminders")]
""",
    )
    session.ws.files.write(
        "app/api/_send.py",
        """from host import db, cron
from datetime import datetime

def post(req):
    db.execute("INSERT INTO writes VALUES (?)", (req.cron.fire,))
    datetime.fromisoformat(req.cron.due)
    cron.changed()
    return {"ok": True}
""",
    )


def remind(session, due):
    session.db.execute(
        "INSERT INTO reminders VALUES (?, ?)",
        ("send", datetime.fromtimestamp(due, UTC).isoformat()),
    )


def test_headless_author_deletion_and_restart(tmp_path):
    now = int(time.time())
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        remind(session, now)
        app = reg.publish("author")
        token = app["token"]
        entry = reg._manifest()["apps"][token]
        deployment = entry["deployment"]
        assert deployment not in (token, entry["db"], "v1", "author")
        assert app["scheduled"] and app["headless"]
        host = reg.app_schedules
        pending = reg.app_schedule_status(token)
        assert pending["discovering"] and pending["discovery_error"] is None
        reg.delete(session)
        assert len(host.tick(now)) == 1, reg.app_schedule_status(token)
        host.clock.drain()
        assert not reg.app_schedule_status(token)["discovering"]
        row = reg.app_schedule_status(token)["schedules"][0]
        assert row["last"]["state"] == "ok", row
        assert row["next_due"] is None
    with closing(studio(tmp_path)) as reg:
        assert reg._manifest()["apps"][token]["deployment"] == deployment
        assert not reg.app_schedules.tick(now + 1)
        assert reg.app_schedule_status(token)["history"][0]["version"] == "v1"
        assert len(reg._app_db(entry).query("SELECT * FROM writes")) == 1


def test_version_switch_and_db_refresh(tmp_path):
    now = int(time.time())
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        assert not host.tick(now)
        remind(session, now + 2)
        assert not host.tick(now + 1)
        assert reg.app_schedule_status(token)["schedules"][0]["next_due"] == now + 2
        session.ws.files.write("app/index.html", "dashboard")
        assert not reg.publish("author")["headless"]
        assert len(host.tick(now + 2)) == 1
        host.clock.drain()
        assert reg.set_current(token, "v1")["headless"]
        assert not host.tick(now + 4)
        assert len(session.db.query("SELECT * FROM writes")) == 1
        assert reg.app_schedule_status(token)["history"][0]["version"] == "v2"
        session.ws.files.fs.remove("/workspace/app/api/_cron.py")
        assert not reg.publish("author")["scheduled"]
        assert reg.app_schedule_status(token)["schedules"] == []
        assert read_status(session)["state"] == "no_schedule_file"
        reg.set_current(token, "v2")
        assert not host.tick(now + 5)
        assert len(session.db.query("SELECT * FROM writes")) == 1


def test_unpublish_cancels_old_job_but_keeps_visitor_db_until_release(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        now = int(time.time())
        remind(session, now)
        session.ws.files.write(
            "app/api/_send.py",
            """from host import db
def post(req):
    db.execute("INSERT INTO writes VALUES ('started')")
    while True:
        db.query("SELECT 1")
""",
        )
        token = reg.publish("author")["token"]
        entry = reg._manifest()["apps"][token]
        host = reg.app_schedules
        (run,) = host.tick(now)
        deadline = time.monotonic() + 5
        while not session.db.query("SELECT * FROM writes"):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        session.ws.files.write("app/api/status.py", "def get(req): return {}")
        reg.publish("author")
        assert not host.tick(now + 1)
        assert host.retired
        visitor = reg.acquire_snapshot(token)
        reg.delete(session)
        reg.unpublish(token)
        assert not host.tick(now + 2)
        host.clock.drain()
        assert host.registry.snapshot(run.deployment).history[0].state == "cancelled"
        assert not host.tick(now + 3)
        assert not host.active and not host.retired
        assert session.db.query("SELECT * FROM writes") == [("started",)]
        reg.release_snapshot(visitor)
        assert entry["db"] not in reg._dbs


def test_discovery_sqlite_read_only(tmp_path):
    path = tmp_path / "live.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE t(value)")
    reader = DiscoveryDb(path)
    for sql in [
        "INSERT INTO t VALUES(1) RETURNING value",
        "DROP TABLE t",
        "PRAGMA query_only=OFF",
        "ATTACH ':memory:' AS other",
        "CREATE TEMP TABLE scratch(value)",
    ]:
        with pytest.raises(sqlite3.DatabaseError):
            reader.query(sql)
    assert reader.query("SELECT * FROM t") == []


def test_read_only_schedule_status_and_private_routes(tmp_path):
    reg = studio(tmp_path)
    with TestClient(build_app(reg)) as client:
        session = reg.open("author")
        seed(session)
        session.ws.files.write(
            "app/api/_cron.py",
            """def get():
    return [{"id":"daily", "cron":"@daily", "route":"_send"}, {"id":"bad"}]
""",
        )
        assert client.get("/api/sessions/author/app").json()["headless"]
        app = client.post("/api/sessions/author/publish", json={}).json()
        assert app["headless"] and app["scheduled"]
        assert client.get("/api/apps").json()["apps"][0]["headless"]
        for name in ("_send", "_cron"):
            assert client.post(app["url"] + "api/" + name).status_code == 404
        url = f"/api/apps/{app['token']}/schedules"
        assert client.get(url).json()["enabled"]
        for action in ("enable", "disable", "daily/pause", "daily/resume"):
            assert client.post(url + "/" + action, json={}).status_code in (404, 405)
        deadline = time.monotonic() + 8
        while not (rows := client.get(url).json()["schedules"]):
            assert time.monotonic() < deadline, client.get(url).json()
            time.sleep(0.1)
        assert rows[0]["error"]
        assert rows[1]["next_due"] > time.time()


def test_cold_dud_host_suspends_instead_of_weakening_deadlines(tmp_path, monkeypatch):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        token = reg.publish("author")["token"]
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud")
    with closing(studio(tmp_path)) as reg:
        assert "hard deadlines" in reg.app_schedule_status(token)["discovery_error"]
        assert not reg.app_schedules.desired


def test_read_only_discovery_failures_never_dispatch(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        for action in [
            'db.query("INSERT INTO writes VALUES (1) RETURNING fire")',
            "from host import cron",
            "from host import testdb",
        ]:
            session.ws.files.write(
                "app/api/_cron.py",
                f"from host import db\ndef get():\n    {action}\n    return []",
            )
            token = reg.publish("author")["token"]
            assert not reg.app_schedules.tick()
            error = reg.app_schedule_status(token)["discovery_error"]
            assert error and error != "awaiting discovery"
        assert session.db.query("SELECT * FROM writes") == []


def test_cached_visitor_hint_and_periodic_refresh(tmp_path):
    from nontainer.apps import AppRuntime, request

    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        session.ws.files.write(
            "app/api/hint.py",
            """from host import cron
def post(req):
    cron.changed()
    return {}
""",
        )
        token = reg.publish("author")["token"]
        visitor = AppRuntime(reg.resolve(token), reg.apps, frozen=True)
        host = reg.app_schedules
        dep = reg._manifest()["apps"][token]["deployment"]
        now = time.time()
        host.tick(now)

        def generation():
            return host.registry.snapshot(dep).generation

        previous = generation()
        assert visitor.dispatch(request("POST", "/api/hint")).status == 200
        host.tick(now + 3)
        assert generation() == previous + 1
        host.tick(now + 4)
        assert generation() == previous + 1
        host.tick(now + 304)
        assert generation() == previous + 2


def test_legacy_published_app_starts_automatically(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        token = reg.publish("author")["token"]
        session.ws.files.write("app/index.html", "dashboard")
        reg.publish("author")
        manifest = reg._manifest()
        entry = manifest["apps"][token]
        del entry["deployment"]
        for row in entry["versions"].values():
            del row["headless"], row["scheduled"]
        reg._save_manifest(manifest)
    with closing(studio(tmp_path)) as reg:
        (app,) = reg.list_apps()
        assert app["scheduled"] and not app["headless"]
        assert "schedules_enabled" not in app
        assert reg.set_current(token, "v1")["headless"]
        assert reg.app_schedules.desired
        assert not reg.app_schedules.tick()
        assert reg.app_schedule_status(token)["enabled"]


def test_recycled_version_name_reopens_the_new_publication(tmp_path):
    now = int(time.time())
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        assert not host.tick(now)
        session.ws.files.write("app/index.html", "dashboard")
        reg.publish("author")
        reg.delete_version(token, "v1")
        session.ws.files.write(
            "app/api/_send.py",
            """from host import db
def post(req):
    db.execute("INSERT INTO writes VALUES ('replacement')")
    return {}
""",
        )
        reg.publish("author", version="v1")
        remind(session, now + 1)
        assert len(host.tick(now + 1)) == 1
        host.clock.drain()
        assert session.db.query("SELECT * FROM writes") == [("replacement",)]


def test_interval_policy_and_display(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_APP_MIN_INTERVAL", "1m")
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        session.ws.files.write(
            "app/api/_cron.py",
            """def get():
    return [{"id": "fast", "every": "10s", "route": "_send"},
            {"id": "poll", "every": "420s", "route": "_send"}]
""",
        )
        help_text = session.ws.terminal("ws-app-cron --help").stdout
        assert "1m live, 5s in tests" in help_text
        entries = json.loads(session.ws.terminal("ws-app-cron list").stdout)
        assert entries[0]["every"] == "10s"
        preview = session.ws.terminal("ws-app-cron next fast")
        assert (
            preview and "test only" in preview.stdout and "every 10s" in preview.stdout
        )
        token = reg.publish("author")["token"]
        now = int(time.time())
        assert not reg.app_schedules.tick(now)
        fast, poll = reg.app_schedule_status(token)["schedules"]
        assert "minimum interval is 1m" in fast["error"] and fast["next_due"] is None
        assert poll["every"] == "7m" and poll["next_due"] == now + 420
        assert read_status(session, fast["id"])["state"] == "invalid"
        live = read_status(session, poll["id"])
        assert live["state"] == "scheduled" and live["every"] == "7m"
        assert datetime.fromisoformat(live["next_due"]).timestamp() == now + 420


@pytest.mark.parametrize("value", ["", "0s", "-2s", "1.5s", "bogus"])
def test_invalid_app_minimum_fails_at_startup(tmp_path, monkeypatch, value):
    monkeypatch.setenv("NONTAINER_STUDIO_APP_MIN_INTERVAL", value)
    with pytest.raises(ValueError, match="NONTAINER_STUDIO_APP_MIN_INTERVAL"):
        studio(tmp_path)


@pytest.mark.parametrize("seconds", [2, 5, 30])
def test_app_minimum_shared_by_clock_and_author(tmp_path, monkeypatch, seconds):
    key = "NONTAINER_STUDIO_APP_MIN_INTERVAL"
    if seconds == 5:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, f"{seconds}s")
    with closing(studio(tmp_path)) as reg:
        monkeypatch.setenv(key, "1m")  # The host already chose its policy.
        session = reg.open("author")
        seed(session)
        ws = session.ws
        help_text = ws.terminal("ws-app-cron --help").stdout
        assert f"{seconds}s live, {min(5, seconds)}s in tests" in help_text
        ws.files.write(
            "app/api/_cron.py",
            "def get(): return "
            + repr(
                [
                    dict(id="tick", every=f"{seconds}s", route="_send"),
                    dict(id="early", every=f"{seconds - 1}s", route="_send"),
                ]
            ),
        )
        ws.commit()
        preview = ws.terminal("ws-app-cron next tick")
        assert preview and "test only" not in preview.stdout
        host = reg.app_schedules
        now = int(time.time()) + 1
        assert not host.tick(now)
        assert (
            f"minimum interval is {seconds}s" in read_status(session, "early")["error"]
        )
        assert not host.tick(now + seconds - 1)
        (run,) = host.tick(now + seconds)
        host.clock.drain()
        assert run.id == "tick" and run.due == now + seconds
        assert len(session.db.query("SELECT * FROM writes")) == 1


def test_published_counter_without_visitors(tmp_path):
    now = int(time.time()) + 1
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        result = session.ws.terminal(
            "cp -r skills/building-apps/starters/counter/app ."
        )
        assert result.exit_code == 0, result
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        assert not host.tick(now)
        for delta in (60, 240):
            assert len(host.tick(now + delta)) == 1
            host.clock.drain()
        assert not host.tick(now + 120)
        assert session.db.query("SELECT value FROM tick_counter") == [(2,)]
        status = reg.app_schedule_status(token)
        assert [r["coalesced"] for r in status["history"]] == [2, 0]
        assert status["schedules"][0]["next_due"] == now + 300


def test_host_worker_and_studio_clock_share_published_occurrences(tmp_path):
    """An embedder can run one slot and return control to Studio's local clock."""
    from concurrent.futures import ThreadPoolExecutor

    from nontainer.apps import AppScheduleClock, AppScheduleResult, AppScheduleRun

    from nontainer_studio.app_schedules import scheduled_runtime

    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        session.ws.files.write(
            "app/api/_cron.py",
            'def get(): return [{"id":"send","every":"1m","route":"_send"}]',
        )
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        entry = reg._manifest()["apps"][token]
        deployment, version = entry["deployment"], entry["current"]
        publication = reg._store.publication(entry["pub"])
        path = reg._store.path / entry["db"]
        now = int(time.time()) + 1

        def execute(run: AppScheduleRun):
            with scheduled_runtime(
                publication,
                run.version,
                reg._python_config,
                path,
                host.registry,
                hint=remote.hint(run.deployment),
            ) as jobs:
                response = jobs.dispatch_scheduled(
                    run.route,
                    id=run.id,
                    due=datetime.fromtimestamp(run.due, UTC),
                    fire=run.fire,
                    body=run.body,
                )
                return AppScheduleResult(
                    "ok" if 200 <= response.status < 300 else "failed"
                )

        with (
            ThreadPoolExecutor(1) as pool,
            scheduled_runtime(
                publication, version, reg._python_config, path, host.registry
            ) as reader,
            closing(
                AppScheduleClock(
                    host.registry, submit=lambda run: pool.submit(execute, run)
                )
            ) as remote,
        ):
            remote.watch(deployment, version, discovery=reader)
            assert not remote.tick(now)
            (first,) = remote.tick(now + 60)
            remote.drain()
            assert reg.app_schedule_status(token)["history"][0]["state"] == "ok"
        # A fresh Studio watch cannot replay the external worker's slot.
        assert not host.tick(now + 60)
        (second,) = host.tick(now + 120)
        host.clock.drain()
        assert session.db.query("SELECT fire FROM writes ORDER BY rowid") == [
            (first.fire,),
            (second.fire,),
        ]
        history = reg.app_schedule_status(token)["history"]
        assert [(row["due"], row["state"]) for row in history] == [
            (now + 120, "ok"),
            (now + 60, "ok"),
        ]


def test_claimed_interval_slot_and_hole_after_restart_and_version_switch(tmp_path):
    now = int(time.time()) + 1.125
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        session.ws.files.write(
            "app/api/_cron.py",
            'def get(): return [{"id":"send","every":"1m","route":"_send"}]',
        )
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        assert not host.tick(now)
        for i in (1, 2, 3, 5, 6, 7):
            assert len(host.tick(now + i * 60)) == 1
            host.clock.drain()
        assert len(session.db.query("SELECT * FROM writes")) == 6

    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        host = reg.app_schedules
        assert not host.tick(now + 420)
        for minute in (2, 4, 6):
            at = datetime.fromtimestamp(now + 60 * minute, UTC).isoformat()
            row = dict(id="send", at=at, route="_send")
            session.ws.files.write("app/api/_cron.py", f"def get(): return {[row]!r}")
            reg.publish("author")
            runs = host.tick(now + 421)
            host.clock.drain()
            assert len(runs) == int(minute == 4)
            status = reg.app_schedule_status(token)
            assert status["schedules"][0]["at"] == now + 60 * minute
            assert status["schedules"][0]["next_due"] is None
        assert len(session.db.query("SELECT DISTINCT fire FROM writes")) == 7
        assert len(session.db.query("SELECT * FROM writes")) == 7


def test_dense_one_shots_share_rate_limit_and_report_unclaimed_wait(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        now = int(time.time()) + 1
        for i in range(4):
            session.db.execute(
                "INSERT INTO reminders VALUES (?, ?)",
                (str(i), datetime.fromtimestamp(now, UTC).isoformat()),
            )
        token = reg.publish("author")["token"]
        host = reg.app_schedules
        assert len(host.tick(now)) == 2
        host.clock.drain()
        assert not host.tick(now + 0.5)
        rows = reg.app_schedule_status(token)["schedules"]
        assert [r["deferred"] for r in rows] == [
            None,
            None,
            {"due": now, "reason": "rate_limit", "since": now},
            {"due": now, "reason": "rate_limit", "since": now},
        ]
        pending = read_status(session, "2")
        assert pending["state"] == "deferred"
        assert pending["deferred"]["reason"] == "rate_limit"
        assert datetime.fromisoformat(pending["deferred"]["since"]).timestamp() == now
        deployment = reg._manifest()["apps"][token]["deployment"]
        host.registry.set_hold(deployment, "2", "external policy")
        held = reg.app_schedule_status(token)
        assert held["schedules"][2]["deferred"] is None
        assert [r.id for r in host.tick(now + 1)] == ["3"]
        host.clock.drain()
        status = reg.app_schedule_status(token)
        assert status["schedules"][3]["stats"]["last_wait"] == 1
        assert status["discovery"]["reads"] >= 3
        assert status["claim_bytes"] > 0
        host.registry.set_hold(deployment, "2", None)
        assert [r.id for r in host.tick(now + 2)] == ["2"]
        host.clock.drain()
        assert all(
            not r["deferred"] for r in reg.app_schedule_status(token)["schedules"]
        )
        assert len(session.db.query("SELECT * FROM writes")) == 4


def read_status(session, name="send"):
    result = session.ws.terminal("ws-app-cron status " + name)
    assert result, result
    return json.loads(result.stdout)


def test_author_status_is_read_only_and_compares_served_version(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        assert read_status(session)["state"] == "no_schedule_file"
        seed(session)
        now = int(time.time()) + 1
        remind(session, now)
        token = reg.publish("author")["token"]
        assert read_status(session)["state"] == "discovering"
        host = reg.app_schedules
        assert len(host.tick(now)) == 1
        host.clock.drain()
        assert read_status(session, "absent")["state"] == "unknown_id"
        session.ws.files.write("app/index.html", "second")
        reg.publish("author")
        assert not host.tick(now + 1)
        assert read_status(session)["draft_differs"] is False
        reg.set_current(token, "v1")
        assert not host.tick(now + 2)
        before = reg.app_schedule_status(token)
        status = read_status(session)
        assert status["version"] == "v1" and status["draft_differs"] is True
        assert status["state"] == "finished" and not status["hold"]
        assert status["last"]["state"] == "ok" and status["last"]["version"] == "v1"
        assert status["next_due"] is None
        assert token not in json.dumps(status)
        assert before == reg.app_schedule_status(token)
        reg.set_current(token, "v2")
        assert not host.tick(now + 3)
        session.ws.files.write("app/logs/test", "ignored")
        session.ws.files.write("notes", "ignored")
        assert not read_status(session)["draft_differs"]
        session.ws.files.write("app/api/_cron.py", "raise RuntimeError('never run')")
        assert read_status(session)["draft_differs"]
        assert len(session.db.query("SELECT * FROM writes")) == 1
        reg.publish("author")
        assert not host.tick(now + 4)
        failed = read_status(session)
        assert failed["state"] == "discovery_failed" and failed["discovery_error"]
        assert failed["next_due"] is None and failed["last"]["version"] == "v1"
        reg.unpublish(token)
        assert read_status(session)["source"] == "working"
        assert read_status(session)["state"] == "discovering"


def test_status_does_not_follow_db_sharing_or_slug_reuse(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        token = reg.publish("author")["token"]
        for other in (reg.open("other"), reg.fork(session)):
            report = read_status(other)
            assert report["source"] == "working" and not report["last"]
            assert report["enabled"] == (other.name != "other")
            assert other.ws.terminal(f"ws-app-cron status send {token}").exit_code == 2
        reg.delete(session)
        with pytest.raises(ReservedSessionError):
            reg.open("author")
        reg.unpublish(token)
        assert read_status(reg.open("author"))["state"] == "no_schedule_file"


def test_working_switch_preserves_claims_and_history(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        now = int(time.time()) + 1
        remind(session, now)
        session.ws.commit()
        host = reg.app_schedules
        assert read_status(session)["state"] == "discovering"
        result = reg.working_schedule_status("author")
        assert result["source"] == "working" and result["discovering"]
        assert len(host.tick(now)) == 1, reg.working_schedule_status("author")
        host.clock.drain()
        assert read_status(session)["last"]["state"] == "ok"
        token = reg.publish("author")["token"]
        assert not reg.unpublish_effect(token)
        assert not host.tick(now + 1)
        report = read_status(session)
        assert report["source"] == "published" and report["state"] == "finished"
        assert report["last"]["version"] == result["version"]
        with pytest.raises(KeyError):
            reg.working_schedule_status("author")
        session.ws.files.write("app/index.html", "draft")
        session.ws.commit()
        assert reg.unpublish_effect(token) == "switch"
        reg.publish("author")
        assert not reg.unpublish_effect(token)
        reg.set_current(token, "v1")
        assert reg.unpublish_effect(token) == "switch"
        reg.unpublish(token)
        assert not reg.list_apps()
        assert not host.tick(now + 2)
        assert read_status(session)["state"] == "finished"
        assert not host.tick(now + 3)
        assert len(session.db.query("SELECT * FROM writes")) == 1
        assert len(reg.working_schedule_status("author")["history"]) == 1
        assert reg.publish("author")["scheduled"]


def test_working_refresh_restart_and_delete(tmp_path):
    now = int(time.time()) + 1
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        session.ws.commit()
        assert not reg.list_apps()
    with closing(studio(tmp_path)) as reg:
        host = reg.app_schedules
        assert not host.tick(now)
        assert not reg._sessions
        session = reg.open("author")
        first = read_status(session)["version"]
        session.ws.files.write("notes", "unrelated")
        session.ws.commit()
        assert not host.tick(now + 1)
        assert read_status(session)["version"] == first
        session.ws.files.write(
            "app/api/_send.py",
            """from host import db
def post(req):
    db.execute("INSERT INTO writes VALUES ('second')")
    return {}
""",
        )
        session.ws.commit()
        remind(session, now + 2)
        assert len(host.tick(now + 2)) == 1, reg.working_schedule_status("author")
        host.clock.drain()
        assert session.db.query("SELECT * FROM writes") == [("second",)]
        assert read_status(session)["version"] != first
        child = reg.fork(session)
        assert reg.working_schedule_status(child.name)["enabled"]
        reg.delete(child)
        reg.delete(session)
        assert not host.tick(now + 3)
        assert not host.working and not host.active
        assert not reg.working_schedule_status(reg.open("author").name)["enabled"]


def test_private_counter_keeps_anchor_and_published_code_wins(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        ws = session.ws
        assert ws.terminal("cp -r skills/building-apps/starters/counter/app .")
        host = reg.app_schedules
        now = int(time.time()) + 1
        assert not host.tick(now)
        token = reg.publish("author")["token"]
        assert not host.tick(now + 25)
        ws.files.write("app/api/_cron.py", "def get(): return []")
        ws.commit()
        assert len(host.tick(now + 60)) == 1
        host.clock.drain()
        assert session.db.query("SELECT value FROM tick_counter") == [(1,)]
        assert read_status(session, "tick")["draft_differs"]
        assert reg.unpublish_effect(token) == "switch"
        reg.unpublish(token)
        assert not host.tick(now + 120)
        assert read_status(session, "tick")["state"] == "unknown_id"
        assert session.db.query("SELECT value FROM tick_counter") == [(1,)]


def test_private_status_is_read_only_and_owner_scoped(tmp_path):
    reg = studio(tmp_path)
    with TestClient(build_app(reg)) as client:
        session = reg.open("author")
        seed(session)
        session.ws.commit()
        url = "/api/sessions/author/app/schedules"
        assert client.get(url).json()["source"] == "working"
        assert client.get(url).json()["enabled"]
        for action in ("enable", "disable", "daily/pause", "daily/resume"):
            assert client.post(url + "/" + action, json={}).status_code in (404, 405)
        assert client.get("/api/apps").json()["apps"] == []
        token = reg.publish("author")["token"]
        assert client.get(url).status_code == 404
        session.ws.files.remove("app/api/_cron.py")
        session.ws.commit()
        path = f"/api/apps/{token}/schedules"
        assert client.get(path + "?unpublish=1").json()["effect"] == "no_schedule_file"
        reg.unpublish(token)
        assert not client.get(url).json()["enabled"]
        probe = client.get("/api/sessions/author/app").json()
        assert probe["has_schedules"] and not probe.get("scheduled")


def test_working_jobs_see_only_committed_app_files(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        ws = session.ws
        ws.files.write("private.txt", "author only")
        ws.files.write("app/logs/ignored", "author only")
        ws.files.write(
            "app/api/_send.py",
            """from host import db
import os

def post(req):
    assert not os.path.exists('/workspace/private.txt')
    assert not os.path.exists('/workspace/app/logs/ignored')
    db.execute("INSERT INTO writes VALUES ('committed')")
    return {}
""",
        )
        ws.commit()
        now = int(time.time()) + 1
        remind(session, now)
        # A terminal call normally commits all pending writes on return.
        ws.autocommit = False
        ws.files.fs.write(
            "/workspace/app/api/_send.py", b"raise RuntimeError('staged')"
        )
        assert ws.uncommitted
        assert read_status(session)["draft_differs"]
        assert ws.uncommitted
        host = reg.app_schedules
        assert len(host.tick(now)) == 1, json.dumps(
            reg.working_schedule_status("author")
        )
        host.clock.drain()
        assert session.db.query("SELECT * FROM writes") == [("committed",)], (
            read_status(session)
        )
        assert ws.uncommitted
        assert not reg.list_apps()


def test_working_schedule_tracks_file_removal_and_return(tmp_path):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        now = int(time.time()) + 1
        remind(session, now + 5)
        ws = session.ws
        code = ws.files.read("app/api/_cron.py")
        ws.commit()
        host = reg.app_schedules
        assert not host.tick(now)
        ws.files.remove("app/api/_cron.py")
        ws.commit()
        assert not host.tick(now + 5)
        assert not host.active
        assert read_status(session)["state"] == "no_schedule_file"
        ws.files.write("app/api/_cron.py", code)
        ws.commit()
        assert len(host.tick(now + 6)) == 1
        host.clock.drain()
        assert len(session.db.query("SELECT * FROM writes")) == 1


def test_unavailable_working_revision_blocks_stale_jobs_then_recovers(
    tmp_path, monkeypatch
):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        seed(session)
        now = int(time.time()) + 1
        remind(session, now + 5)
        session.ws.commit()
        host = reg.app_schedules
        assert not host.tick(now)
        session.ws.files.write("app/index.html", "new")
        session.ws.commit()

        def unavailable(*args, **kwargs):
            raise OSError("failed to open commit")

        with monkeypatch.context() as patch:
            patch.setattr(reg._store, "resolve", unavailable)
            assert not host.tick(now + 5)
            assert (
                reg.working_schedule_status("author")["discovery_error"]
                == "failed to open commit"
            )
            assert not host.active
        assert len(host.tick(now + 6)) == 1
        host.clock.drain()
        assert len(session.db.query("SELECT * FROM writes")) == 1


@pytest.mark.parametrize("published", [False, True])
def test_old_studio_disable_and_manual_holds_retired_on_restart(tmp_path, published):
    now = int(time.time()) + 1
    with closing(studio(tmp_path)) as reg:
        session = reg.open("owner")
        seed(session)
        session.ws.commit()
        if published:
            token = reg.publish("owner")["token"]
        assert not reg.app_schedules.tick(now)
        manifest = reg._manifest()
        row = (
            manifest["apps"][token]
            if published
            else manifest["sessions"]["owner"]["app_schedule"]
        )
        row["enabled"] = False
        dep = row["deployment"]
        reg._save_manifest(manifest)
        registry = reg.app_schedules.registry
        registry.set_hold(dep, "send", "paused in Studio")
        registry.set_hold(dep, "external", "host policy")
        registry.bind(dep, registry.snapshot(dep).version, now=now, enabled=False)
        remind(session, now + 20)
    with closing(studio(tmp_path)) as reg:
        host = reg.app_schedules
        view = host.registry.snapshot(dep)
        assert view.enabled and view.holds == {"external": "host policy"}
        assert len(host.tick(now + 20)) == 1
        host.clock.drain()
        assert host.registry.snapshot(dep).history[0].state == "ok"


def test_auto_discovery_ignores_empty_sessions_and_follows_forks(tmp_path):
    with closing(studio(tmp_path)) as reg:
        owner = reg.create()
        host = reg.app_schedules
        assert not host.tick()
        assert not host.working and not host.desired
        assert "app_schedule" not in reg._manifest()["sessions"][owner.name]
        seed(owner)
        owner.ws.commit()
        child = reg.fork(owner)
        assert not host.tick()
        assert set(host.working) == {owner.name, child.name}
        assert len(host.active) == 2
        assert (
            host.working[owner.name]["deployment"]
            != host.working[child.name]["deployment"]
        )
        assert owner.db is child.db


def test_unpublish_detects_new_schedules_behind_a_plain_publication(tmp_path):
    with closing(studio(tmp_path)) as reg:
        owner = reg.open("author")
        owner.ws.files.write("app/index.html", "first")
        token = reg.publish("author")["token"]
        owner.ws.files.write("app/index.html", "second")
        owner.ws.commit()
        assert reg.unpublish_effect(token) is None
        seed(owner)
        owner.ws.commit()
        now = int(time.time()) + 1
        remind(owner, now)
        host = reg.app_schedules
        assert not host.tick(now)
        assert not host.desired
        assert reg.unpublish_effect(token) == "start"
        reg.unpublish(token)
        assert len(host.tick(now + 1)) == 1
        host.clock.drain()
        assert len(owner.db.query("SELECT * FROM writes")) == 1


@pytest.mark.parametrize("private", [True, False])
def test_history_survives_without_any_scheduled_publications(tmp_path, private):
    with closing(studio(tmp_path)) as reg:
        session = reg.open("author")
        session.ws.files.write("app/index.html", "dashboard")
        if not private:
            assert not reg.publish("author")["has_schedules"]
        seed(session)
        now = int(time.time()) + 1
        remind(session, now)
        session.ws.commit()
        if not private:
            assert reg.publish("author")["version"] == "v2"
        host = reg.app_schedules
        assert len(host.tick(now)) == 1
        host.clock.drain()
        session.ws.files.remove("app/api/_cron.py")
        session.ws.commit()
        assert not host.tick(now + 1)
        published = reg.publish("author")
        assert published["has_schedules"] and not published["scheduled"]
        token = published["token"]
        if not private:
            assert reg.delete_version(token, "v2")["has_schedules"]
    with closing(studio(tmp_path)) as reg:
        assert reg.list_apps()[0]["has_schedules"]
        assert reg.app_schedule_status(token)["history"][0]["state"] == "ok"
        assert reg.unpublish_effect(token) is None
        reg.unpublish(token)
        assert reg.working_schedule_status("author")["history"][0]["state"] == "ok"
