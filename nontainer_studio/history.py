"""Letting old history go.

A session keeps every state it was ever in, so its store only grows.
Once a day the studio drops what sessions held more than
``NONTAINER_STUDIO_HISTORY_DAYS`` ago (``Store.expire``). Every session
as it is now stays, and so do publications, tags and what ``ws-git``,
delegates and schedules point at. The studio also writes commits down in
places the store does not read, so it names those itself.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import anyio
from nontainer import Ref
from nontainer.errors import WorkspaceError

from . import curator

log = logging.getLogger(__name__)

DAY = 24 * 3600
FIRST = 600
"""Seconds from the server's start to the first pass."""
RETRY = 60
PATIENCE = 3600
"""How often a pass that is due looks for a moment with no turn running,
and how long it goes on looking before it runs beside one."""


def pointed_at(registry: Any) -> set[str]:
    """The commits the studio's own records name.

    - Where each version of an app was published from: a restore and a
      branch go back to it, and unpublished changes are counted from it.
    - What a working app's schedules run from, and the revision it was
      last compared with.
    - What an open session has mounted (``ws-git worktree``).
    - Where the memory curator last read each session to.
    """
    commits: set[str | None] = set()
    with registry._lock:
        for app in registry._manifest()["apps"].values():
            commits.update(v.get("commit") for v in app["versions"].values())
        for entry in registry.app_schedules.working.values():
            commits.update((entry.get("head"), entry.get("checked")))
        for session in registry._sessions.values():
            mounts = session.ws.files.attachments().values()
            commits.update(ref.rpartition("@")[2] for ref in mounts)
        curated = registry.memory_owned
    head = registry._store.repo.branches.get(curator.HOME) if curated else None
    if head is not None:
        try:
            with registry._store.resolve(Ref(curator.HOME, head)) as home:
                commits.update(curator.read_to(home))
        except WorkspaceError:
            pass  # deleted since
    commits.discard(None)
    return commits  # type: ignore[return-value]


def expire(registry: Any) -> int:
    """Drop what is older than the setting; how many commits expired."""
    if registry.history_days <= 0:
        return 0
    return registry._store.expire(
        older_than=registry.history_days * DAY, keep=sorted(pointed_at(registry))
    )


async def expire_forever(registry: Any) -> None:
    """A pass a while after the server starts, then one a day. One that
    fails costs that pass and not the schedule."""
    delay = FIRST
    while True:
        await asyncio.sleep(delay)
        delay = DAY
        waited = 0
        while waited < PATIENCE and any(
            session.busy for session in list(registry._sessions.values())
        ):
            await asyncio.sleep(RETRY)
            waited += RETRY
        try:
            count = await anyio.to_thread.run_sync(expire, registry)
        except Exception as e:  # noqa: BLE001 - the schedule outlives a bad pass
            log.warning("letting go of old history failed: %s", e)
        else:
            if count:
                log.info(
                    "let go of history more than %g days old", registry.history_days
                )
