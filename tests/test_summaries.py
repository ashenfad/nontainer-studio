"""The side generators: a transcript rendered for a model, and the
title and description read back off it.

The model is scripted (no key, no tokens) and everything around it is
the real thing — the same agno Agent the studio builds, over the same
transcript projection the shell renders.
"""

import json
from types import SimpleNamespace

import pytest
from agno.models.response import ModelResponse

from nontainer_studio import providers, summaries
from nontainer_studio.dummy import DummyModel


class ScriptedModel(DummyModel):
    """Answers one fixed string whatever it is asked, and keeps what it
    was asked so a test can see the prompt that was built."""

    def __init__(self, reply: str) -> None:
        super().__init__()
        self.reply = reply
        self.asked: list[str] = []

    def _plan(self, messages, **_) -> ModelResponse:  # type: ignore[override]
        self.asked.append(
            "\n".join(str(m.content) for m in messages if m.role == "user")
        )
        return ModelResponse(role="assistant", content=self.reply)


@pytest.fixture
def scripted_model(monkeypatch):
    """Whatever spec a generator asks for, it gets this model."""

    def install(reply: str) -> ScriptedModel:
        model = ScriptedModel(reply)
        built = []

        def build(spec=None, *, stream=True):
            built.append(stream)
            return model

        monkeypatch.setattr(providers, "build_model", build)
        model.built_streaming = built
        return model

    return install


def _session(*events) -> SimpleNamespace:
    """A stand-in for the session object a generator reads — the
    transcript is all of it that summaries touch."""
    return SimpleNamespace(
        events=[{"seq": i, **e} for i, e in enumerate(events)],
    )


# -- the transcript a generator is shown -------------------------------------


def test_transcript_carries_the_exchange_and_names_the_tools():
    """What the human asked, what the agent said, and one line per tool
    call — the tool's RESULT is the bulk of a transcript and the least
    of what it is about, so it stays out."""
    text = summaries.transcript_text(
        _session(
            {"type": "user", "text": "chart the revenue csv"},
            {"type": "tool_start", "name": "file_write", "args": {"path": "/app.py"}},
            {"type": "tool_end", "name": "file_write", "result": "wrote 4kb"},
            {"type": "text", "delta": "Charted it"},
            {"type": "text", "delta": " for you."},
            {"type": "done"},
        )
    )
    assert text.splitlines() == [
        "user: chart the revenue csv",
        "[tool] file_write {'path': '/app.py'}",
        "assistant: Charted it for you.",
    ]
    assert "wrote 4kb" not in text


def test_a_queued_message_reads_as_the_person_speaking():
    """An `interject` is a message the human queued while the agent
    worked, delivered with a tool result rather than starting a turn.
    It is still them speaking, and what they said names the work."""
    text = summaries.transcript_text(
        _session(
            {"type": "user", "text": "chart the revenue csv"},
            {"type": "tool_start", "name": "run_python", "args": {}},
            {"type": "interject", "id": "n1", "text": "make it a log scale"},
            {"type": "text", "delta": "Charted it."},
            {"type": "done"},
        )
    )
    assert text.splitlines() == [
        "user: chart the revenue csv",
        "[tool] run_python",
        "user: make it a log scale",
        "assistant: Charted it.",
    ]


def test_transcript_reads_through_an_edit():
    """A turn the human unsaid must not name the session: the
    projection is what the shell shows, and it is what a generator
    sees."""
    text = summaries.transcript_text(
        _session(
            {"type": "user", "text": "first ask"},
            {"type": "text", "delta": "first answer"},
            {"type": "user", "text": "second ask"},
            {"type": "text", "delta": "second answer"},
            {"type": "truncate", "to": 2},
        )
    )
    assert "first ask" in text and "second ask" not in text


def test_transcript_keeps_the_tail_and_no_half_lines():
    """Bounded so the prompt stays small, and bounded from the END: the
    recent exchange is what names the work."""
    events = []
    for i in range(400):
        events.append({"type": "user", "text": f"message {i:03d} " + "x" * 40})
        events.append({"type": "text", "delta": f"reply {i:03d}"})
    text = summaries.transcript_text(_session(*events), limit=500)
    assert len(text) <= 500
    assert "message 399" in text and "message 000" not in text
    # the cut lands mid-line; what is left of that line goes with it
    assert all(
        line.startswith(("user:", "assistant:", "[tool]")) for line in text.splitlines()
    )


def test_a_long_tool_argument_is_a_preview():
    """A file write carries the file. It is a hint about what the turn
    did, not the turn's content."""
    text = summaries.transcript_text(
        _session(
            {"type": "tool_start", "name": "file_write", "args": {"c": "y" * 5_000}}
        )
    )
    assert len(text) < 200 and text.startswith("[tool] file_write")


def test_an_empty_transcript_asks_no_model(scripted_model):
    model = scripted_model("never asked")
    assert summaries.generate_session_summary("dummy", "") is None
    assert summaries.generate_description("dummy", "   ") is None
    assert model.asked == []


# -- what comes back ---------------------------------------------------------


def test_refresh_includes_the_previous_pair_and_tail_in_one_request(scripted_model):
    prior = summaries.SessionSummary("Revenue dashboard", "Plots quarterly sales.")
    model = scripted_model(
        json.dumps(
            {"title": "Revenue dashboard", "description": "Plots sales by month."}
        )
    )
    tail = "user: fix chart ticks"
    assert summaries.generate_session_summary(
        "dummy", tail, previous=prior
    ) == summaries.SessionSummary("Revenue dashboard", "Plots sales by month.")
    (request,) = model.asked
    assert json.loads(request) == {
        "previous": {"title": prior.title, "description": prior.description},
        "recent_conversation": tail,
    }


def test_first_summary_clamps_fields_and_allows_no_description(scripted_model):
    model = scripted_model(
        json.dumps({"title": "x" * 100, "description": "word " * 200})
    )
    result = summaries.generate_session_summary("dummy", "hi")
    assert result.title == "x" * 60 and len(result.description) == 300
    assert json.loads(model.asked[0])["previous"] is None
    scripted_model(json.dumps({"title": "  My\n journal ", "description": None}))
    assert summaries.generate_session_summary(
        "dummy", "hi"
    ) == summaries.SessionSummary("My journal", None)


@pytest.mark.parametrize(
    "bad",
    [
        "invalid",
        "null",
        "[]",
        '{"title":"X"}',
        '{"title":"", "description":"X"}',
        '{"title":"X","description":123}',
        '{"title":"X","description":"  "}',
    ],
)
def test_bad_output_does_not_replace_a_previous_pair(scripted_model, bad):
    scripted_model(bad)
    assert summaries.generate_session_summary("dummy", "hi") is None


def test_generate_description_is_capped(scripted_model):
    scripted_model("It builds a revenue dashboard over the sales db.")
    assert summaries.generate_description("dummy", "hi") == (
        "It builds a revenue dashboard over the sales db."
    )
    scripted_model("word " * 200)
    assert len(summaries.generate_description("dummy", "hi")) == 300
    scripted_model("\n\n")
    assert summaries.generate_description("dummy", "hi") is None


def test_clean_description_takes_only_text():
    assert summaries._clean_description(None) is None
    assert summaries._clean_description(17) is None
    assert summaries._clean_description("one   two\nthree") == "one two three"


def test_the_generators_share_one_runner(scripted_model):
    """One prompt each, one model, one answer: the difference between a
    title and a description is the prompt it was asked for."""
    model = scripted_model("whatever")
    summaries.generate_session_summary("dummy", "transcript")
    summaries.generate_description("dummy", "transcript")
    assert len(model.asked) == 2
    assert summaries.SESSION_PROMPT != summaries.DESCRIPTION_PROMPT
    # the runner doesn't stream, so it asks for a model built for that
    assert model.built_streaming == [False, False]


def test_a_run_is_not_reported_to_agno(scripted_model, monkeypatch):
    """agno's telemetry is on unless the environment says otherwise."""
    from agno.api import agent as api

    sent = []
    monkeypatch.setattr(api, "create_agent_run", lambda run: sent.append(run))
    scripted_model("Revenue")
    assert summaries._generate(None, "name this", "user: hi") == "Revenue"
    assert sent == []
    # and the check above would have seen a report
    monkeypatch.delenv("AGNO_TELEMETRY")
    summaries._generate(None, "name this", "user: hi")
    assert len(sent) == 1


# -- which model runs them ---------------------------------------------------


def test_luna_default_stays_within_provider_and_respects_overrides(monkeypatch):
    monkeypatch.delenv("NONTAINER_STUDIO_SUMMARY_MODEL", raising=False)
    assert summaries.summary_spec("openai:gpt-5.6") == "openai:gpt-6-luna"
    assert summaries.summary_spec(None) is None
    assert summaries.summary_spec("openai") == "openai:gpt-6-luna"
    routed = "openrouter:openai/gpt-6.2-sol@provider"
    assert summaries.summary_spec(routed) == routed
    assert summaries.summary_spec("dummy") == "dummy"
    assert summaries.summary_spec("ollama:local") == "ollama:local"
    assert summaries.summary_spec("anthropic:claude") == "anthropic:claude"

    monkeypatch.setenv("NONTAINER_STUDIO_SUMMARY_MODEL", "dummy")
    assert summaries.summary_spec("openai:gpt-5.6") == "dummy"
    assert summaries.summary_spec(None) == "dummy"

    # a knob set to nothing is a knob nobody set
    monkeypatch.setenv("NONTAINER_STUDIO_SUMMARY_MODEL", "  ")
    assert summaries.summary_spec("openai:gpt-5.6") == "openai:gpt-6-luna"
