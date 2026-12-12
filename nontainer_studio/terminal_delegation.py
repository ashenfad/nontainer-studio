"""Studio policy and catalog reads for nontainer's terminal delegation."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from nontainer import Answer, Job, Workspace
from nontainer.errors import SessionsError
from nontainer.sessions import Sessions
from nontainer.wsverb import FerrySpec, tag
from termish import CommandResult

from .prompts import _depth_refusal, _render_others, _render_published

if TYPE_CHECKING:
    from .sessions import Registry


class TerminalSessions(Sessions):
    """Keep one home helper for terminal calls, the runner and Studio."""

    def __init__(
        self, ws: Workspace, runner: Any, *, registry: Registry, **options: Any
    ):
        self.registry = registry
        super().__init__(ws, runner, **options)

    def ask(self, task: str, **options: Any) -> Job | Answer:
        # agex can use the same helper with a runner of its own.
        if options.get("runner") is not None:
            return super().ask(task, **options)
        owner = self.workspace.session
        if not options.get("resume") and self.registry.at_depth_cap(owner):
            raise SessionsError(
                _depth_refusal(self.registry.delegate_depth, terminal=True)
            )
        job = super().ask(task, **options)
        self._refresh()
        return job

    def pin(self, name: str, *, pinned: bool = True) -> Job:
        job = super().pin(name, pinned=pinned)
        self._refresh()
        return job

    def _refresh(self) -> None:
        # A --wait can keep the terminal open for minutes. Refresh the
        # strip as soon as the job exists, even for piped or nested asks.
        session = self.registry.get(self.workspace.session)
        if session is not None:
            session.publish({"type": "delegates_changed"})

    def collect(self, name: str) -> Answer:
        answer = super().collect(name)
        # Only terminal collections belong to a terminal result. A host
        # may use the same helper for a task of its own.
        call = getattr(self._terminal, "call", None)
        if call is not None and answer.branch:
            session = self.registry.get(self.workspace.session)
            if session is not None:
                session.hold_returned(call, [answer])
        return answer


def register_catalog(home: Workspace, registry: Registry, owner: str) -> None:
    """Bind Studio's read-only queries to this home, including on scratch.
    The grant lasts only while the adapter has installed ws-sessions."""
    spec = FerrySpec("ws-studio", map_bare_paths=False, stderr_prefix=True)
    usage = "usage: ws-studio published | others\n"

    def register(ws: Workspace) -> None:
        # The adapter attaches the home table to scratch before
        # rebinding. An independent fork or snapshot inherits no catalog.
        if ws.call_table is not home.call_table:
            return

        def command(ctx: Any) -> CommandResult | None:
            if ws.call_id is None or "ws-sessions" not in ws.runtime.commands:
                return CommandResult(
                    exit_code=1, stderr="requires a Studio terminal call\n"
                )
            args = list(ctx.args)
            if args == ["published"]:
                out = _render_published(registry.list_apps())
            elif args == ["others"]:
                out = _render_others(registry.others(owner), time.time(), terminal=True)
            elif args in (["--help"], ["-h"]):
                out = usage.rstrip()
            else:
                return CommandResult(exit_code=1, stderr=usage)
            ctx.stdout.write(out + "\n")
            return None

        ws.runtime.register_command(spec.verb, tag(command, spec), rebind=register)

    register(home)
