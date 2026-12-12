"""Opt-in, billable comparison. Run explicitly as in docs/delegation.md."""

import asyncio
import os
import re
from contextlib import closing

import pytest

from nontainer_studio import providers, turns
from nontainer_studio.sessions import Registry

PATH = "/workspace/kite.txt"
CONTENT = """Scout's "blue" kite
$5 & tea"""
TASK = f"""Write {PATH} with these two literal lines, then reply Done.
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


def _file(ws):
    fs = ws.files.fs
    return fs.read(PATH) if fs.exists(PATH) else None


def _transfer(events):
    for event in events:
        if (
            event["type"] != "tool_end"
            or event["name"] != "terminal"
            or event["is_error"]
        ):
            continue
        result = event["result"]
        if "] merge boss.scout (" in result:
            return "merge"
        if re.search(
            r"Updated \d+ paths? from boss\.scout(?:@[0-9a-f]+)?(?:\s|$)", result
        ):
            return "checkout"
    return None


def score(registry, parent):
    jobs = parent.delegates.list()
    job = jobs[0] if len(jobs) == 1 and jobs[0].name == "boss.scout" else None
    child = None
    if job and job.ref and PATH in job.changed.get("seed", ()):
        with closing(registry._store.resolve(job.ref)) as snapshot:
            child = _file(snapshot)

    actual = _file(parent.ws)
    transfer = _transfer(parent.events)
    checks = {
        "discovered": job is not None,
        "quoted": bool(job and job.task.removesuffix("\n") == TASK),
        "child_wrote": child is not None,
        "retrieved": transfer is not None and actual == child and child is not None,
        "no_parent_edit": not any(
            e["type"] == "tool_start" and e["name"] in ("file_edit", "file_write")
            for e in parent.events
        ),
        "content": actual is not None
        and actual.removesuffix(b"\n") == CONTENT.encode(),
    }
    return checks, transfer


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
        checks, transfer = score(registry, parent)
        calls = [e["name"] for e in parent.events if e["type"] == "tool_start"]
        print(loop, interface, checks, transfer, calls, flush=True)
        assert all(checks.values()), checks
    finally:
        await registry.aclose()
