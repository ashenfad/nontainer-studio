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
    assert Commons.primer not in loops.instructions(home)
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


def test_hidden_memory_watch_delivers_once_per_change_without_waking(registry):
    memory = registry.open(".memory")
    reader = registry.open("reader")

    def write(text):
        memory.ws.files.write("shared/memory/ABOUT.md", "Preferences")
        memory.ws.files.write("shared/memory/MEMORY.md", text)
        memory.ws.commit()

    def ask():
        reader.turn_lock.acquire()
        asyncio.run(turns._run_turn(reader, "!text Ready.", registry))
        return loops.sent(reader)

    write("Use UTC")
    terminal(reader, "ws-watch add /commons/memory/MEMORY.md")
    assert not registry.may_wake(reader)
    reader.turn_lock.acquire()
    asyncio.run(turns._run_turn(reader, None, registry))
    assert not reader.events
    assert ask().count("Use UTC") == 1
    assert "ws-watch" not in ask()
    write("Use local time")
    write("Use Pacific time")
    assert not registry.may_wake(reader)
    prompt = ask()
    assert "-Use UTC" in prompt and "+Use Pacific time" in prompt
    assert "Use local time" not in prompt
    assert "ws-watch" not in ask()


def test_watch_receipt_tracks_the_opening_across_resumes(registry, monkeypatch):
    memory = registry.open(".memory")
    reader = registry.open("reader")
    memory.ws.files.write("shared/memory/ABOUT.md", "Preferences")

    def write(text):
        memory.ws.files.write("shared/memory/MEMORY.md", text)
        memory.ws.commit()

    def ask(message):
        reader.turn_lock.acquire()
        asyncio.run(turns._run_turn(reader, message, registry))
        return loops.sent(reader)

    write("First baseline")
    terminal(reader, "ws-watch add /commons/memory/MEMORY.md")
    resume = reader.driver.resume
    attempts = []

    def changed_during_retry(run_id):
        attempts.append(run_id)
        write("Updated during retry")
        return resume(run_id)

    monkeypatch.setattr(reader.driver, "resume", changed_during_retry)
    prompt = ask("!fail overloaded\n!text Recovered.")
    assert len(attempts) == 1
    assert loops.stored_runs(reader)[-1].status == "completed"
    assert prompt.count("First baseline") == 1
    assert "Updated during retry" not in prompt
    prompt = ask("!text Ready.")
    assert "-First baseline" in prompt and "+Updated during retry" in prompt
    assert "ws-watch" not in ask("!text Ready.")

    # Exhausting the retry budget must leave the previous receipt intact.
    monkeypatch.setattr(reader.driver, "resume", resume)
    write("Failed attempt")
    ask("!fail offline\n" * (len(turns.RESUME_BACKOFFS) + 1) + "!text Unreachable.")
    assert any(e["type"] == "error" for e in reader.events)
    prompt = ask("!text Back.")
    assert "-Updated during retry" in prompt and "+Failed attempt" in prompt
    assert "ws-watch" not in ask("!text Ready.")


def test_installed_library_and_passive_update(registry):
    owner = registry.open("owner")
    reader = registry.open("reader")
    assert loops.instructions(reader).count(Commons.primer) == 1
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


@pytest.fixture(scope="module")
def chromium():
    pytest.importorskip("playwright")
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as driver:
        try:
            driver.chromium.launch().close()
        except Error as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Install Chromium with playwright install chromium")
            raise


def test_component_build_import_and_publication(registry, chromium):
    from nontainer.apps import AppRuntime, request

    owner = registry.open("planner")
    reader = registry.open("reports")
    guide = reader.ws.files.read("skills/building-apps/SKILL.md")
    assert b"ws-lib build" in guide
    assert {
        "react",
        "react/jsx-runtime",
        "react-dom/client",
        "@mui/material",
        "house/theme",
    } <= registry.apps.browser_libraries.imports.keys()
    src = "shared/chart/src/index.tsx"
    output = "shared/chart/dist/index.js"
    owner.ws.files.write("shared/chart/ABOUT.md", "Usage example")
    owner.ws.files.write(
        src, "export function Chart({n}:{n:number}) {return <b>{n} shifts</b>}"
    )
    terminal(owner, "ws-lib build chart")
    first = owner.ws.files.read(output)
    assert b"react/jsx-runtime" in first
    owner.ws.files.write(src, "export const Chart = (")
    assert not owner.ws.terminal("ws-lib build chart")
    assert owner.ws.files.read(output) == first
    owner.ws.files.write(
        src, "export function Chart({n}:{n:number}) {return <b>{n} shifts</b>}"
    )
    owner.ws.commit()
    terminal(reader, "ws-lib install chart")
    reader.ws.files.write(
        "app/index.html",
        """<!doctype html><div id="root"></div>
        <script src="_libs/imports.js"></script>
        <script type="module" src="vendor/jsx-loader.js" data-app="app.jsx"></script>""",
    )
    reader.ws.files.write(
        "app/app.jsx",
        """import {Chart} from 'chart';
        import {createRoot} from 'react-dom/client';
        createRoot(document.querySelector('#root')).render(<Chart n={5}/>);""",
    )
    actions = [{"assert": "document.querySelector('b')?.textContent === '5 shifts'"}]
    assert reader.runtime.test_app(actions)
    published = registry.publish("reports")
    token = published["token"]
    snapshot = registry.resolve(token)
    assert not snapshot.files.exists("vendor/chart/src/index.tsx")
    assert not snapshot.files.exists("vendor/chart/ABOUT.md")
    rt = AppRuntime(snapshot, registry.apps, frozen=True)
    assert rt.test_app(actions)
    assert rt.dispatch(request("GET", "/_libs/chart/index.js")).content == first
    owner.ws.files.write(src, "export function Chart() {return <b>new</b>}")
    terminal(owner, "ws-lib build chart")
    turns._take_reports(reader)
    terminal(reader, "ws-lib update chart")
    path = "/workspace/vendor/chart/dist/index.js"
    assert registry.session_apps(reader)[0]["changed_since"]["paths"] == [path]
    assert registry.app_file_change(reader, token, path)["status"] == "modified"
    with pytest.raises(KeyError):
        registry.app_file_change(reader, token, "/workspace/vendor/chart/src/index.tsx")
    assert rt.test_app(actions)
    owner.ws.files.write(output, "handwritten")
    assert not owner.ws.terminal("ws-lib build chart")
    assert owner.ws.files.read(output) == b"handwritten"


def test_export_selection_follows_entry_point(registry):
    session = registry.open("widgets")
    ws = session.ws
    ws.files.write("shared/panel/dist/extra.js", "export const x = 1")
    ws.files.write("shared/panel/dist/index.js", "export * from './extra.js'")
    with pytest.raises(ValueError, match="app/"):
        registry.publish(session.name)
    ws.files.write("app/index.html", "ok")
    first = registry.publish(session.name)
    ws.terminal("rm shared/panel/dist/index.js")
    changes = registry.session_apps(session)[0]["changed_since"]
    assert [c["status"] for c in changes["files"]] == ["removed", "removed"]
    assert (
        registry.app_file_change(
            session, first["token"], "/workspace/shared/panel/dist/extra.js"
        )["status"]
        == "removed"
    )
    registry.publish(session.name)
    assert not registry.resolve(first["token"]).files.exists(
        "shared/panel/dist/extra.js"
    )
    registry.set_current(first["token"], first["version"])
    assert registry.resolve(first["token"]).files.exists("shared/panel/dist/extra.js")


def test_typed_jsx_entry_in_preview_and_publication(registry, chromium):
    from nontainer.apps import AppRuntime

    session = registry.open("typed")
    session.ws.files.write(
        "app/index.html",
        """<!doctype html><div id="root"></div>
        <script type="module" src="vendor/jsx-loader.js" data-app="app.tsx"></script>""",
    )
    session.ws.files.write(
        "app/app.tsx",
        """import {createRoot} from 'react-dom/client';
        const n: number = 3;
        createRoot(document.querySelector('#root')!).render(<b>{n} shifts</b>);""",
    )
    actions = [{"assert": "document.querySelector('b')?.textContent === '3 shifts'"}]
    assert session.runtime.test_app(actions)
    published = registry.publish(session.name)
    runtime = AppRuntime(
        registry.resolve(published["token"]), registry.apps, frozen=True
    )
    assert runtime.test_app(actions)
