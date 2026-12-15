"""Offline review boundary tests with real history and mounted traces."""

import json

import pytest
from nontainer import Store, conversation
from nontainer.adapters.tools import Toolset
from nontainer.adapters.wssessions import SessionPeer
from nontainer.traces import NeutralTraces, TraceRun
from nontainer.wsgit import register_wsgit

from nontainer_studio.curator import HOME, MEMORY, prepare, recover, seed


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("NONTAINER_KV", raising=False)
    with Store(tmp_path, traces={"neutral": NeutralTraces()}) as store:
        with store.open(HOME, autocommit=False) as ws:
            seed(ws, "*/5 * * * *", "2026-01-01T00:00:00Z")
            ws.commit()
            ws.autocommit = True
            register_wsgit(ws)
            yield ws


def directory():
    return [SessionPeer(name) for name in [HOME, "one", "two", "missing"]]


def work(home, name="one", runs=("first",), status="completed"):
    with home.store.open(name) as ws:
        conversation.write(
            ws.provider.kv,
            conversation.Index("neutral", name, runs),
            runs={rid: TraceRun(rid, status).to_dict() for rid in runs},
        )
        ws.commit()
        return ws.ref


def mount(review):
    tools = Toolset(review.ws, session_directory=directory, schedules=False)
    for line in review.prompt.splitlines():
        if line.startswith("ws-git worktree add"):
            result = tools.terminal(line)
            assert not result.is_error, result.text


def cursors(ws):
    return json.loads(ws.files.read("cursors.json"))


def poll(ws):
    tools = Toolset(ws, session_directory=directory, schedules=False)
    result = tools.terminal("ws-sessions directory --jsonl | python check.py")
    assert not result.is_error, result.text
    return "Review new conversations" in result.text


@pytest.mark.parametrize("status", ["running", "paused", "interrupted"])
def test_defer_exact_head_without_starving_next_source(home, status):
    work(home, "outside")
    assert not poll(home)
    work(home, status=status)
    assert poll(home)
    assert prepare(home, directory, 1) is None
    assert not poll(home)
    work(home, "two")
    review = prepare(home, directory, 1)
    assert list(review.plan) == ["two"]
    mount(review)
    review.finish('["two"]')
    assert not poll(home)
    first = work(home)
    assert poll(home)
    review = prepare(home, directory, 1)
    assert str(first) in review.prompt
    review.abort()


def test_pinned_receipts_incremental_and_lost_history(home):
    first = work(home)
    work(home, "two")
    review = prepare(home, directory, 1)
    assert list(review.plan) == ["one"]
    second = work(home, runs=("first", "second"))
    mount(review)
    review.finish('["one"]')
    assert cursors(home)["one"]["head"] == first.commit
    review = prepare(home, directory, 2)
    assert f"--since {first} review/one {second}" in review.prompt
    mount(review)
    review.finish('["one", "two"]')
    assert not home.files.attachments()
    assert not poll(home)
    with home.store.open("one") as source:
        source.files.write("draft", "file only")
    assert prepare(home, directory, 2) is None
    assert not poll(home)
    with home.store.open("one") as source:
        source.checkout(first.commit)
    review = prepare(home, directory, 2)
    assert "--since " not in review.prompt
    mount(review)
    review.finish('["one"]')
    home.store.delete("one")
    work(home, runs=("first", "replacement"))
    review = prepare(home, directory, 2)
    assert "--since " not in review.prompt
    review.abort()
    home.store.delete("one")
    assert poll(home)
    assert prepare(home, directory, 2) is None
    assert "one" not in cursors(home)
    assert not poll(home)


@pytest.mark.parametrize(
    "reply",
    [
        '["outside"]',
        '{"one": "forged"}',
        '["one","one"]',
        '["one@head"]',
        "oops",
    ],
)
def test_reject_invalid_receipt(home, reply):
    work(home)
    review = prepare(home, directory, 1)
    mount(review)
    home.files.write(MEMORY, "unverified")
    with pytest.raises(ValueError):
        review.finish(reply)
    assert not cursors(home)
    assert home.files.read(MEMORY) == b"# Shared memory\n"
    assert poll(home)


def test_missing_trace_and_tampered_cursor(home):
    with home.store.open("one") as peer:
        peer.files.write(".trace/index.md", "# Forged trace")
    first = work(home)
    review = prepare(home, directory, 1)
    home.files.attach(first, "review/one")
    with pytest.raises(ValueError, match="Unverified"):
        review.finish('["one"]')
    review = prepare(home, directory, 1)
    mount(review)
    home.files.write("cursors.json", '{"one": {"head": "fake"}}')
    with pytest.raises(ValueError, match="host cursors"):
        review.finish('["one"]')
    assert not cursors(home)
    assert poll(home)


def test_crash_recovery(home):
    work(home)
    review = prepare(home, directory, 1)
    mount(review)
    home.files.write(MEMORY, home.files.read(MEMORY) + b"one\n")
    store = home.store
    home.close()
    with store.open(HOME) as reopened:
        recover(reopened)
        assert poll(reopened)
        assert not cursors(reopened)
        assert reopened.files.read(MEMORY) == b"# Shared memory\n"


def test_receipt_commit_failure(home, monkeypatch):
    work(home)
    review = prepare(home, directory, 1)
    mount(review)
    home.files.write(MEMORY, home.files.read(MEMORY) + b"one\n")
    commit = home.commit

    def fail_once(info):
        monkeypatch.setattr(home, "commit", commit)
        raise RuntimeError("interrupted receipt commit")

    monkeypatch.setattr(home, "commit", fail_once)
    with pytest.raises(RuntimeError, match="interrupted"):
        review.finish('["one"]')
    assert poll(home)
    assert not cursors(home)
    assert home.files.read(MEMORY) == b"# Shared memory\n"
    review = prepare(home, directory, 1)
    mount(review)
    home.files.write(MEMORY, home.files.read(MEMORY) + b"one\n")
    review.finish('["one"]')
    assert not poll(home)
    assert home.files.read(MEMORY) == b"# Shared memory\none\n"


def test_empty_receipt_rotates_past_skipped_source_across_restart(home):
    work(home)
    work(home, "two")
    first = prepare(home, directory, 1)
    assert list(first.plan) == ["one"]
    first.finish("[]")
    assert not cursors(home)

    store = home.store
    home.close()
    with store.open(HOME) as reopened:
        register_wsgit(reopened)
        second = prepare(reopened, directory, 1)
        assert list(second.plan) == ["two"]
        mount(second)
        second.finish('["two"]')
        assert set(cursors(reopened)) == {"two"}
        retry = prepare(reopened, directory, 1)
        assert list(retry.plan) == ["one"]
        retry.abort()


def test_partial_receipt_only_advances_reviewed_sources(home):
    work(home)
    work(home, "two")
    review = prepare(home, directory, 2)
    mount(review)
    review.finish('["two"]')
    assert set(cursors(home)) == {"two"}
    review = prepare(home, directory, 2)
    assert set(review.plan) == {"one"}
    home.files.write(MEMORY, "unverified")
    review.finish("[]")
    assert home.files.read(MEMORY) == b"# Shared memory\n"
    assert poll(home)
