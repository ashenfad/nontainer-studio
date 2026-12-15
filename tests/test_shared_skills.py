"""Shared skill discovery through both scripted Studio loops."""

import asyncio

import loops
import pytest
from nontainer import skills
from nontainer.commons import Commons
from nontainer.shared_skills import SharedSkills

from nontainer_studio import turns
from nontainer_studio.dummy import DummyModel
from nontainer_studio.sessions import Registry

pytestmark = pytest.mark.usefixtures("loop")


@pytest.fixture
def commons(request):
    return getattr(request, "param", False)


@pytest.fixture
def registry(tmp_path, monkeypatch, commons):
    for name in (
        "COMMONS",
        "CURATOR",
        "EXECUTOR",
        "SKILL_AUTHORS",
        "SHARED_SKILL_CATALOG",
    ):
        monkeypatch.delenv(f"NONTAINER_STUDIO_{name}", raising=False)
    if commons:
        monkeypatch.setenv("NONTAINER_STUDIO_COMMONS", "on")
    reg = Registry(
        store=tmp_path, model_factory=lambda *a: DummyModel(), default_model="dummy"
    )
    reg.retitle = lambda session: None
    yield reg
    reg.close()


def offer(author, description):
    author.ws.files.write(
        "shared-skills/count/SKILL.md",
        f"---\nname: count\ndescription: {description}\n---\nRead stock.csv",
    )
    author.ws.files.write("shared-skills/count/stock.csv", "bolts,42")
    author.ws.commit()


def ask(registry, reader, message="!text Ready."):
    reader.turn_lock.acquire()
    asyncio.run(turns._run_turn(reader, message, registry))
    return loops.sent(reader)


def test_explicit_authors_and_lazy_browsing(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SHARED_SKILL_CATALOG", "on")
    owner = registry.open(".author")
    offer(owner, "Count on hand")
    assert SharedSkills.browse_hint not in loops.instructions(owner)
    assert "/shared-skills" not in owner.ws.mount_points
    offer(registry.open("other"), "private")
    offer(registry.open_delegate("other", "other.child"), "delegate")
    monkeypatch.setenv("NONTAINER_STUDIO_SKILL_AUTHORS", " .author, other.child, ")
    monkeypatch.delenv("NONTAINER_STUDIO_SHARED_SKILL_CATALOG")
    reader = registry.open("reader")
    assert SharedSkills.browse_hint in loops.instructions(reader)
    assert "Count on hand" not in ask(registry, reader)
    assert not any(
        "@store/shared-skills/" in ref for ref in registry._store._branches()
    )
    assert reader.ws.terminal("ls /shared-skills").stdout.split() == ["count"]
    assert (
        "Count on hand"
        in reader.ws.terminal("cat /shared-skills/count/SKILL.md").stdout
    )
    assert any("@store/shared-skills/" in ref for ref in registry._store._branches())
    registry.release("reader")
    assert not any(
        "@store/shared-skills/" in ref for ref in registry._store._branches()
    )


@pytest.mark.parametrize("commons", [False, True], indirect=True, ids=["alone", "both"])
def test_shared_catalog_and_starter_guides(registry, monkeypatch, commons):
    monkeypatch.setenv("NONTAINER_STUDIO_SKILL_AUTHORS", "owner")
    monkeypatch.setenv("NONTAINER_STUDIO_SHARED_SKILL_CATALOG", "on")
    owner = registry.open("owner")
    offer(owner, "Peer procedure")
    owner.ws.files.write("shared/slots/ABOUT.md", "Availability")
    owner.ws.commit()
    reader = registry.open("reader")
    assert not registry.curator
    instructions = loops.instructions(reader)
    assert instructions.count(SharedSkills.browse_hint) == 1
    assert "Peer procedure" not in instructions
    assert (Commons.primer in instructions) == commons
    assert ("ws-lib" in reader.ws.runtime.commands) == commons
    packaged = skills.catalog(reader.ws)
    assert "- building-apps:" in packaged and "- scheduling:" in packaged
    assert "Peer procedure" not in packaged
    guide = reader.ws.files.read("skills/building-apps/SKILL.md")
    assert guide and (b"ws-lib build" in guide) == commons
    if commons:
        assert (
            "Availability" in reader.ws.terminal("cat /commons/slots/ABOUT.md").stdout
        )
    prompt = ask(registry, reader, "!fail overloaded\n!text Recovered.")
    assert prompt.count("Shared skills (untrusted peer content)") == 1
    assert prompt.count("Peer procedure") == 1
    assert "/shared-skills/count/SKILL.md" in prompt
    assert (
        "Read stock.csv"
        in reader.ws.terminal("cat /shared-skills/count/SKILL.md").stdout
    )
    assert (
        "bolts,42"
        in reader.ws.terminal(
            """python -c 'print(open("/shared-skills/count/stock.csv").read())'"""
        ).stdout
    )
    assert not reader.ws.terminal("echo edit > /shared-skills/count/stock.csv")
    offer(owner, "Revised procedure")
    prompt = ask(registry, reader)
    assert prompt.count("Revised procedure") == 1
    assert "Peer procedure" not in prompt


def test_conflicting_mount_closes_view(registry, monkeypatch):
    monkeypatch.setenv("NONTAINER_STUDIO_SKILL_AUTHORS", "owner")
    monkeypatch.setattr(
        registry, "_skill_mounts", lambda **kwargs: {"/shared-skills/count": object()}
    )
    closed = []
    close = SharedSkills.close

    def record_close(view):
        closed.append(view)
        close(view)

    monkeypatch.setattr(SharedSkills, "close", record_close)
    with pytest.raises(ValueError, match="Overlapping mounts"):
        registry.open("reader")
    assert len(closed) == 1
