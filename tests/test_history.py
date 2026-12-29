"""Old history goes, and what the studio still points at doesn't."""

import asyncio
import time
from contextlib import closing

import pytest
from nontainer import Ref
from nontainer.errors import CommitExpiredError
from starlette.testclient import TestClient

from nontainer_studio import config, curator, dummy, history, server, turns
from nontainer_studio.sessions import Registry

pytestmark = pytest.mark.usefixtures("loop")

CRON = "def cron(req):\n    return []\n"


def studio(path, **options):
    registry = Registry(
        store=path,
        model_factory=lambda *a: dummy.DummyModel(),
        default_model="dummy",
        **options,
    )
    registry.retitle = lambda *a: None
    return closing(registry)


def expire(registry):
    """Everything old enough to go, at once."""
    return registry._store.expire(
        older_than=0, min_age=0, keep=sorted(history.pointed_at(registry))
    )


def move_on(ws, times=4):
    """Commits enough that the states before them are nobody's last."""
    for i in range(times):
        ws.files.write("notes.txt", f"{i}")
        ws.commit()


def expired(registry, commit):
    return registry._store.repo.get_commit(commit).expired


def seed_app(session, body="one"):
    session.ws.files.write("app/index.html", body)
    session.ws.files.write("app/api/_cron.py", CRON)
    session.ws.commit()


async def ask(registry, session, message):
    assert session.turn_lock.acquire(False)
    await turns._run_turn(session, message, registry)


def test_the_setting_is_days_and_a_bad_one_stops_the_studio(monkeypatch):
    for raw, days in ((None, 7), ("", 7), ("30", 30), ("0", 0), ("0.5", 0.5)):
        if raw is None:
            monkeypatch.delenv("NONTAINER_STUDIO_HISTORY_DAYS", raising=False)
        else:
            monkeypatch.setenv("NONTAINER_STUDIO_HISTORY_DAYS", raw)
        assert config._history_days() == days
    for bad in ("30d", "-1", "inf", "nan"):
        monkeypatch.setenv("NONTAINER_STUDIO_HISTORY_DAYS", bad)
        with pytest.raises(ValueError, match="HISTORY_DAYS"):
            config._history_days()


def test_a_message_too_old_to_edit_says_so_and_changes_nothing(tmp_path):
    async def run():
        with studio(tmp_path) as registry:
            session = registry.open("s1")
            await ask(registry, session, "!text one")
            await ask(registry, session, "!text two")
            move_on(session.ws)
            first = next(e for e in session.events if e["type"] == "user")
            head = session.ws.head
            assert expire(registry) > 0
            unsaid = []
            registry.unsay_runs = lambda *a: unsaid.append(a)
            with pytest.raises(ValueError, match="too old"):
                registry.rewind_to_event(session, first["seq"])
            assert session.ws.head == head and not unsaid

    asyncio.run(run())


def test_a_published_version_can_still_be_gone_back_to(tmp_path):
    with studio(tmp_path) as registry:
        session = registry.open("s1")
        seed_app(session)
        token = registry.publish("s1")["token"]
        published = session.ws.head
        # The tag a version leaves on its session's commit keeps it too,
        # and a store may have refused one.
        row = registry._manifest()["apps"][token]["versions"]["v1"]
        registry._delete_tags([row["origin"]])
        session.ws.files.write("app/index.html", "two")
        between = session.ws.commit()
        move_on(session.ws)
        assert expire(registry) > 0
        assert expired(registry, between) and not expired(registry, published)
        child = registry.branch_from_version(token, "v1")
        assert child.ws.files.read("app/index.html") == b"one"


def test_what_a_schedule_runs_and_a_session_has_mounted_stay(tmp_path):
    with studio(tmp_path) as registry:
        session = registry.open("s1")
        seed_app(session)
        registry.app_schedules._find_new_apps()
        running = session.ws.head
        assert registry.app_schedules.working["s1"]["head"] == running
        other = registry.open("s2")
        other.ws.files.write("a.txt", "old")
        mounted = other.ws.commit()
        session.ws.files.attach(str(Ref("s2", mounted)), "peer")
        for ws in (session.ws, other.ws):
            move_on(ws)
        assert expire(registry) > 0
        registry.app_schedules._refresh_working()
        # Notes aren't the app, so it still runs from where it did.
        assert registry.app_schedules.working["s1"]["head"] == running
        assert not expired(registry, running)
        assert session.ws.files.read("peer/a.txt") == b"old"


def test_where_the_curator_read_to_stays(tmp_path, monkeypatch):
    for flag in ("COMMONS", "DIRECTORY", "WSGIT", "CURATOR"):
        monkeypatch.setenv("NONTAINER_STUDIO_" + flag, "on")
    with studio(tmp_path) as registry:
        session = registry.open("s1")
        session.ws.files.write("a.txt", "reviewed")
        reviewed = session.ws.commit()
        home = registry.open(curator.HOME).ws
        state = {**home.provider.kv[curator._STATE]}
        state["cursors"] = {"s1": {"head": reviewed, "activity": "x"}}
        curator._save(home, state)
        move_on(session.ws)
        assert expire(registry) > 0
        with registry._store.resolve(Ref("s1", reviewed)) as snapshot:
            assert snapshot.files.read("a.txt") == b"reviewed"


def test_the_server_expires_on_a_timer(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "FIRST", 0.05)
    monkeypatch.setattr(history, "RETRY", 0.05)
    with studio(tmp_path, history_days=1e-9) as registry:
        ran = []
        monkeypatch.setattr(history, "expire", lambda r: ran.append(r) or 0)
        session = registry.open("s1")
        assert session.turn_lock.acquire(False)
        with TestClient(server.build_app(registry)):
            time.sleep(0.3)
            assert not ran  # a turn is running
            session.turn_lock.release()
            deadline = time.monotonic() + 10
            while not ran and time.monotonic() < deadline:
                time.sleep(0.02)
        assert ran == [registry]


def test_no_days_no_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "FIRST", 0)
    with studio(tmp_path, history_days=0) as registry:
        ws = registry.open("s1").ws
        old = ws.head
        move_on(ws)
        with TestClient(server.build_app(registry)):
            time.sleep(0.2)
        assert history.expire(registry) == 0
        registry._store.resolve(Ref("s1", old)).close()


def test_a_pass_takes_what_is_older_than_the_setting(tmp_path):
    with studio(tmp_path, history_days=1e-9) as registry:
        ws = registry.open("s1").ws
        old = ws.head
        move_on(ws)
        time.sleep(0.01)
        assert history.expire(registry) > 0
        with pytest.raises(CommitExpiredError):
            registry._store.resolve(Ref("s1", old))
        assert ws.files.read("notes.txt") == b"3"
