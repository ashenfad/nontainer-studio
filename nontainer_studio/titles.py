"""Session titles, generated descriptions and when to refresh them."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .session import Session
from .summaries import SessionSummary, _clean_description

log = logging.getLogger(__name__)

DEFAULT_TITLE = "New session"


TITLE_MAX = 60  # the rail is ~200px; anything longer is ellipsis anyway


TITLE_TURNS = 5
"""User turns between one generated title and the next. A session's
subject moves, and the name in the rail should move with it — but a
name that changed every turn would be something the human has to
re-read to find the session they left, and every generation is a model
call. Five turns is far enough apart to be cheap and near enough that
a session that became something else is not listed under what it was.
"""


def _title_cursor(event: dict) -> tuple[int, int] | None:
    """The transcript cursor a title event was generated from, or None
    for one recorded before the cursor rode along — which is a name
    nothing can date, and says so rather than inventing a position."""
    at_seq, turns = event.get("at_seq"), event.get("turns")
    if isinstance(at_seq, int) and isinstance(turns, int):
        return at_seq, turns
    return None


def _clean_title(title: object) -> str | None:
    """Free text -> a rail label, or None for "no title".

    Collapse whitespace, bound the length and treat blank as absent
    so clearing a user title reveals the generated one.
    """
    if not isinstance(title, str):
        return None
    text = " ".join(title.split())
    return text[:TITLE_MAX] or None


@dataclass(frozen=True)
class TitleSource:
    """Capture the transcript and model before the next turn can start."""

    epoch: int
    model: str | None
    events: list[dict]
    at_seq: int

    @classmethod
    def capture(cls, session: Session) -> TitleSource:
        return cls(session.summary_epoch, session.model, *session.snapshot_with_next())


class TitlesMixin:
    """Session titles, as part of ``Registry``.

    A mixin over the registry's state (``_lock``, ``_default_model``) and
    its manifest methods, which ``Registry`` brings.
    """

    def title_of(self, name: str, manifest: dict | None = None) -> str:
        """The rail label. The human's own title always wins; the agent's
        fills the gap; neither means the session hasn't been named yet.
        Pass ``manifest`` to resolve a batch without re-reading the file
        (and to stay lock-free while a caller holds ``_lock``)."""
        entry = (manifest or self._manifest())["titles"].get(name) or {}
        return entry.get("user") or entry.get("agent") or DEFAULT_TITLE

    def description_of(self, name: str, manifest: dict | None = None) -> str | None:
        """The session description, independent of any published app."""
        entry = (manifest or self._manifest())["titles"].get(name) or {}
        return _clean_description(entry.get("description"))

    def set_user_title(self, name: str, title: str | None) -> str:
        """The human's override — outranks the agent forever. ``None``/
        blank CLEARS it, falling back to whatever the agent last said."""
        return self._set_title(name, "user", title)

    def set_agent_title(self, name: str, title: str | None) -> str:
        """The generated name. Always stored, even when a user title is
        hiding it: clearing theirs should reveal the latest name for the
        session, not a stale one."""
        return self._set_title(name, "agent", title)

    def _set_title(self, name: str, tier: str, title: str | None) -> str:
        """Write one tier of a session's title.

        Takes ``_lock``: a title is written from a worker thread, and
        this is a read-modify-write of the whole manifest.
        """
        with self._lock:
            manifest = self._manifest()
            entry = dict(manifest["titles"].get(name) or {})
            entry[tier] = _clean_title(title)
            manifest["titles"][name] = entry
            self._save_manifest(manifest)
            return self.title_of(name, manifest)  # manifest passed: no re-lock

    def _store_generated_title(
        self,
        session: Session,
        summary: SessionSummary,
        at_seq: int,
        turns: int,
        epoch: int,
    ) -> dict | None:
        """Write a generated name and the transcript cursor it was read
        from — the seq the transcript stood at, and the user turns it
        held — which is what the cadence measures the next generation
        against. Returns the fields it published.

        Naming runs OVERLAP. A turn releases the turn lock before the
        session is named, so a second turn's run can start while the
        first's model call is still out, and the two can finish in
        either order. The cursor is what tells them apart: a stored one
        ahead of this call's belongs to a name read from a later
        transcript, and writing an older name over it would step the
        rail back to something the session has already moved past. The
        read and the write are one critical section, so two runs cannot
        both decide they are the newer.
        """
        with self._lock:
            name = session.name
            if (
                self._sessions.get(name) is not session
                or session.summary_epoch != epoch
            ):
                return None
            manifest = self._manifest()
            entry = dict(manifest["titles"].get(name) or {})
            if int(entry.get("at_seq") or 0) >= at_seq:
                return None
            stored = {
                "agent": summary.title,
                "description": summary.description,
                "at_seq": at_seq,
                "turns": turns,
            }
            manifest["titles"][name] = entry | stored
            self._save_manifest(manifest)
            # A rewind or newer result must not slip between the write and
            # its event. Otherwise a future edit could restore a stale pair.
            shown = self.title_of(name, manifest)
            session.publish({"type": "title", "title": shown, **stored})
            return stored

    def _restore_generated_title(
        self, session: Session, surviving: dict | None, cut: int
    ) -> None:
        """Restore both generated fields and date them from the same event."""
        with self._lock:
            session.summary_epoch += 1
            name = session.name
            manifest = self._manifest()
            entry = dict(manifest["titles"].get(name) or {})
            if surviving is None:
                # A title may predate the event window. Clear only metadata
                # whose cursor proves it saw the removed prompt.
                if int(entry.get("at_seq") or 0) <= cut:
                    return
                surviving = {}
            cursor = _title_cursor(surviving)
            entry["agent"] = _clean_title(
                surviving.get("agent") or surviving.get("title")
            )
            entry["description"] = _clean_description(surviving.get("description"))
            if cursor is None:
                entry.pop("at_seq", None)
                entry.pop("turns", None)
            else:
                entry["at_seq"], entry["turns"] = cursor
            manifest["titles"][name] = entry
            self._save_manifest(manifest)

    def retitle(
        self, session: Session, source: TitleSource | None = None
    ) -> dict | None:
        """Name the session from its own transcript, when the cadence
        says a name is due. Returns what was stored — the generated name
        under ``agent``, with the transcript cursor it was read from —
        or ``None`` when nothing was stored. What was stored is not
        necessarily what SHOWS: a human title outranks it, and
        :meth:`title_of` is what answers that.

        The studio's answer, not the agent's: a second, tiny model run
        over the transcript this registry already holds, made after the
        turn it reads and owing that turn nothing. A failure is logged
        and costs the previous title nothing.

        Blocking — a model call and a manifest write — so callers run
        it off the event loop, and never while holding the turn lock.
        """
        from . import summaries

        source = source or TitleSource.capture(session)
        if source.epoch != session.summary_epoch:
            return None
        spec = summaries.summary_spec(source.model or self._default_model)
        if spec is None:
            return None
        manifest = self._manifest()
        visible = self._visible(source.events)
        turns = sum(1 for _, e in visible if e.get("type") == "user")
        if not self._title_due(session, manifest, visible):
            return None
        transcript = summaries.visible_text(visible)
        # A manual title is a display override. Refresh the generated pair
        # underneath it, including older sessions which only have a title.
        entry = manifest["titles"].get(session.name) or {}
        prior_title = _clean_title(entry.get("agent"))
        previous = (
            SessionSummary(prior_title, self.description_of(session.name, manifest))
            if prior_title
            else None
        )
        try:
            summary = summaries.generate_session_summary(
                spec, transcript, previous=previous
            )
        except Exception as e:  # noqa: BLE001 - a name is never worth a turn
            log.info("titles: %s went unnamed (%s)", session.name, e)
            return None
        if summary is None:
            return None
        return self._store_generated_title(
            session, summary, source.at_seq, turns, source.epoch
        )

    def _summary_spec(self, session: Session) -> str | None:
        """Resolve the configured summary model using the session or registry default.

        ``None`` means there is no model configured at all, and then
        nothing is generated — a registry built without a default model
        is one whose embedder never chose a provider, and a summary is
        not the thing to go looking for one on its behalf. The server
        resolves the default at startup and fails fast without one, so
        this is None only where the studio itself would have nothing to
        run a turn on either.
        """
        from . import summaries

        return summaries.summary_spec(session.model or self._default_model)

    def _title_due(
        self,
        session: Session,
        manifest: dict,
        visible: list[tuple[int, dict]],
    ) -> bool:
        """Whether to generate a title for ``session`` right now.

        The first one lands after the first turn that was a real
        exchange — a message and an answer with words in it. After
        that, every ``TITLE_TURNS`` user turns: a session whose subject
        moved gets the name it has now, and one that did not costs a
        small run once in five turns.

        A human title changes nothing here. Theirs is the name that
        shows, and the generated one is kept current underneath it, so
        clearing theirs reveals a name for the session as it now stands
        rather than the one it was given before they renamed it.

        A delegate is never named: it is labelled by the handle its
        parent gave it, and the rail lists no row for a name to go in.
        """
        if self.is_delegate(session.name, manifest):
            return False
        entry = manifest["titles"].get(session.name) or {}
        cursor = _title_cursor(entry)
        if not entry.get("agent") or cursor is None:
            # Never named, or named at a point in the transcript nobody
            # wrote down — a rewind past the cursor, or a manifest from
            # before names carried one. Read the name again at the next
            # real exchange rather than date it by guesswork.
            return self._real_exchange(visible)
        # The front of the event window can roll off between reads.
        # Count from the cursor, even when old user turns have disappeared.
        at_seq, _ = cursor
        return (
            sum(1 for seq, e in visible if seq >= at_seq and e.get("type") == "user")
            >= TITLE_TURNS
        )

    @staticmethod
    def _real_exchange(visible: list[tuple[int, dict]]) -> bool:
        """Whether the transcript holds a message and an answer to it.

        A turn that errored, was stopped, or spent itself on tool calls
        has produced nothing to name the session after — and a name
        read off one of those is the name the session keeps for the
        next five turns.
        """
        asked = False
        for _, event in visible:
            kind = event.get("type")
            if kind == "user":
                asked = True
            elif asked and kind == "text" and (event.get("delta") or "").strip():
                return True
        return False
