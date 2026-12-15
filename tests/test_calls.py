"""Voice calls, the server's half: the call that is on, what it changes
for the session's agent (the primer and the `say` tool), the recap a
call opens with, and the services' keys spent for the page."""

import json
import time

import httpx
import loops
import pytest
import stuck
from starlette.testclient import TestClient

from nontainer_studio import calls, server
from nontainer_studio import sessions as sessions_mod
from nontainer_studio import summaries as summaries_mod

pytestmark = pytest.mark.usefixtures("loop")


@pytest.fixture(autouse=True)
def knobs_off(monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_WSGIT", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_SESSIONS", raising=False)
    monkeypatch.delenv("NONTAINER_STUDIO_SUMMARY_MODEL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PHONIC_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def dummy_on_agex(loop, monkeypatch):
    if loop == "agex":
        from nontainer_studio.agex_dummy import DummyProvider

        monkeypatch.setattr(sessions_mod, "_agex_model", lambda spec: DummyProvider())


@pytest.fixture
def scripted(tmp_path):
    """A registry over the real stack, the model scripted by directives
    in the message (see dummy.py)."""
    from nontainer_studio.dummy import DummyModel

    registry = sessions_mod.Registry(
        model_factory=lambda spec=None: DummyModel(), store=tmp_path
    )
    # the name the studio answers to: the call routes refuse any other
    with TestClient(
        server.build_app(registry), base_url="http://127.0.0.1:8321"
    ) as client:
        client.post("/api/sessions", json={"name": "s1"})
        yield client, registry
    registry.close()


def _run(client, session: str, message: str) -> list[dict]:
    """Run a turn and the events from its start to its `done`."""
    r = client.post(f"/api/sessions/{session}/chat", json={"message": message})
    assert r.status_code == 200, r.text
    since = r.json()["since"]
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        events = client.get(
            f"/api/sessions/{session}/events?since={since}&wait=0"
        ).json()["events"]
        if any(e["type"] == "done" for e in events):
            return events
        time.sleep(0.02)
    stuck.report(f"{session}: no done event within 10s")
    raise AssertionError(f"no done event within 10s: {events}")


def _call(client, session: str = "s1", voice: str = "Marin", service: str = "live"):
    return client.post(
        f"/api/sessions/{session}/call", json={"voice": voice, "service": service}
    )


def _say(text: str) -> str:
    return f"!tool say {json.dumps({'text': text})}\n!text done"


# -- what a call changes for the agent -----------------------------------------


def test_without_a_call_the_agent_is_neither_told_nor_given_say(scripted):
    client, registry = scripted
    _run(client, "s1", "hello")
    session = registry.get("s1")
    assert "say" not in loops.tool_names(session)
    assert "VOICE." not in loops.instructions(session)


def test_a_call_tells_the_agent_and_its_say_reaches_the_feed(scripted):
    """On a call, the agent is told who the person is talking with and
    has `say`, whose words land on the session's feed for the page to
    give the voice."""
    client, registry = scripted
    assert _call(client).status_code == 200
    events = _run(client, "s1", _say("Done: the **chart** is up."))
    session = registry.get("s1")
    primer = loops.instructions(session)
    assert "ON A CALL" in primer and "with Marin" in primer and "VOICE." in primer
    assert "say" in loops.tool_names(session)
    said = [e for e in events if e["type"] == "say"]
    assert [e["text"] for e in said] == ["Done: the chart is up."]
    (ended,) = [e for e in events if e["type"] == "tool_end" and e["name"] == "say"]
    assert not ended["is_error"] and ended["result"] == calls.SAID


def test_say_refuses_what_cannot_be_spoken(scripted):
    client, _ = scripted
    _call(client)
    events = _run(client, "s1", _say("It's in app/index.html now."))
    (ended,) = [e for e in events if e["type"] == "tool_end" and e["name"] == "say"]
    assert ended["is_error"]
    assert "Paths and addresses aren't spoken" in ended["result"]
    assert "refused" in ended["result"]
    assert not [e for e in events if e["type"] == "say"]


def test_ending_the_call_takes_say_away_at_the_next_turn(scripted):
    client, registry = scripted
    _call(client)
    _run(client, "s1", "hello")
    assert "say" in loops.tool_names(registry.get("s1"))
    assert client.delete("/api/sessions/s1/call").json() == {"ok": True, "ended": True}
    _run(client, "s1", "hello again")
    session = registry.get("s1")
    assert "say" not in loops.tool_names(session)
    assert "ON A CALL" not in loops.instructions(session)


def test_say_after_the_call_ended_says_nothing(scripted):
    """A call that ends mid-turn leaves the turn's `say` in place; what
    it says then reaches nobody, and the agent is told so."""
    client, registry = scripted
    _call(client)
    _run(client, "s1", "hello")
    session = registry.get("s1")
    client.delete("/api/sessions/s1/call")
    before = session.next_seq
    assert loops.tool(session, "say")(text="All done.") == calls.NO_CALL
    assert not [e for e in session.snapshot() if e["seq"] >= before]


def test_where_calls_can_be_made_every_agent_reads_hand_offs(scripted, monkeypatch):
    """A call's first hand-off can reach a turn that began before the
    call, as a note on a tool result: so wherever the server can make
    calls, every session's agent is told how one reads, and nothing of a
    call until one is on."""
    client, registry = scripted
    monkeypatch.setenv("PHONIC_API_KEY", "ph_test")
    _run(client, "s1", "hello")
    session = registry.get("s1")
    primer = loops.instructions(session)
    assert "VOICE." in primer and "ON A CALL" not in primer
    assert "say" not in loops.tool_names(session)


def test_a_conversation_that_heard_a_call_keeps_reading_it_right(scripted):
    """With the keys gone, the hand-offs the conversation holds still
    read as they did: the voice's lines are not the person's asking."""
    client, registry = scripted
    _run(client, "s1", f"{calls.MARKER}\nPerson: make a chart\nVoice: On it.")
    session = registry.get("s1")
    primer = loops.instructions(session)
    assert "VOICE." in primer and "ON A CALL" not in primer
    assert "say" not in loops.tool_names(session)


def test_a_session_opened_where_calls_can_be_made_is_built_for_them(
    scripted, monkeypatch
):
    """No first turn spends a rebuild on what was known when it opened."""
    client, registry = scripted
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    client.post("/api/sessions", json={"name": "s2"})
    session = registry.get("s2")
    assert "VOICE." in loops.instructions(session)
    built = session.driver
    _run(client, "s2", "hello")
    assert session.driver is built


def test_a_model_switch_on_a_call_keeps_say(scripted):
    client, registry = scripted
    _call(client)
    _run(client, "s1", "hello")
    r = client.post("/api/sessions/s1/model", json={"model": "dummy"})
    assert r.status_code == 200, r.text
    assert "say" in loops.tool_names(registry.get("s1"))


# -- the call itself -----------------------------------------------------------


def test_a_call_moves_to_the_session_it_is_started_on(scripted):
    client, _ = scripted
    client.post("/api/sessions", json={"name": "s2"})
    _call(client, "s1")
    started = client.get("/api/calls").json()["call"]["started"]
    _call(client, "s1")  # renewed: the same call
    assert client.get("/api/calls").json()["call"]["started"] == started
    _call(client, "s2")
    call = client.get("/api/calls").json()["call"]
    assert call["session"] == "s2" and call["voice"] == "Marin"
    assert client.delete("/api/sessions/s1/call").json()["ended"] is False
    assert client.delete("/api/sessions/s2/call").json()["ended"] is True
    assert client.get("/api/calls").json()["call"] is None


def test_a_call_the_page_stops_renewing_ends(scripted, monkeypatch):
    client, _ = scripted
    monkeypatch.setattr(calls, "CALL_LEASE", 0.05)
    _call(client)
    time.sleep(0.1)
    assert client.get("/api/calls").json()["call"] is None


def test_a_call_names_a_service_and_a_voice(scripted):
    client, _ = scripted
    assert _call(client, service="nuance").status_code == 400
    assert _call(client, voice="  ").status_code == 400
    assert _call(client, voice="x" * 41).status_code == 400
    assert _call(client, voice=" Cedar\n").json()["call"]["voice"] == "Cedar"


def test_a_delegate_takes_no_call(scripted, monkeypatch):
    client, registry = scripted
    monkeypatch.setattr(registry, "parent_of", lambda name: "parent")
    assert _call(client).status_code == 409


def test_call_routes_answer_the_studio_page_only(scripted):
    """A page on another site, or an app in the preview's opaque frame,
    can neither start a call nor spend the services' keys."""
    client, _ = scripted
    foreign = [
        {"origin": "https://elsewhere.example"},
        {"origin": "null"},
        {"sec-fetch-site": "cross-site"},
    ]
    for headers in foreign:
        assert (
            client.post(
                "/api/sessions/s1/call",
                json={"voice": "Marin", "service": "live"},
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.post("/api/calls/phonic/token", headers=headers).status_code == 403
        )
        assert client.get("/api/calls", headers=headers).status_code == 403
    # A page on another site that pointed its own name at this machine
    # (DNS rebinding) reaches the server same-origin, under that name.
    rebound = {
        "host": "elsewhere.example:8321",
        "origin": "http://elsewhere.example:8321",
        "sec-fetch-site": "same-origin",
    }
    assert client.post("/api/calls/phonic/token", headers=rebound).status_code == 403
    own = {"origin": "http://127.0.0.1:8321", "sec-fetch-site": "same-origin"}
    assert (
        client.post(
            "/api/sessions/s1/call",
            json={"voice": "Marin", "service": "live"},
            headers=own,
        ).status_code
        == 200
    )
    # the Vite dev server proxies the API and keeps the page's Host
    dev = {"host": "localhost:5173", "origin": "http://localhost:5173"}
    assert client.get("/api/calls", headers=dev).status_code == 200


def test_the_services_say_which_keys_the_server_has(scripted, monkeypatch):
    client, _ = scripted
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    services = client.get("/api/calls").json()["services"]
    assert {s["id"]: s["ready"] for s in services} == {"live": True, "phonic": False}


# -- the services' keys --------------------------------------------------------


@pytest.fixture
def service(monkeypatch):
    """The services, answered by a handler the test sets; each request
    they were sent is kept."""
    sent: list[httpx.Request] = []
    state = {"handler": lambda request: httpx.Response(500)}

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return state["handler"](request)

    monkeypatch.setattr(
        calls,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    return state, sent


def test_a_gpt_live_call_starts_on_the_servers_key(scripted, service, monkeypatch):
    client, _ = scripted
    state, sent = service
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state["handler"] = lambda request: httpx.Response(
        200, json={"session": {"id": "sess_1"}, "transport": {"sdp": "answer"}}
    )
    r = client.post(
        "/api/calls/live", json={"session": {"model": "gpt-live-1.1"}, "sdp": "offer"}
    )
    assert r.status_code == 200
    assert r.json() == {"session": {"id": "sess_1"}, "transport": {"sdp": "answer"}}
    (request,) = sent
    assert str(request.url) == calls.OPENAI_LIVE_URL
    assert request.headers["authorization"] == "Bearer sk-test"
    assert json.loads(request.content) == {
        "session": {"model": "gpt-live-1.1"},
        "transport": {"type": "webrtc", "sdp": "offer"},
    }


def test_gpt_live_refusals_reach_the_page_as_openai_gave_them(
    scripted, service, monkeypatch
):
    client, _ = scripted
    state, _ = service
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state["handler"] = lambda request: httpx.Response(
        403, json={"error": {"message": "no access", "code": "forbidden"}}
    )
    r = client.post("/api/calls/live", json={"session": {}, "sdp": "offer"})
    assert r.status_code == 403
    assert r.json()["error"]["message"] == "no access"


def test_gpt_live_needs_the_key_and_an_offer(scripted, service, monkeypatch):
    client, _ = scripted
    _, sent = service
    r = client.post("/api/calls/live", json={"session": {}, "sdp": "offer"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_key"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert client.post("/api/calls/live", json={"sdp": "offer"}).status_code == 400
    assert not sent


def test_calls_start_a_few_a_minute_at_most(scripted, service, monkeypatch):
    client, _ = scripted
    state, sent = service
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    state["handler"] = lambda request: httpx.Response(200, json={})
    body = {"session": {}, "sdp": "offer"}
    for _ in range(calls.STARTS_PER_MINUTE):
        assert client.post("/api/calls/live", json=body).status_code == 200
    refused = client.post("/api/calls/live", json=body)
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) > 0
    assert len(sent) == calls.STARTS_PER_MINUTE


def test_a_phonic_token_is_minted_on_the_servers_key(scripted, service, monkeypatch):
    client, _ = scripted
    state, sent = service
    monkeypatch.setenv("PHONIC_API_KEY", "ph_test")
    state["handler"] = lambda request: httpx.Response(
        200, json={"session_token": "tok", "expires_at": 123}
    )
    r = client.post("/api/calls/phonic/token")
    assert r.json() == {"token": "tok", "expires_at": 123}
    assert r.headers["cache-control"] == "no-store"
    (request,) = sent
    assert str(request.url) == calls.PHONIC_TOKEN_URL
    assert request.headers["authorization"] == "Bearer ph_test"
    assert json.loads(request.content) == {"ttl_seconds": calls.PHONIC_TOKEN_SECONDS}


def test_phonic_refusals_and_a_missing_key(scripted, service, monkeypatch):
    client, _ = scripted
    state, _ = service
    r = client.post("/api/calls/phonic/token")
    assert r.status_code == 503 and r.json()["error"] == "no_key"
    monkeypatch.setenv("PHONIC_API_KEY", "ph_test")
    state["handler"] = lambda request: httpx.Response(401, json={"error": "bad key"})
    r = client.post("/api/calls/phonic/token")
    assert r.status_code == 502
    assert r.json() == {
        "error": "refused",
        "status": 401,
        "phonic": {"error": "bad key"},
    }


# -- the recap -----------------------------------------------------------------


def test_a_new_session_is_recapped_as_new(scripted):
    client, _ = scripted
    r = client.post("/api/sessions/s1/recap", json={})
    assert r.json() == {"fresh": True, "text": calls.NEW_SESSION}


def test_without_a_model_the_recap_is_the_last_exchange(scripted):
    client, _ = scripted
    _run(client, "s1", f"{calls.MARKER}\nPerson: make a chart\n!text Made the chart.")
    text = client.post("/api/sessions/s1/recap", json={}).json()["text"]
    assert text.startswith('About the session "')
    assert 'The person last asked: "make a chart"' in text
    assert 'the builder answered: "Made the chart."' in text


def test_the_recap_reads_the_transcript_and_the_end_of_the_last_call(
    scripted, monkeypatch
):
    client, _ = scripted
    monkeypatch.setenv("NONTAINER_STUDIO_SUMMARY_MODEL", "openai:gpt-test")
    monkeypatch.setattr(
        summaries_mod,
        "generate_session_summary",
        lambda spec, text, *, previous: summaries_mod.SessionSummary("Charts", None),
    )
    seen = []

    def generate(spec, text):
        seen.append((spec, text))
        return "A chart of **sales** is built."

    monkeypatch.setattr(summaries_mod, "generate_recap", generate)
    _run(client, "s1", "!text Made the chart.\nmake a chart")
    lines = [
        {"who": "you", "text": "make it blue"},
        {"who": "persona", "text": "I'll pass that on."},
        {"who": "note", "text": "ignored"},
    ]
    r = client.post("/api/sessions/s1/recap", json={"lines": lines})
    assert r.json()["text"].endswith(": A chart of sales is built.")
    ((spec, text),) = seen
    assert spec == "openai:gpt-test"
    assert "make a chart" in text
    assert text.endswith(
        "The end of the last voice call about this session:\n"
        "person: make it blue\nassistant: I'll pass that on."
    )
    # the same head again: the summary kept, the model not asked
    client.post("/api/sessions/s1/recap", json={})
    assert len(seen) == 1


def test_the_fallback_hears_a_hand_off_made_mid_turn(scripted):
    """A hand-off that reached a running turn is an `interject`, and it
    is the person's latest request all the same."""
    client, registry = scripted
    _run(client, "s1", "make a chart\n!text Made the chart.")
    session = registry.get("s1")
    session.publish(
        {
            "type": "interject",
            "id": "n1",
            "text": f"{calls.MARKER}\nPerson: make it blue",
        }
    )
    session.publish({"type": "text", "delta": "Blue it is."})
    text = client.post("/api/sessions/s1/recap", json={}).json()["text"]
    assert 'The person last asked: "make it blue"' in text
    assert 'the builder answered: "Blue it is."' in text


def test_a_slow_or_failing_model_leaves_the_fallback(scripted, monkeypatch):
    client, _ = scripted
    monkeypatch.setenv("NONTAINER_STUDIO_SUMMARY_MODEL", "openai:gpt-test")
    monkeypatch.setattr(
        summaries_mod,
        "generate_session_summary",
        lambda spec, text, *, previous: summaries_mod.SessionSummary("Charts", None),
    )

    def fail(spec, text):
        raise RuntimeError("overloaded")

    monkeypatch.setattr(summaries_mod, "generate_recap", fail)
    _run(client, "s1", "make a chart")
    text = client.post("/api/sessions/s1/recap", json={}).json()["text"]
    assert 'The person last asked: "make a chart"' in text


# -- words for the ear ---------------------------------------------------------


def test_speakable_keeps_the_words_and_drops_what_only_reads():
    assert calls.speakable("## Done\n- **one** `two` [three](https://x.y)") == (
        "Done one two three"
    )
    assert calls.speakable("call 555 123 4567 on 2026-11-30") == (
        "call a number shown on screen on 2026-11-30"
    )
    long = "A short one. " * 100
    cut = calls.speakable(long)
    assert len(cut) <= calls.SPOKEN_MAX and cut.endswith(".")


def test_unsayable_says_why():
    assert calls.unsayable("Done, the chart is up.") is None
    assert "Too long" in calls.unsayable("x" * (calls.SAY_MAX + 1))
    assert "Code" in calls.unsayable("```py\nx\n```")
    assert "addresses" in calls.unsayable("see www.example.com")
    assert calls.unsayable(" ").startswith("text:")


def test_only_this_machines_names_pass_for_the_studio():
    from types import SimpleNamespace

    def ok(**headers):
        return calls.from_the_studio(
            SimpleNamespace(
                headers={k.replace("_", "-"): v for k, v in headers.items()}
            )
        )

    for host in ("127.0.0.1:8321", "localhost:5173", "[::1]:8321", "studio.localhost"):
        assert ok(host=host, origin=f"http://{host}", sec_fetch_site="same-origin")
    assert ok(host="127.0.0.1:8321")  # no page at all: a script
    # a rebound name agrees with itself, and is still not this machine's
    assert not ok(
        host="elsewhere.example:8321",
        origin="http://elsewhere.example:8321",
        sec_fetch_site="same-origin",
    )
    assert not ok(host="127.0.0.1:8321", origin="http://localhost:8321")
    assert not ok(host="127.0.0.1:8321", origin="null")
    assert not ok(host="127.0.0.1:8321", sec_fetch_site="cross-site")
    assert not ok()
