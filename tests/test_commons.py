"""Commons through Studio's real workspaces and both scripted agent loops."""

import asyncio

import loops
import pytest
from nontainer.commons import Commons

from nontainer_studio import config, turns
from nontainer_studio.dummy import DummyModel
from nontainer_studio.sessions import Registry

pytestmark = pytest.mark.usefixtures("loop")


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    monkeypatch.delenv("NONTAINER_STUDIO_EXECUTOR", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_SESSIONS", raising=False)
    reg = Registry(
        store=tmp_path, model_factory=lambda *a: DummyModel(), default_model="dummy"
    )
    reg.retitle = lambda session: None
    yield reg
    reg.close()


def terminal(session, cmd):
    result = session.ws.terminal(cmd)
    assert result.exit_code == 0, result.stderr
    return result.stdout


def offer(session, description="Initial availability"):
    session.ws.files.write("shared/slots/ABOUT.md", description)
    session.ws.files.write("shared/slots/__init__.py", f"summary = {description!r}")
    session.ws.commit()


def test_requires_opt_in_and_local_executor(registry, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_COMMONS")
    home = registry.open("home")
    assert "ws-commons" not in loops.instructions(home)
    assert "Before saying you lack access" not in loops.instructions(home)
    assert "ws-lib" not in home.ws.runtime.commands
    home.ws.files.write("vendor/notes", "ordinary file")
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "1")
    monkeypatch.setenv("NONTAINER_STUDIO_EXECUTOR", "dud")
    assert not config.commons_enabled()


def test_top_level_peers_include_user_forks_and_cold_sessions(registry):
    reader = registry.open("reader")
    owner = registry.open("owner")
    offer(owner)
    fork = registry.fork(owner, conversation="fresh")
    offer(registry.open_delegate("owner", "owner.child"), "private draft")
    registry.release("owner")
    rows = terminal(reader, "ws-commons ls")
    assert "owner" in rows and fork.name in rows
    assert "owner.child" not in rows and "private draft" not in rows
    assert registry.get("owner") is None
    assert "owner" in terminal(fork, "ws-commons ls")
    assert not reader.ws.terminal("echo overwrite > /commons/slots/ABOUT.md")
    registry.delete(fork)
    # Captured files persist until the next opening, even across deletion.
    assert terminal(reader, "ws-commons ls") == rows
    turns._take_reports(reader)
    assert fork.name not in terminal(reader, "ws-commons ls")
    assert any("@store/commons/" in ref for ref in registry._store._branches())
    registry.release("reader")
    assert not any("@store/commons/" in ref for ref in registry._store._branches())


def test_failed_open_releases_captured_providers(registry, monkeypatch):
    offer(registry.open("owner"))
    register = Commons.register

    def fail(view, ws):
        register(view, ws)
        assert "slots" in ws.terminal("ws-commons ls").stdout
        raise RuntimeError("registration failed")

    monkeypatch.setattr(Commons, "register", fail)
    with pytest.raises(RuntimeError, match="registration failed"):
        registry.open("reader")
    assert not any("@store/commons/" in ref for ref in registry._store._branches())


def test_installed_library_and_passive_update(registry):
    owner = registry.open("owner")
    reader = registry.open("reader")
    primer = loops.instructions(reader)
    assert Commons.primer in primer
    assert "Before saying you lack access" in primer
    assert "Installing it grants no access" in primer
    assert "consider sharing independently useful work" in primer
    assert "ws-sessions" not in reader.ws.runtime.commands
    assert "sessions" not in loops.tool_names(reader)
    offer(owner)
    command = "python -c 'from slots import summary; print(summary)'"
    assert "Initial availability" in terminal(owner, command)
    terminal(reader, "ws-lib install slots")
    assert "Initial availability" in terminal(reader, command)
    assert "reader slots" in terminal(owner, "ws-lib consumers slots")
    assert not reader.ws.terminal("echo edit > vendor/slots/__init__.py")
    offer(owner, "Fixed timezone conversion")
    assert not registry.may_wake(reader)
    # A lost wake race must leave even a newly computed notice available.
    before = reader.wakes_left
    reader.turn_lock.acquire()
    asyncio.run(turns._run_turn(reader, None, registry))
    assert reader.wakes_left == before and not reader.events
    reader.turn_lock.acquire()
    asyncio.run(turns._run_turn(reader, "!text Check slots", registry))
    sent = loops.sent(reader)
    assert "event from ws-lib owner:shared/slots" in sent
    assert sent.index("Fixed timezone conversion") < sent.index("Check slots")
    assert not turns._take_reports(reader)
    assert "Initial availability" in terminal(reader, command)
    terminal(reader, "ws-lib update slots")
    assert "Fixed timezone conversion" in terminal(reader, command)
