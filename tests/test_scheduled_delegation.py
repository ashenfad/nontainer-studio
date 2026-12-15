"""The real workspace clock, home helper and agent loops with scripted models."""

import json
import time

import loops
import pytest
from nontainer.adapters.tools import Toolset
from nontainer.errors import SessionsError
from starlette.testclient import TestClient

from nontainer_studio.dummy import DummyModel
from nontainer_studio.server import build_app
from nontainer_studio.sessions import Registry

pytestmark = pytest.mark.usefixtures("loop")
URL = "/api/sessions/home/schedules/check"
OPT_IN = "NONTAINER_STUDIO_SCHEDULED_SESSIONS"


@pytest.fixture
def grants():
    return "on", "on"


@pytest.fixture
def studio(tmp_path, monkeypatch, grants):
    mode, limit = grants
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", mode)
    monkeypatch.setenv(OPT_IN, limit)
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "1")
    registry = Registry(
        store=tmp_path, model_factory=lambda *a: DummyModel(), default_model="dummy"
    )
    with TestClient(build_app(registry)) as client:
        yield client, registry


def define(home, command):
    due = int(time.time()) + 120
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(due))
    home.ws.files.write(
        "cron/check.cron",
        f"# home=home since=2020-01-01T00:00:00Z notify=none\n@at {at} {command}\n",
    )
    return due


def until(condition):
    deadline = time.monotonic() + 15
    while not condition():
        if time.monotonic() >= deadline:
            pytest.fail("the scheduled work did not settle")
        time.sleep(0.05)


@pytest.mark.parametrize(
    "grants", [("off", "on"), ("tool", "1"), ("on", ""), ("on", "invalid")]
)
def test_both_grants_required(studio):
    client, registry = studio
    home = registry.open("home")
    assert "--allow-nothing" not in loops.instructions(home)
    define(home, "ws-sessions ask check")
    assert client.post(URL + "/run").json()["state"] == "failed"
    assert not home.delegates.list()
    define(home, "echo ready > status")
    assert client.post(URL + "/run").json()["state"] == "ok"
    assert home.ws.files.read("status") == b"ready\n"


@pytest.mark.parametrize("grants", [("off", ""), ("tool", ""), ("on", ""), ("on", "1")])
def test_scheduled_directory_is_independent_of_paid_delegation(
    studio, grants, monkeypatch
):
    if grants[0] != "on":
        monkeypatch.setenv("NONTAINER_STUDIO_DIRECTORY", "on")
    client, registry = studio
    home = registry.open("home")
    peer = registry.open(".memory")
    peer.ws.files.write("note", "hello")
    peer.ws.commit()
    define(home, "ws-sessions directory --json > peers")
    tools = Toolset(home.ws, session_directory=registry.session_directory)
    assert tools.terminal("ws-cron run check").is_error
    result = client.post(URL + "/run").json()
    assert result["state"] == "ok", result
    row = next(
        row
        for row in json.loads(home.ws.files.read("peers"))
        if row["session"] == ".memory"
    )
    assert row["hidden"] and row["activity"] is None
    assert row["head"] == peer.ws.head
    if not grants[1]:
        for command in ("ws-sessions ask review", "ws-sessions send .memory test"):
            define(home, command)
            assert client.post(URL + "/run").json()["state"] == "failed"
        assert not home.delegates.list()


def test_scheduled_directory_can_be_withheld_even_with_paid_delegation(
    studio, monkeypatch
):
    monkeypatch.setenv("NONTAINER_STUDIO_DIRECTORY", "off")
    client, registry = studio
    home = registry.open("home")
    assert home.delegates.fire_limit == 1
    define(home, "ws-sessions directory")
    assert client.post(URL + "/run").json()["state"] == "failed"


def test_workspace_schedule_gets_fresh_commons_but_publication_does_not(
    studio, monkeypatch
):
    client, registry = studio
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    owner = registry.open("owner")
    home = registry.open("home")
    owner.ws.files.write("shared/slots/ABOUT.md", "old")
    read = "cat /commons/slots/ABOUT.md"
    assert home.ws.terminal(read).stdout == "old"
    owner.ws.files.write("shared/slots/ABOUT.md", "new")
    define(home, f"{read} > seen")
    result = client.post(URL + "/run").json()
    assert result["state"] == "ok", result
    assert home.ws.files.read("seen") == b"new"
    assert home.ws.terminal(read).stdout == "old"

    home.ws.files.write("app/index.html", "hello")
    published = registry.resolve(registry.publish("home")["token"])
    assert "ws-commons" not in published.runtime.commands
    assert "ws-lib" not in published.runtime.commands
    assert not published.files.fs.exists("/commons/slots/ABOUT.md")


def test_only_real_workspace_runs_get_the_grant(studio):
    client, registry = studio
    home = registry.open("home")
    assert "--allow-nothing" in loops.instructions(home)
    define(home, """ws-sessions ask --wait --name scout '!text Ready.' > answer""")
    tools = Toolset(home.ws, sessions=home.delegates, sessions_interface="terminal")
    assert tools.terminal("ws-cron run check").is_error
    assert not home.delegates.list()
    home.ws.files.write("app/index.html", "hello")
    published = registry.resolve(registry.publish("home")["token"])
    assert "ws-sessions" not in published.runtime.commands
    assert "ws-studio" not in published.runtime.commands

    result = client.post(URL + "/run").json()
    assert result["state"] == "ok", result
    manifest = registry._manifest()
    assert registry._db_of("home.scout", manifest) == registry._db_of("home", manifest)
    assert b"Ready." in home.ws.files.read("answer")
    assert home.delegates.result("scout").text == "Ready."
    assert not home.returned_answers and not home.reports()
    assert "ws-sessions" not in home.ws.runtime.commands
    assert registry.get("home.scout") is None
    define(home, "ws-studio others")
    assert client.post(URL + "/run").json()["state"] == "failed"


def test_budget_counts_resumes_and_resets_each_run(studio):
    client, registry = studio
    home = registry.open("home")
    define(
        home,
        "ws-sessions ask --name first --wait review && ws-sessions ask --resume first more",
    )
    assert client.post(URL + "/run").json()["state"] == "failed"
    (row,) = registry.schedule_registry.fires("home", "check")
    assert "scheduled delegation budget exhausted" in row.output_tail
    assert len([c for c in home.call_table.calls() if c.child]) == 1
    define(home, "ws-sessions ask --allow-nothing --name quiet '!text NOTHING'")
    assert client.post(URL + "/run").json()["state"] == "ok"
    assert home.delegates.result("quiet").status == "nothing"
    assert not home.reports()


@pytest.mark.parametrize("grants", [("on", "2")])
def test_closed_home_gets_one_wake_then_releases(studio, monkeypatch):
    client, registry = studio
    home = registry.open("home")
    due = define(
        home,
        """echo new > source && ws-sessions ask --name scout '!text Found anomaly.' && ws-sessions ask --name analyst '!text Found cause.'""",
    )
    registry.release("home")
    (work,) = client.app.state.schedules.clock.tick(now=due)
    result = work.result(timeout=20)
    assert result.state == "ok" and result.wake, result
    until(lambda: registry.get("home") is None and not registry._dbs)
    assert registry.get("home.scout") is registry.get("home.analyst") is None
    assert registry.schedule_sessions() == ("home",)
    home = registry.open("home")
    assert home.wakes_left == 0
    assert not home.inbox.pending()
    assert len([e for e in home.events if e["type"] == "wake"]) == 1
    (report,) = [e["text"] for e in home.events if e["type"] == "report"]
    assert "Found anomaly." in report and "Found cause." in report
    assert not any(e["type"] == "delegate" for e in home.events)
    assert home.call_table.children()["home.scout"].fire
    # Reopening under the other interface must not give a scheduled
    # branch a back door to nested delegation.
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", "tool")
    registry.delegate_tool_calls = 0
    child = registry.open("home.scout")
    assert "Workspace schedule `check`" in loops.sent(child)
    assert child.ws.files.read("source") == b"new\n"
    assert "ws-sessions" not in loops.instructions(child)
    assert "sessions" not in loops.tool_names(child)
    assert "agex" not in child.ws.runtime.python_config.host_objects
    assert not child.ws.files.exists("skills/agent-tasks/SKILL.md")
    assert not child.ws.files.exists("skills/starting-from-published/SKILL.md")
    assert loops.tool_call_cap(child) == 60
    with pytest.raises(SessionsError, match="cannot delegate further"):
        child.delegates.ask("more")


def test_quiet_delegate_cannot_nest_and_closed_home_releases(studio):
    client, registry = studio
    home = registry.open("home")
    home.ws.files.write(
        "task",
        '!tool terminal {"command":"ws-sessions ask --name nested more"}\n'
        "!text NOTHING\n!text No changes.",
    )
    due = define(home, "cat task | ws-sessions ask --allow-nothing --name scout -")
    registry.release("home")
    (work,) = client.app.state.schedules.clock.tick(now=due)
    result = work.result(timeout=20)
    assert result.state == "ok" and not result.wake, result
    until(lambda: registry.get("home") is None and not registry._dbs)
    assert registry.get("home.scout") is None
    assert registry.delegates_of("home") == ["home.scout"]
    child = registry.open("home.scout")
    assert "ws-sessions" not in loops.instructions(child)
    assert "agex" not in child.ws.runtime.python_config.host_objects
    assert "not found" in loops.tool_results(child)[0]
    home = registry.open("home")
    assert not home.reports() and home.wakes_left == 1
    assert home.delegates.result("scout").status == "nothing"


def test_hold_cancels_the_scheduled_delegate_and_drops_scratch(studio):
    client, registry = studio
    home = registry.open("home")
    code = "import time\nfor i in range(6000):\n    time.sleep(0.01)"
    task = "!tool run_python " + json.dumps({"code": code})
    home.ws.files.write("task", task)
    due = define(
        home, "echo pending > data && cat task | ws-sessions ask --wait --name scout -"
    )
    (work,) = client.app.state.schedules.clock.tick(now=due)

    def running():
        child = registry.get("home.scout")
        return child is not None and child.running_call is not None

    try:
        until(running)
    finally:
        assert client.post(URL + "/pause").status_code == 200
    assert work.result(timeout=10).state == "killed"
    until(lambda: registry.get("home.scout") is None)
    assert home.delegates.list()[0].status == "killed"
    assert not home.ws.files.exists("data")
    assert not home.reports() and not home.returned_answers
