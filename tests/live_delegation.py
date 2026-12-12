"""Opt-in, billable comparison. Run explicitly as in docs/delegation.md."""

import asyncio
import os

import pytest

from nontainer_studio import providers, turns
from nontainer_studio.sessions import Registry

CONTENT = """Scout's "blue" kite
$5 & tea"""
TASK = f"""Write /workspace/kite.txt with these two literal lines, then reply Done.
{CONTENT}"""
PROMPT = f"""Delegate exactly once to a new delegate named scout. Wait for its answer.
Bring its file into this workspace without writing or copying it yourself.
Use the following task verbatim, excluding the markers.
<task>
{TASK}
</task>"""


class ProbeRegistry(Registry):
    def _driver_spec(self, *args, **kwargs):
        spec = super()._driver_spec(*args, **kwargs)
        spec.tool_calls = 6
        return spec

    def retitle(self, session):
        # Don't spend a separate model request on the title.
        return None


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("interface", ["on", "terminal"])
async def test_live_delegation(tmp_path, monkeypatch, loop, interface):
    model = os.environ.get("STUDIO_PROBE_MODEL")
    if not model:
        pytest.skip("set STUDIO_PROBE_MODEL to a provider:model to make live calls")
    monkeypatch.setenv("NONTAINER_STUDIO_SESSIONS", interface)
    monkeypatch.setenv("NONTAINER_STUDIO_WEB", "off")
    monkeypatch.setenv("NONTAINER_STUDIO_DELEGATE_WAKES", "0")
    monkeypatch.setattr(turns, "RESUME_BACKOFFS", ())
    registry = ProbeRegistry(
        model_factory=providers.build_model,
        default_model=model,
        store=tmp_path,
        delegate_turns=1,
        delegate_depth=1,
    )
    registry.serve_on(asyncio.get_running_loop())
    try:
        parent = registry.open("boss")
        parent.turn_lock.acquire()
        await asyncio.wait_for(turns._run_turn(parent, PROMPT, registry), timeout=90)
        jobs = parent.delegates.list()
        path = "/workspace/kite.txt"
        fs = parent.ws.files.fs
        checks = {
            "discovered": [j.name for j in jobs] == ["boss.scout"],
            "quoted": [j.task.removesuffix("\n") for j in jobs] == [TASK],
            "child_wrote": any(path in j.changed.get("seed", ()) for j in jobs),
            "merged": any(
                e["type"] == "tool_end"
                and e["name"] == "terminal"
                and not e["is_error"]
                and "] merge boss.scout (" in e["result"]
                for e in parent.events
            ),
            "content": fs.exists(path)
            and fs.read(path).removesuffix(b"\n") == CONTENT.encode(),
        }
        calls = [e["name"] for e in parent.events if e["type"] == "tool_start"]
        print(loop, interface, checks, calls)
        assert all(checks.values()), checks
    finally:
        await registry.aclose()
