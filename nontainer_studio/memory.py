"""Host policy for the opt-in shared memory session."""

import logging
import os
import re
import time
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime

from nontainer import conversation
from nontainer.schedule_specs import validate_cron

from . import config, curator

log = logging.getLogger(__name__)
WATCH = f"{curator.HOME}:{curator.MEMORY}"


@dataclass(frozen=True)
class Settings:
    model: str | None
    cron: str
    max_sources: int
    tool_calls: int
    wakes: int


def settings():
    if not config._flag("NONTAINER_STUDIO_CURATOR"):
        return None
    if not (
        config.commons_enabled()
        and config.directory_enabled()
        and config.wsgit_enabled()
        and config._delegate_wakes()
    ):
        raise ValueError(
            "Curator requires the local executor, COMMONS, DIRECTORY, WSGIT "
            "and a positive DELEGATE_WAKES budget"
        )
    cron = os.getenv("NONTAINER_STUDIO_CURATOR_CRON", "*/5 * * * *")
    validate_cron(cron, require_occurrence=True)
    sources = int(os.getenv("NONTAINER_STUDIO_CURATOR_MAX_SOURCES", "4"))
    calls = int(os.getenv("NONTAINER_STUDIO_CURATOR_TOOL_CALLS", "20"))
    wakes = int(os.getenv("NONTAINER_STUDIO_CURATOR_WAKES", str(config.DEFAULT_WAKES)))
    if min(sources, calls, wakes) < 1:
        raise ValueError("Curator limits must be positive")
    return Settings(
        os.getenv("NONTAINER_STUDIO_CURATOR_MODEL") or None, cron, sources, calls, wakes
    )


def provision(registry):
    """One Studio owner per store. Reserve before creating the branch.

    The seed and its marker commit together. A crash before the final manifest
    rename leaves a reservation that can finish without reseeding user edits.
    """
    manifest = registry._manifest_strict()
    if manifest is None:
        raise ValueError("Cannot provision curator with an unreadable manifest")
    name = curator.HOME
    row = manifest["sessions"].get(name)
    store = registry._store
    if (
        row is None
        and not store.exists(name)
        and name not in registry._names_apps_keep(manifest)
    ):
        row = manifest["sessions"][name] = {
            "db": registry._mint_db_path(manifest),
            "curator": "starting",
        }
        manifest["created"][name] = time.time()
        registry._save_manifest(manifest)
    if (
        not row
        or row.get("curator") not in ("starting", "ready")
        or name in manifest["delegates"]
    ):
        raise ValueError(".memory already exists without curator ownership")
    starting = row["curator"] == "starting"
    with store.open(name, create=starting, autocommit=False) as ws:
        if not ws.provider.kv.get("__studio_memory_owner__"):
            if not starting or ws.files.fs.list(ws.root):
                raise ValueError(".memory has no curator marker")
            since = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            curator.seed(ws, registry.curator.cron, since)
            ws.provider.kv["__studio_memory_owner__"] = True
            ws.commit(info={"tool": "init"})
        else:
            curator.recover(ws)
    if starting:
        row["curator"] = "ready"
        registry._save_manifest(manifest)


def _with_watch(text):
    # ws-watch add rewrites comments and formatting. Insert only the new
    # entries, then prove the parsed result differs by exactly those entries.
    expected = tomllib.loads(text)
    paths = expected["paths"]
    if not paths or WATCH in paths:
        return text
    paths.insert(0, WATCH)
    expected.setdefault("modes", {})[WATCH] = "additions"
    updated = re.sub(
        r"(?m)^([ \t]*paths[ \t]*=[ \t]*\[)", rf'\1"{WATCH}", ', text, count=1
    )
    mode = f'"{WATCH}" = "additions"\n'
    updated, count = re.subn(r"(?m)^(\[modes\].*\n)", rf"\1{mode}", updated, count=1)
    if not count:
        updated += "\n[modes]\n" + mode
    if len(updated.encode()) > 65536 or tomllib.loads(updated) != expected:
        raise ValueError("cannot safely extend this declaration")
    return updated


def seed_watch(ws):
    """Only on a new top-level workspace. An existing file is user policy."""
    if ws.files.exists("ws-watch.toml"):
        result = ws.terminal("ws-watch ls")
        if result.exit_code or len(result.stdout.splitlines()) >= 8:
            log.warning(
                "%s: leaving invalid or full ws-watch.toml intact: %s",
                ws.session,
                result.stderr,
            )
            return
        text = ws.files.read("ws-watch.toml").decode()
        try:
            updated = _with_watch(text)
        except ValueError as exc:
            log.warning("%s: leaving ws-watch.toml intact: %s", ws.session, exc)
        else:
            if updated != text:
                ws.files.write("ws-watch.toml", updated)
        return
    result = ws.terminal(f"ws-watch add --mode additions {WATCH}")
    if result.exit_code:
        log.warning("%s: cannot seed memory watch: %s", ws.session, result.stderr)


def committed_reply(ws, run_id):
    # A provider stream may end normally even if the harness failed to persist.
    snapshot = ws.store.repo.snapshot(commit=ws.head)
    index = conversation.read_index(snapshot)
    if not index or index.runs[-1:] != (run_id,):
        raise RuntimeError("Curator turn did not commit")
    body = conversation.read_runs(snapshot, [run_id], index)[run_id]
    run = ws.store.traces[index.harness].read(body)
    if run.status != "completed" or not run.reply:
        raise RuntimeError("Curator turn incomplete")
    return run.reply
