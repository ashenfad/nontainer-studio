"""What a session uses from others and what uses it, as the shell asks."""

import pytest
from starlette.testclient import TestClient

from nontainer_studio import server
from nontainer_studio.dummy import DummyModel
from nontainer_studio.sessions import Registry


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_COMMONS", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_EXECUTOR", raising=False)
    registry = Registry(
        store=tmp_path, model_factory=lambda *a: DummyModel(), default_model="dummy"
    )
    registry.retitle = lambda session: None
    with TestClient(server.build_app(registry)) as client:
        yield client, registry
    registry.close()


def terminal(session, command):
    result = session.ws.terminal(command)
    assert result.exit_code == 0, result.stderr


def commit(session, path, text):
    session.ws.files.write(path, text)
    session.ws.commit()


def connect(session, provider="stock", routes='"GET /api/stock"'):
    commit(
        session,
        "ws-services.toml",
        f"format = 1\n[services.stock]\n"
        f'source = "{provider}:shared/stock"\nroutes = [{routes}]\n',
    )


def ask(client, name):
    response = client.get(f"/api/sessions/{name}/dependencies")
    assert response.status_code == 200, response.text
    return response.json()


NOTHING = {"items": [], "complete": True}


def test_real_connections_show_from_both_ends_with_commons_off(studio, monkeypatch):
    client, registry = studio
    monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    stock = registry.open("stock")
    stock.ws.files.write("shared/stock/ABOUT.md", "Stock levels")
    stock.ws.files.write(
        "shared/stock/service.toml",
        '[service]\nroutes = ["GET /api/stock", "POST /api/stock"]',
    )
    stock.ws.files.write(
        "app/api/stock.py", "def get(req): return 1\ndef post(req): return 2\n"
    )
    stock.ws.files.write("shared/labels/ABOUT.md", "Shelf labels")
    stock.ws.files.write("shared/labels/__init__.py", "SIZE = 3")
    stock.ws.files.write(
        "shared/labels/pyproject.toml",
        '[project]\nname = "labels"\nversion = "1.2.0"\n',
    )
    stock.ws.commit()
    dashboard = registry.open("dashboard")
    terminal(dashboard, "ws-service use stock")
    terminal(dashboard, "ws-lib install labels")
    dashboard.ws.commit()
    registry.set_user_title("dashboard", "Dashboard")
    for name in ("stock", "dashboard"):
        registry.release(name)
    monkeypatch.delenv("NONTAINER_STUDIO_COMMONS")

    def rows(session, title):
        return [
            {
                "session": session,
                "title": title,
                "kind": "library",
                "name": "labels",
                "deleted": False,
                "version": "1.2.0",
                "routes": [],
            },
            {
                "session": session,
                "title": title,
                "kind": "service",
                "name": "stock",
                "deleted": False,
                "version": None,
                "routes": ["GET /api/stock", "POST /api/stock"],
            },
        ]

    found = ask(client, "stock")
    assert found["uses"] == NOTHING
    assert found["used_by"] == {
        "items": rows("dashboard", "Dashboard"),
        "complete": True,
    }
    found = ask(client, "dashboard")
    assert found["uses"] == {"items": rows("stock", "New session"), "complete": True}
    assert found["used_by"] == NOTHING
    # Asking what would break must not open the sessions it asks about.
    assert registry.get("stock") is None and registry.get("dashboard") is None


def test_only_top_level_consumers_count(studio):
    client, registry = studio
    registry.open("stock")
    dashboard = registry.open("dashboard")
    connect(dashboard)
    connect(registry.open_delegate("dashboard", "dashboard.helper"))
    found = ask(client, "stock")["used_by"]
    assert [row["session"] for row in found["items"]] == ["dashboard"]
    assert found["complete"]
    # A delegate carries its parent's connections, so it can show its own.
    assert len(ask(client, "dashboard.helper")["uses"]["items"]) == 1
    registry.delete(dashboard)
    assert ask(client, "stock")["used_by"] == NOTHING


def test_a_deleted_provider_is_named_until_nothing_uses_it(studio):
    client, registry = studio
    stock, board = registry.open("stock"), registry.open("board")
    registry.set_user_title("stock", "Stock room")
    connect(board)

    def uses(name):
        return [
            (row["session"], row["title"], row["deleted"])
            for row in ask(client, name)["uses"]["items"]
        ]

    assert uses("board") == [("stock", "Stock room", False)]
    registry.delete(stock)
    assert uses("board") == [("stock", "Stock room", True)]
    # A fork carries the broken connection, and either one keeps the name.
    fork = registry.fork(board, conversation="fresh")
    registry.delete(board)
    assert uses(fork.name) == [("stock", "Stock room", True)]
    assert client.get("/api/sessions/stock/dependencies").status_code == 404
    registry.delete(fork)
    assert registry._manifest()["deleted"] == {}


def test_a_new_session_on_the_name_is_not_called_deleted(studio):
    client, registry = studio
    connect(registry.open("board"))
    registry.delete(registry.open("stock"))
    assert ask(client, "board")["uses"]["items"][0]["deleted"]
    registry.open("stock")
    assert not ask(client, "board")["uses"]["items"][0]["deleted"]
    assert registry._manifest()["deleted"] == {}


def test_only_providers_in_use_are_remembered(studio):
    client, registry = studio
    registry.delete(registry.open("nobody"))
    registry.open("parent")
    registry.delete(registry.open_delegate("parent", "parent.helper"))
    assert registry._manifest()["deleted"] == {}
    # With a declaration nobody can read, it cannot tell, so it keeps it.
    broken = registry.open("broken")
    commit(broken, "ws-services.toml", "format = 1\n[services")
    registry.delete(registry.open("maybe"))
    assert list(registry._manifest()["deleted"]) == ["maybe"]
    registry.delete(broken)
    registry.delete(registry.open("another"))
    assert registry._manifest()["deleted"] == {}


def test_an_unreadable_declaration_is_not_reported_as_no_connections(studio):
    client, registry = studio
    registry.open("stock")
    commit(registry.open("broken"), "ws-services.toml", "format = 1\n[services")
    unknown = {"items": [], "complete": False}
    assert ask(client, "stock") == {"uses": NOTHING, "used_by": unknown}
    assert ask(client, "broken") == {"uses": unknown, "used_by": NOTHING}


def test_an_unknown_session_is_not_created_by_asking(studio):
    client, registry = studio
    assert client.get("/api/sessions/nobody/dependencies").status_code == 404
    assert "nobody" not in registry.known()
