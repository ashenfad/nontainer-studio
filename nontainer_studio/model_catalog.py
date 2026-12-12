"""On-demand model lists. Only the configured provider receives its key."""

from __future__ import annotations

import os
import threading
import time
from itertools import islice

from . import providers

# The server's provider configuration is process-wide. Serialize refreshes
# per provider so simultaneous pickers share one request.
_locks = {name: threading.Lock() for name in providers._PROVIDERS}
_cache: dict[str, tuple[float, list[str], bool]] = {}


def _openai_chat(model: str) -> bool:
    # /models lists images, speech, embeddings and batch-only endpoints too.
    # OpenAI doesn't advertise tool support in this response.
    return model.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")) and not any(
        part in model
        for part in (
            "image",
            "audio",
            "transcribe",
            "tts",
            "realtime",
            "embedding",
            "moderation",
            "search",
            "deep-research",
            "codex",
            "instruct",
        )
    )


def _discover(name: str) -> list[str]:
    if name == "openrouter":
        return providers.refresh_openrouter()
    if name == "openai":
        from openai import OpenAI

        with OpenAI(timeout=6, max_retries=0) as client:
            return [
                m.id for m in islice(client.models.list(), 2000) if _openai_chat(m.id)
            ]
    if name == "anthropic":
        from anthropic import Anthropic

        with Anthropic(timeout=6, max_retries=0) as client:
            return [m.id for m in islice(client.models.list(limit=100), 500)]
    if name == "google":
        from google import genai

        with genai.Client(
            api_key=os.environ["GOOGLE_API_KEY"], http_options={"timeout": 6000}
        ) as client:
            return [
                m.name.removeprefix("models/")
                for m in islice(client.models.list(config={"page_size": 100}), 500)
                if m.name
                and "generateContent" in (m.supported_actions or [])
                and m.name.startswith("models/gemini-")
                and not any(
                    part in m.name for part in ("-live", "-image", "-tts", "-audio")
                )
            ]
    if name == "ollama":
        from ollama import Client

        return [m.model for m in Client(timeout=6).list().models if m.model]
    raise ValueError("unknown provider")


def browse(provider: dict) -> dict:
    """Keep good data for a day. Retry a failed refresh after a minute."""
    name = provider["name"]
    with _locks[name]:
        until, models, failed = _cache.get(name, (0, [], False))
        if time.monotonic() >= until:
            try:
                fresh = sorted(set(_discover(name)), key=str.casefold)
                if not fresh:
                    raise ValueError("empty model list")
            except Exception:
                # Never forward SDK errors, headers or account details to the UI.
                failed = True
            else:
                models, failed = fresh, False
            # Pulling a new local model should not need a Studio restart.
            ttl = 60 if failed or name == "ollama" else 86400
            _cache[name] = (
                time.monotonic() + ttl,
                models,
                failed,
            )
        return {
            "models": models or provider["models"] or [provider["default"]],
            "source": "fallback" if not models else "stale" if failed else "provider",
        }
