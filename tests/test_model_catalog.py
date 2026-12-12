"""Browse configured providers without making network requests."""

import io
import json
import urllib.request
from types import SimpleNamespace

import pytest

from nontainer_studio import model_catalog as catalog
from nontainer_studio import providers


@pytest.fixture(autouse=True)
def clear(monkeypatch):
    monkeypatch.setattr(catalog, "_cache", {})


def test_refresh_and_offline_fallback(monkeypatch):
    provider = {"name": "openai", "models": ["suggested"]}
    now = 0
    calls = []

    def discover(name):
        calls.append(name)
        if len(calls) == 2:
            return ["z", "a", "a"]
        raise OSError("private SDK diagnostics")

    monkeypatch.setattr(catalog, "_discover", discover)
    monkeypatch.setattr(catalog, "time", SimpleNamespace(monotonic=lambda: now))
    assert catalog.browse(provider) == {"models": ["suggested"], "source": "fallback"}
    now = 59
    assert catalog.browse(provider)["source"] == "fallback"
    now = 60
    assert catalog.browse(provider) == {"models": ["a", "z"], "source": "provider"}
    now += 86399
    assert catalog.browse(provider)["source"] == "provider"
    now += 2
    assert catalog.browse(provider) == {"models": ["a", "z"], "source": "stale"}
    assert calls == ["openai"] * 3


def test_openrouter_uses_one_catalog_for_picks_and_capabilities(monkeypatch):
    monkeypatch.setattr(providers, "_openrouter_meta", None)
    chat = dict(
        id="studio/chat",
        supported_parameters=["tools"],
        architecture=dict(input_modalities=["image"], output_modalities=["text"]),
        context_length=80000,
    )
    models = [
        chat,
        dict(chat, id="studio/chat:batch"),
        dict(id="studio/no-tools"),
        dict(chat, id="studio/art", architecture=dict(output_modalities=["image"])),
    ]
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *a, **kw: io.BytesIO(json.dumps({"data": models}).encode()),
    )
    assert catalog._discover("openrouter") == ["studio/chat"]
    assert providers.supports_vision("openrouter:studio/chat")
    assert providers.context_window("openrouter:studio/chat") == 80000


def test_openai_candidates(monkeypatch):
    from contextlib import nullcontext

    import openai

    rows = [
        "gpt-6-luna",
        "gpt-6.3-astra",
        "gpt-image-1",
        "text-embedding-3-small",
        "gpt-realtime",
    ]
    client = SimpleNamespace(
        models=SimpleNamespace(list=lambda: [SimpleNamespace(id=id) for id in rows])
    )
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: nullcontext(client))
    assert catalog._discover("openai") == rows[:2]
