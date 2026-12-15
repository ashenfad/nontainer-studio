"""Host accounting on ordinary sessions, independently of the curator."""

import asyncio

import pytest
from starlette.testclient import TestClient

from nontainer_studio import dummy, turns, wake_budget
from nontainer_studio.config import _delegate_wakes
from nontainer_studio.server import build_app
from nontainer_studio.sessions import Registry
from nontainer_studio.wake_budget import DAY, ScheduledWakeBudget


def test_defaults_and_explicit_override(monkeypatch):
    key = "NONTAINER_STUDIO_DELEGATE_WAKES"
    monkeypatch.delenv(key, raising=False)
    assert _delegate_wakes() == 32
    monkeypatch.setenv(key, "invalid")
    assert _delegate_wakes() == 32
    monkeypatch.setenv(key, "0")
    assert _delegate_wakes() == 0


def test_exact_rolling_window_and_lowered_limit(monkeypatch):
    at = DAY + 9.99
    monkeypatch.setattr(wake_budget, "now", lambda: at)
    budget = ScheduledWakeBudget(2, (1, 10, 20))
    assert budget.retry_at() == DAY + 10
    with pytest.raises(RuntimeError, match="exhausted"):
        budget.reserve()
    at = DAY + 10
    assert budget.retry_at() is None
    assert budget.status()["remaining"] == 1
    budget.starts = budget.reserve()
    assert budget.starts == (20, at)
    assert budget.retry_at() == DAY + 20
    at += DAY
    assert budget.status()["remaining"] == 2


def registry(path):
    return Registry(
        store=path,
        model_factory=lambda *a: dummy.DummyModel(),
        default_model="dummy",
        scheduled_wake_limits={"briefing": 1},
    )


def notify(session, fire):
    session.inbox.put_schedule("Briefing", origin="daily", fire=fire, final=True)


@pytest.mark.usefixtures("loop")
def test_rolling_limit_survives_human_message_rewind_and_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR", raising=False)
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "1")
    now = 100.0
    monkeypatch.setattr(wake_budget, "now", lambda: now)
    reg = registry(tmp_path)
    reg.retitle = lambda *a: None
    home = reg.open("briefing")
    assert reg.open("ordinary").scheduled_budget.shared
    original = home.ws.head

    async def run():
        home.wakes_left = 0
        notify(home, "first")
        assert await turns._maybe_wake(home, reg)
        await home.turn_task
        assert home.wakes_left == 0
        assert home.scheduled_budget.retry_at() == now + DAY
        home.human_spoke()
        notify(home, "second")
        assert not reg.may_wake(home)
        # Ordinary reports still have an independent allowance.
        home.inbox.put("Call completed", kind="mechanism")
        assert await turns._maybe_wake(home, reg)
        await home.turn_task
        assert home.wakes_left == 0
        assert [n.origin for n in home.reports()] == ["daily"]

    try:
        asyncio.run(run())
        home.ws.checkout(original)
    finally:
        reg.close()

    reg = registry(tmp_path)
    try:
        with reg.schedule_session("briefing") as home:
            assert home.scheduled_budget.status() == {
                "limit": 1,
                "remaining": 0,
                "next_eligible_at": now + DAY,
            }
            assert not reg.may_wake(home)
        assert reg.release_schedule(home)
        home = reg.open("briefing")
        notify(home, "third")
        assert not reg.may_wake(home)
        now += DAY
        home.wake_ok = False
        assert not reg.may_wake(home)
        home.human_spoke()
        assert reg.may_wake(home)
    finally:
        reg.close()


def test_status_for_separate_and_shared_limits(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    monkeypatch.setattr(wake_budget, "now", lambda: 101)
    with TestClient(build_app(reg)) as client:
        home = reg.open("briefing")
        reg.open("ordinary")
        reg.charge_scheduled_wake(home)
        response = client.get("/api/sessions/briefing/schedules")
        assert response.json()["scheduled_wake_budget"] == {
            "limit": 1,
            "remaining": 0,
            "next_eligible_at": 101 + DAY,
        }
        ordinary = client.get("/api/sessions/ordinary/schedules").json()
        assert ordinary["scheduled_wake_budget"] == {
            "limit": _delegate_wakes(),
            "remaining": _delegate_wakes(),
            "next_eligible_at": None,
            "shared_remaining": _delegate_wakes(),
        }


def test_reservation_failure_does_not_grant_or_debit(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    try:
        home = reg.open("briefing")

        def fail(manifest):
            raise OSError("disk full")

        monkeypatch.setattr(reg, "_save_manifest", fail)
        with pytest.raises(OSError, match="disk full"):
            reg.charge_scheduled_wake(home)
        assert not home.scheduled_budget.starts
    finally:
        reg.close()


@pytest.mark.usefixtures("loop")
def test_default_wake_requires_both_allowances_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "1")
    at = 100.0
    monkeypatch.setattr(wake_budget, "now", lambda: at)
    reg = registry(tmp_path)
    reg.retitle = lambda *a: None
    home = reg.open("ordinary")
    try:

        async def run():
            notify(home, "first")
            assert await turns._maybe_wake(home, reg)
            await home.turn_task
            assert home.wakes_left == 0 and home.scheduled_budget.starts == (at,)
            home.human_spoke()
            notify(home, "second")
            assert home.wakes_left == 1 and not reg.may_wake(home)
            # A detached call can still use the shared credit. The scheduled
            # report must wait for the rolling ceiling to clear.
            home.inbox.put("Call completed", kind="mechanism")
            assert await turns._maybe_wake(home, reg)
            await home.turn_task
            assert home.wakes_left == 0 and home.scheduled_budget.starts == (at,)
            assert [note.origin for note in home.reports()] == ["daily"]

        asyncio.run(run())
        child = reg.fork(home)
        assert child.scheduled_budget.shared and not child.scheduled_budget.starts
    finally:
        reg.close()
    reg = registry(tmp_path)
    try:
        home = reg.open("ordinary")
        assert not reg.may_wake(home)
        assert home.scheduled_budget.retry_at() == at + DAY
        at += DAY
        assert reg.may_wake(home)
        home.wakes_left = 0
        assert not reg.may_wake(home)
        home.human_spoke()
        assert reg.may_wake(home)
    finally:
        reg.close()


def test_zero_wakes_remains_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "0")
    monkeypatch.delenv("NONTAINER_STUDIO_CURATOR", raising=False)
    reg = Registry(store=tmp_path, model_factory=lambda *a: None)
    try:
        reg._build_agent = lambda *a, **kw: None
        home = reg.open("quiet")
        notify(home, "first")
        assert home.scheduled_budget is None and not reg.may_wake(home)
    finally:
        reg.close()
