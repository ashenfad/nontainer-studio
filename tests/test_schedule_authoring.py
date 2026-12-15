"""Run the skill templates as a Studio author, including private POSTs."""

import json
import sqlite3
from contextlib import closing

import pytest
from nontainer.apps import render_test_app
from nontainer.skills import frontmatter

from nontainer_studio.sessions import Registry


@pytest.fixture
def author(tmp_path):
    with closing(Registry(store=tmp_path, model_factory=lambda *a: None)) as reg:
        reg._build_agent = lambda *a, **kw: None
        session = reg.open("author")
        session.db.execute("CREATE TABLE writes(value)")
        session.db.execute("INSERT INTO writes VALUES ('live')")
        yield session
        assert session.db.query("SELECT * FROM writes") == [("live",)]
        assert session.db.query("SELECT name FROM sqlite_master") == [("writes",)]
        assert reg.list_apps() == []
        assert not reg.app_schedules.desired
        assert reg.app_schedules.registry.snapshot("simulation") is None


def terminal(ws, command):
    result = ws.terminal(command)
    assert result.exit_code == 0, result.stdout + result.stderr
    return result.stdout


def copy_example(ws, example):
    guide = ws.files.read(f"skills/building-apps/starters/{example}/ABOUT.md").decode()
    (command,) = [line for line in guide.splitlines() if line.startswith("cp -r ")]
    terminal(ws, command)
    output = terminal(ws, "ws-pytest -v")
    assert "1 passed" in output, output


def test_headless_catalog(author):
    ws = author.ws
    copy_example(ws, "catalog")
    db = ws.runtime.python_config.host_objects["testdb"]
    assert not ws.files.exists("app/index.html")
    assert "test environment" in terminal(ws, "ws-app-cron --help")
    db.execute("DELETE FROM catalog_daily")
    head = ws.head
    (entry,) = json.loads(terminal(ws, "ws-app-cron list"))
    assert entry["cron"] == "0 2 * * *"
    assert entry["route"] == "_rollup"
    assert not db.query("SELECT * FROM catalog_daily")
    assert ws.terminal("ws-app-cron test catalog 2030-01-02T02:00").exit_code == 2
    assert "not due" in ws.terminal("ws-app-cron test catalog 2030-01-02T01:00Z").stderr
    assert not db.query("SELECT * FROM catalog_daily")
    for _ in range(2):
        report = terminal(ws, "ws-app-cron test catalog 2030-01-02T03:00+01:00")
        assert "POST _rollup (test) 200" in report
    assert db.query("SELECT * FROM catalog_daily") == [("2030-01-01", 2)]
    assert ws.head == head


def test_inspect_then_simulate_next_catalog_run(author, monkeypatch):
    ws = author.ws
    help_text = terminal(ws, "ws-app-cron --help")
    assert "ws-app-cron next" in help_text and "one minute" in help_text
    assert "test environment: test" in help_text
    # Freeze only the draft command's reference instant, before the seeded rollup.
    monkeypatch.setattr("nontainer.apps.simulation.time", lambda: 1893542400)
    copy_example(ws, "catalog")
    db = ws.runtime.python_config.host_objects["testdb"]
    db.execute("DELETE FROM catalog_daily")
    preview = terminal(ws, "ws-app-cron next catalog -n 2")
    assert preview.splitlines()[1:] == ["2030-01-02T02:00:00Z", "2030-01-03T02:00:00Z"]
    assert not db.query("SELECT * FROM catalog_daily")
    report = terminal(ws, "ws-app-cron test catalog --next")
    assert "2030-01-02T02:00:00Z" in report and "POST _rollup (test) 200" in report
    assert db.query("SELECT * FROM catalog_daily") == [("2030-01-01", 2)]


def test_reminder_editor(author):
    pytest.importorskip("playwright")
    ws = author.ws
    copy_example(ws, "reminders")
    db = ws.runtime.python_config.host_objects["testdb"]
    db.reset()
    assert json.loads(terminal(ws, "ws-app-cron list")) == []
    report = author.runtime.test_app(
        [
            {"type": ["#note", "Return book"]},
            {"type": ["#due", "2030-01-02T09:00Z"]},
            {"click": "#save"},
            {"assert": "document.body.textContent.includes('Return book')"},
            {"click": "#edit-1"},
            {"type": ["#due", "2030-01-02T11:00:00.125+01:00"]},
            {"click": "#save"},
            {"assert": "document.body.textContent.includes('10:00:00.125000+00:00')"},
        ],
        bind={"db": "testdb"},
    )
    if report.load_error and "unavailable" in report.load_error:
        pytest.skip(report.load_error)
    assert report.ok, render_test_app(report)
    (entry,) = json.loads(terminal(ws, "ws-app-cron list"))
    assert entry["body"] == {"id": 1}
    assert (
        "not due" in ws.terminal("ws-app-cron test reminder-1 2030-01-02T09:00Z").stderr
    )
    assert db.query("SELECT ready FROM reminders") == [(0,)]
    terminal(ws, "ws-app-cron test reminder-1 2030-01-02T10:00:00.125Z")
    assert db.query("SELECT ready FROM reminders") == [(1,)]
    report = author.runtime.test_app(
        [
            {
                "assert": "document.querySelector('[data-key]').textContent.includes('Due')"
            },
            {"click": "#edit-1"},
            {"type": ["#note", "Return two books"]},
            {"click": "#save"},
            {
                "assert": "document.querySelector('[data-key]').textContent.includes('Return two books')"
            },
        ],
        bind={"db": "testdb"},
    )
    assert report.ok, render_test_app(report)
    assert db.query("SELECT ready, note FROM reminders") == [(1, "Return two books")]
    assert json.loads(terminal(ws, "ws-app-cron list")) == []


def test_failed_discovery_and_post(author):
    ws = author.ws
    db = ws.runtime.python_config.host_objects["testdb"]
    db.reset(copy=True)
    ws.files.write(
        "app/api/_write.py",
        """from host import db as store

def post(req):
    store.execute("INSERT INTO writes VALUES (?)", (req.cron.due,))
    db.execute("INSERT INTO writes VALUES (?)", (req.cron.fire,))
    raise HttpError(409, "job conflict")
""",
    )
    command = "ws-app-cron test write 2030-01-02T02:00Z"
    db.execute("ATTACH DATABASE ? AS other", (author.db._path,))
    ws.files.write(
        "app/api/_cron.py", "def get(): return db.query('SELECT * FROM other.writes')"
    )
    result = ws.terminal("ws-app-cron list")
    assert result.exit_code and "attached databases" in result.stderr, result
    db.execute("DETACH DATABASE other")
    for action in [
        'db.query("DELETE FROM writes RETURNING value")',
        "from host import testdb",
        "from host import cron",
        "return [{'id':'write', 'cron':'@daily', 'route':'_missing'}]",
    ]:
        ws.files.write("app/api/_cron.py", f"def get():\n    {action}\n")
        result = ws.terminal(command)
        assert result.exit_code and "discovery (test)" in result.stderr, result
        assert db.query("SELECT * FROM writes") == [("live",)]
    ws.files.write(
        "app/api/_cron.py",
        """def get():
    return [{"id":"write", "cron":"0 2 * * *", "route":"_write"}, {"id":"invalid"}, {}]
""",
    )
    result = ws.terminal("ws-app-cron list")
    assert (
        result.exit_code and "invalid:" in result.stderr and "index 2:" in result.stderr
    )
    # Discovery reports the invalid peers, but a valid ID can still run.
    result = ws.terminal(command)
    assert result.exit_code and "POST _write (test) 409" in result.stderr, result
    assert "job conflict" in result.stderr
    rows = db.query("SELECT * FROM writes")
    assert rows[1] == ("2030-01-02T02:00:00+00:00",)
    assert len(rows[2][0]) == 64

    ws.files.write("app/api/_write.py", 'def post(req): raise ValueError("broken job")')
    result = ws.terminal(command)
    assert result.exit_code and "POST _write (test) 500" in result.stderr
    assert "broken job" in result.stderr


def test_schedule_simulation_taught_only_with_local_commands():
    for local in (False, True):
        files = Registry._starter_files(commands=local, wsgit=False)
        guide = files["building-apps/SKILL.md"]
        assert guide.count(b"description:") == 1
        assert b"description-no-commands:" not in guide
        label = frontmatter(guide)["description"]
        assert ("scheduled routes" in label) is local
        if local:
            assert b"Headless jobs skip page checks" in guide
            assert b"run both checks" in guide
            assert b"ws-app-cron --help" in guide and b"ws-app-cron simulate" in guide
            ref = files["building-apps/host/references/schedules.md"]
            assert b"once per minute" in ref and b"ws-app-cron test ID --next" in ref
            assert b"ws-app-cron status ID" in ref and b"ws-app-cron status ID" in guide
        assert b"chat reminders" in guide
        assert (b"require the local executor" in guide) is not local
        assert (b"There is no `node`" in guide) is local
        for name in (
            "references/schedules.md",
            "host/references/schedules.md",
            "starters/catalog/app/api/_cron.py",
            "starters/counter/app/api/_tick.py",
            "starters/reminders/app/index.html",
        ):
            assert ("building-apps/" + name in files) is local
        for name in ("SKILL.md", "host/references/schedules.md"):
            assert (b"ws-app-cron" in files.get("building-apps/" + name, b"")) is local


def test_busy_live_copy_can_retry_in_the_same_scope(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from nontainer.environments import EnvironmentScope

    from nontainer_studio.environments import _test_db

    path = tmp_path / "calendar.db"
    scope = EnvironmentScope(copy_live=True)
    with closing(sqlite3.connect(path)) as live:
        live.execute("CREATE TABLE bookings(title)")
        live.execute("INSERT INTO bookings VALUES ('Ada')")
        live.commit()
        try:
            # Always release the lock, even if SQLite retries indefinitely.
            with ThreadPoolExecutor(max_workers=1) as pool:
                live.execute("BEGIN EXCLUSIVE")
                try:
                    copy = pool.submit(_test_db, scope, path)
                    with pytest.raises(TimeoutError, match="copying the live database"):
                        copy.result(timeout=5)
                finally:
                    live.rollback()
            assert _test_db(scope, path).query("SELECT * FROM bookings") == [("Ada",)]
        finally:
            scope._close()


def test_simulation_rediscovery_observes_test_writes(author):
    ws = author.ws
    db = ws.runtime.python_config.host_objects["testdb"]
    db.execute("CREATE TABLE audit(due TEXT, fire TEXT UNIQUE)")
    ws.files.write(
        "app/api/_cron.py",
        """from host import db
def get():
    if db.query("SELECT count(*) FROM audit")[0][0] >= 3:
        return []
    return [{"id":"pulse","every":"10s","route":"_pulse"}]
""",
    )
    ws.files.write(
        "app/api/_pulse.py",
        """from host import db
def post(req):
    db.execute("INSERT INTO audit VALUES (?,?)", (req.cron.due, req.cron.fire))
    return {"ok":True}
""",
    )
    head = ws.head
    report = terminal(ws, "ws-app-cron simulate --from 2030-01-02T00:00Z --for 1h")
    assert "test only" in report and "3 succeeded, 0 missed" in report
    assert db.query("SELECT due FROM audit ORDER BY due") == [
        (f"2030-01-02T00:00:{n}+00:00",) for n in (10, 20, 30)
    ]
    assert ws.head == head and json.loads(terminal(ws, "ws-app-cron list")) == []


def test_catalog_simulation_advances_the_nominal_day(author):
    ws = author.ws
    copy_example(ws, "catalog")
    db = ws.runtime.python_config.host_objects["testdb"]
    db.execute("DELETE FROM catalog_daily")
    command = "ws-app-cron simulate catalog --for 2d --from 2030-01-02T00:00:00Z"
    for _ in range(2):
        assert "2 succeeded" in terminal(ws, command)
        assert db.query("SELECT * FROM catalog_daily ORDER BY day") == [
            ("2030-01-01", 2),
            ("2030-01-02", 1),
        ]


@pytest.mark.parametrize(
    ("every", "duration", "last"), [("1m", "3m", "03:00"), ("10s", "35s", "00:30")]
)
def test_counter_writes_before_page_load(author, every, duration, last):
    ws = author.ws
    copy_example(ws, "counter")
    db = ws.runtime.python_config.host_objects["testdb"]
    if every == "10s":
        path = "app/api/_cron.py"
        ws.files.write(path, ws.files.read(path).replace(b'"1m"', b'"10s"'))
    (entry,) = json.loads(terminal(ws, "ws-app-cron list"))
    assert entry["every"] == every
    expected = [(3, f"2030-01-02T00:{last}+00:00")]
    for _ in range(2):
        result = terminal(
            ws, f"ws-app-cron simulate tick --from 2030-01-02T00:00Z --for {duration}"
        )
        assert "3 succeeded" in result
        assert ("test only" in result) == (every == "10s")
        assert db.query("SELECT value, last_due FROM tick_counter") == expected
    pytest.importorskip("playwright")
    check = {
        "assert": "document.querySelector('#count')?.textContent === '3' && !document.querySelector('#refresh').disabled"
    }
    report = author.runtime.test_app(
        [check, {"click": "#refresh"}, check], environment="test"
    )
    if report.load_error and "unavailable" in report.load_error:
        pytest.skip(report.load_error)
    assert report.ok, render_test_app(report)
    assert db.query("SELECT value, last_due FROM tick_counter") == expected
