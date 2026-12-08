"""The mirror loop: attention cards out to chat surfaces, and the actions back.

One sqlite table, `$HERMES_HOME/inbox-mirror.db`:

    mirror(surface, board, task_id, message_id, thread_id, state, title, project, posted_at,
           PRIMARY KEY(surface, board, task_id))

`sync()` reconciles `attention_cards()` against that table: a card with no row is posted once, a
row whose card is live is reused untouched, and a row whose card left attention is deleted (or
edited to a resolved log, per the owner's matrix). A card that has been posted, resolved and then
comes back into attention gets a **new** post — the old row is retired first — so a live card never
sits behind a struck-through "resolved" line. The pane stays the source of truth; this is a window
onto it.

The resolution matrix (spec § F6, revised 2026-12-07), one table so the code has no fourth branch:

    keep_resolved false + delete works     -> delete the post; thread archived + locked
    keep_resolved false + delete refused   -> edit to resolved; thread archived + locked
    keep_resolved true                     -> edit to resolved; thread archived + locked

The thread is never deleted — archiving and locking it keeps the log readable and stops a stray
reply from reopening a settled decision.

Actions arrive from a surface's callbacks through `handle_action()`, which is the only place that
touches the card: `archive_card`, `answer_card`, `comment_card`, or `open_thread`. One press at a
time per card. Nothing here writes to a board.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path

from .surfaces import ChatSurface, MirrorItem, MirrorRef, PromptRef, render_prompt, render_prompt_settled

log = logging.getLogger(__name__)

# A row in one of these states already had its resolution applied; the card may come back
# (unblocked and blocked again) and that is a new post, not a resurrection of this one.
TERMINAL_STATES = ("resolved", "kept")

SCHEMA = """
CREATE TABLE IF NOT EXISTS mirror (
    surface    TEXT NOT NULL,
    board      TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    message_id TEXT NOT NULL,
    thread_id  TEXT,
    state      TEXT NOT NULL DEFAULT 'posted',
    title      TEXT NOT NULL DEFAULT '',
    project    TEXT NOT NULL DEFAULT '',
    actor      TEXT NOT NULL DEFAULT '',
    posted_at  REAL NOT NULL,
    PRIMARY KEY (surface, board, task_id)
)
"""

# Columns added after the first release. `CREATE TABLE IF NOT EXISTS` leaves an existing table
# alone, so a db written by an older build gains them here instead of failing every INSERT.
_MIGRATIONS = (
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("project", "TEXT NOT NULL DEFAULT ''"),
    ("actor", "TEXT NOT NULL DEFAULT ''"),
)

_COLUMNS = "surface, board, task_id, message_id, thread_id, state, title, project, actor"


class Mirror:
    def __init__(self, db_path, *, cards, archive, answer, comment=None, keep_resolved=None):
        self.db_path = Path(db_path)
        self._cards = cards
        self._archive = archive
        self._answer = answer
        if comment is None:
            from . import core  # lazy: mirror stays importable without the backend module
            comment = core.comment_card
        self._comment = comment
        self._keep = keep_resolved or (lambda: False)
        self._surfaces: dict[str, ChatSurface] = {}
        self._lock = threading.Lock()  # the loop thread and a button press both sync
        # One press at a time per card: `hermes kanban` takes 20-40 s, and a second press during
        # that window used to sail past the "is it still live" check and answer twice.
        self._busy: set[tuple[str, str, str]] = set()
        self._busy_lock = threading.Lock()
        self._init_db()

    # ── store ────────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(SCHEMA)
            have = {row["name"] for row in conn.execute("PRAGMA table_info(mirror)")}
            for column, decl in _MIGRATIONS:
                if column not in have:
                    conn.execute(f"ALTER TABLE mirror ADD COLUMN {column} {decl}")

    def _rows(self, surface_name: str) -> list[MirrorRef]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM mirror WHERE surface = ? ORDER BY posted_at",
                (surface_name,)).fetchall()
        return [MirrorRef(**dict(r)) for r in rows]

    def _row(self, surface_name: str, board: str, task_id: str) -> MirrorRef | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM mirror WHERE surface = ? AND board = ? AND task_id = ?",
                (surface_name, board, task_id)).fetchone()
        return MirrorRef(**dict(row)) if row else None

    def _insert(self, surface_name: str, item: MirrorItem, message_id, actor: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO mirror"
                " (surface, board, task_id, message_id, thread_id, state, title, project, actor,"
                " posted_at)"
                " VALUES (?, ?, ?, ?, NULL, 'posted', ?, ?, ?, ?)",
                (surface_name, item.board, item.task_id, str(message_id), item.title, item.project,
                 str(actor or ""), time.time()))

    def _set(self, ref: MirrorRef, *, state: str | None = None, thread_id=None,
             actor: str | None = None) -> None:
        with self._connect() as conn:
            if state is not None:
                conn.execute("UPDATE mirror SET state = ? WHERE surface = ? AND board = ? AND task_id = ?",
                             (state, ref.surface, ref.board, ref.task_id))
            if thread_id is not None:
                conn.execute("UPDATE mirror SET thread_id = ? WHERE surface = ? AND board = ? AND task_id = ?",
                             (str(thread_id), ref.surface, ref.board, ref.task_id))
            if actor is not None:
                conn.execute("UPDATE mirror SET actor = ? WHERE surface = ? AND board = ? AND task_id = ?",
                             (str(actor), ref.surface, ref.board, ref.task_id))

    def _drop(self, ref: MirrorRef) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM mirror WHERE surface = ? AND board = ? AND task_id = ?",
                         (ref.surface, ref.board, ref.task_id))

    def ref_for(self, surface_name: str, *, message_id=None, thread_id=None) -> MirrorRef | None:
        """The row behind a chat message or thread — how a button press finds its card."""
        with self._connect() as conn:
            if message_id is not None:
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM mirror WHERE surface = ? AND message_id = ?",
                    (surface_name, str(message_id))).fetchone()
                if row:
                    return MirrorRef(**dict(row))
            if thread_id is not None:
                row = conn.execute(
                    f"SELECT {_COLUMNS} FROM mirror WHERE surface = ? AND thread_id = ?",
                    (surface_name, str(thread_id))).fetchone()
                if row:
                    return MirrorRef(**dict(row))
        return None

    # ── the loop ─────────────────────────────────────────────────────────

    def sync(self, surfaces_=None) -> dict:
        """Reconcile every surface against `attention_cards()`. Never raises for a surface: one
        failing platform must not stop another."""
        result = {"posted": 0, "deleted": 0, "kept": 0, "errors": 0}
        targets = [s for s in (surfaces_ if surfaces_ is not None else self._surfaces.values()) if s]
        try:
            items = [MirrorItem.from_card(c) for c in self._cards() or ()]
        except Exception:
            result["errors"] += 1
            return result
        with self._lock:
            for surface in targets:
                name = str(getattr(surface, "name", "") or "")
                if not name:
                    result["errors"] += 1
                    continue
                self._surfaces[name] = surface
                try:
                    self._sync_surface(surface, items, result)
                except Exception:
                    result["errors"] += 1
        return result

    def _sync_surface(self, surface, items: list[MirrorItem], result: dict) -> None:
        live = {item.key: item for item in items}
        stored = {ref.key: ref for ref in self._rows(surface.name)}
        for key, item in live.items():
            ref = stored.get(key)
            if ref is None:
                self._publish(surface, item, result)
                continue
            if ref.state not in TERMINAL_STATES:
                continue  # one post per card per surface: a live row is reused, never re-posted
            # The card came back after its resolution was applied. That is a new post, not a
            # resurrection: retire the struck-through log first, or the channel keeps saying
            # "resolved" about a card that is waiting to be answered right now.
            if surface.delete(ref):
                self._drop(ref)
                self._publish(surface, item, result)
                result["deleted"] += 1
            else:  # no Manage Messages: re-render the log as a live, pressable post
                surface.update(ref, item, resolved=False)
                self._set(ref, state="posted", actor="")
                result["posted"] += 1
        keep = bool(self._keep())
        for key, ref in list(stored.items()):
            if key in live or ref.state in TERMINAL_STATES:
                continue
            gone = MirrorItem(board=ref.board, task_id=ref.task_id, title=ref.title, project=ref.project)
            if keep:
                surface.update(ref, gone, resolved=True)
                self._set(ref, state="kept")
                result["kept"] += 1
            elif surface.delete(ref):
                self._drop(ref)
                result["deleted"] += 1
            else:  # no Manage Messages, or the platform cannot delete: keep the log, kill the buttons
                surface.update(ref, gone, resolved=True)
                self._set(ref, state="resolved")
                result["kept"] += 1

    def _publish(self, surface, item: MirrorItem, result: dict) -> None:
        message_id = surface.post(item)
        if message_id is None or message_id == "":
            raise RuntimeError(f"{surface.name}: post() returned no message id for {item.key}")
        self._insert(surface.name, item, message_id)
        result["posted"] += 1

    # ── actions from a surface ───────────────────────────────────────────

    def card(self, board: str, task_id: str) -> dict | None:
        """One live attention card, read through `attention_cards()`. None when it is gone."""
        try:
            return next((c for c in self._cards() or ()
                         if str(c.get("board")) == str(board) and str(c.get("id")) == str(task_id)), None)
        except Exception:
            return None

    def handle_action(self, surface_name: str, board: str, task_id: str, action: str,
                      who: str = "", text: str = "") -> dict:
        """Apply one action a person took in chat, one press at a time per card.

        The key is `(surface, board, task_id)`, so a press on another card never waits on this
        one; the flag is released in `finally`, so a backend exception cannot wedge the card.
        """
        key = (str(surface_name), str(board), str(task_id))
        with self._busy_lock:
            if key in self._busy:
                return {"ok": False, "error": "that card is already working"}
            self._busy.add(key)
        try:
            return self._dispatch(surface_name, board, task_id, action, who, text)
        finally:
            with self._busy_lock:
                self._busy.discard(key)

    def _dispatch(self, surface_name: str, board: str, task_id: str, action: str,
                  who: str, text: str) -> dict:
        """One action, already guarded. An unknown card is refused before any backend call, so a
        stale button cannot archive something else."""
        card = self.card(board, task_id)
        if card is None:
            return {"ok": False, "error": "no such card (it was already resolved)"}
        verb = str(action or "").strip().lower()
        try:
            if verb == "archive":
                return _outcome(self._archive(board, task_id))
            if verb == "answer":
                answer = " ".join(str(text or "").split())
                if not answer:
                    return {"ok": False, "error": "empty answer"}
                out = _outcome(self._answer(board, task_id, answer, author=who))
                if out.get("ok") and str(who or "").strip():
                    # Remember the name for the `✓ answered by <user>` line when the post resolves.
                    ref = self._row(surface_name, board, task_id)
                    if ref is not None:
                        self._set(ref, actor=str(who).strip()[:64])
                return out
            if verb == "comment":
                # A thread reply is context: it lands on the card and changes nothing else. The
                # card keeps waiting, the row keeps its state, so the post and thread stay open.
                note = " ".join(str(text or "").split())
                if not note:
                    return {"ok": False, "error": "empty comment"}
                return _outcome(self._comment(board, task_id, note, author=who))
            if verb == "open":
                surface = self._surfaces.get(surface_name)
                if surface is None:
                    return {"ok": False, "error": f"no surface named {surface_name!r}"}
                ref = self._row(surface_name, board, task_id)
                if ref is None:
                    return {"ok": False, "error": "that card is not mirrored"}
                thread_id = surface.open_thread(ref, MirrorItem.from_card(card))
                if not thread_id:
                    return {"ok": False, "error": "could not open a thread"}
                self._set(ref, thread_id=thread_id)
                return {"ok": True, "thread_id": str(thread_id)}
            return {"ok": False, "error": f"unknown action {verb!r}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


def _outcome(value) -> dict:
    """`core.*` returns ``{"ok": bool, "error": str}``; normalise, never leak extra fields."""
    if isinstance(value, dict):
        out: dict = {"ok": bool(value.get("ok"))}
        if value.get("error"):
            out["error"] = str(value["error"])
        return out
    return {"ok": bool(value)}


# ── F7: an open prompt becomes a notice ──────────────────────────────────
# A prompt that opens in a desktop chat (clarify / approval / sudo / secret / vault.*) is a question
# the person answers in the app. A plugin cannot answer it — no `respond`, no actor, no authority
# (spikes t_8d886182 / t_8d886182b) — so this stores a notice per `(surface, session, prompt)` and
# withdraws it when the prompt settles. It never touches the prompt itself.

PROMPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS prompt (
    surface    TEXT NOT NULL,
    session_id TEXT NOT NULL,
    prompt_id  TEXT NOT NULL,
    message_id TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'posted',
    posted_at  REAL NOT NULL,
    PRIMARY KEY (surface, session_id, prompt_id)
)
"""


class PromptPing:
    """Post one notice per open prompt, withdraw it on settle. Same db file as the card mirror.

    `opened()` is idempotent by key — `on_session_prompt` can be redelivered, and a second post
    for the same prompt is noise. `settled()` with no notice is ignored: a settle that arrives
    before its open means the prompt was answered in the second before the notice went up, and
    inventing a post there would leave it stranded in the channel forever.

    `keep_resolved()` is read per call, like the card matrix: false deletes the notice, true (or a
    platform that refuses deletion) edits it to a settled line.
    """

    def __init__(self, db_path, *, keep_resolved=None):
        self.db_path = Path(db_path)
        self._keep = keep_resolved or (lambda: False)
        self._lock = threading.Lock()  # two prompts can open at once; one insert per key
        self._init_db()

    # ── store ────────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(PROMPT_SCHEMA)

    def _row(self, surface_name: str, session_id: str, prompt_id: str) -> PromptRef | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT surface, session_id, prompt_id, message_id, state FROM prompt"
                " WHERE surface = ? AND session_id = ? AND prompt_id = ?",
                (surface_name, session_id, prompt_id)).fetchone()
        return PromptRef(**dict(row)) if row else None

    def _insert(self, surface_name: str, session_id: str, prompt_id: str, message_id) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO prompt"
                " (surface, session_id, prompt_id, message_id, state, posted_at)"
                " VALUES (?, ?, ?, ?, 'posted', ?)",
                (surface_name, session_id, prompt_id, str(message_id), time.time()))

    def _set(self, ref: PromptRef, state: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE prompt SET state = ? WHERE surface = ? AND session_id = ? AND prompt_id = ?",
                (state, ref.surface, ref.session_id, ref.prompt_id))

    def _drop(self, ref: PromptRef) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM prompt WHERE surface = ? AND session_id = ? AND prompt_id = ?",
                         (ref.surface, ref.session_id, ref.prompt_id))

    # ── the two events ───────────────────────────────────────────────────

    def opened(self, surfaces_, event) -> dict:
        """`on_session_prompt`: one notice per prompt, per surface. Never raises for a surface."""
        result = {"posted": 0, "errors": 0}
        session_id, prompt_id = _prompt_key(event)
        if not session_id or not prompt_id:
            return result
        text = render_prompt(event)
        with self._lock:
            for surface in _notice_surfaces(surfaces_):
                try:
                    if self._row(surface.name, session_id, prompt_id) is not None:
                        continue  # redelivered open, or a settle that kept the line: already posted
                    message_id = surface.post_notice(text)
                    if message_id is None or message_id == "":
                        raise RuntimeError(f"{surface.name}: post_notice() returned no message id")
                    self._insert(surface.name, session_id, prompt_id, message_id)
                    result["posted"] += 1
                except Exception:
                    log.warning("%s: could not post the notice for prompt %s", surface.name,
                                prompt_id, exc_info=True)
                    result["errors"] += 1
        return result

    def settled(self, surfaces_, event) -> dict:
        """`on_session_prompt_settled`: delete the notice, or edit it when the owner keeps it."""
        result = {"deleted": 0, "edited": 0, "errors": 0}
        session_id, prompt_id = _prompt_key(event)
        if not session_id or not prompt_id:
            return result
        keep = bool(self._keep())
        text = render_prompt_settled(event)
        with self._lock:
            for surface in _notice_surfaces(surfaces_):
                try:
                    ref = self._row(surface.name, session_id, prompt_id)
                    if ref is None:
                        continue  # a settle without an open: nothing to withdraw
                    if not keep and surface.delete(ref):
                        self._drop(ref)
                        result["deleted"] += 1
                        continue
                    # keep_resolved, or a platform that cannot delete: the notice stays as a log.
                    surface.update(ref, text)
                    self._set(ref, state="settled")
                    result["edited"] += 1
                except Exception:
                    log.warning("%s: could not settle the notice for prompt %s", surface.name,
                                prompt_id, exc_info=True)
                    result["errors"] += 1
        return result


def _prompt_key(event) -> tuple[str, str]:
    """`(session_id, prompt_id)` — the pair that makes two prompts in one session two notices."""
    event = event if isinstance(event, dict) else {}
    return (str(event.get("session_id") or "").strip(), str(event.get("prompt_id") or "").strip())


def _notice_surfaces(surfaces_) -> list:
    """The surfaces that can hold a notice: a name, and `post_notice()`."""
    return [s for s in (surfaces_ or ())
            if s and str(getattr(s, "name", "") or "").strip()
            and callable(getattr(s, "post_notice", None))]


def default_prompt_ping() -> PromptPing:
    """The production ping: the card mirror's db file, the manifest's `discord_keep_resolved`."""
    from . import settings
    return PromptPing(
        settings.hermes_home() / "inbox-mirror.db",
        keep_resolved=lambda: bool(settings.get("discord_keep_resolved", False)),
    )


def default(db_path=None) -> Mirror:
    """The production mirror: real cards, real actions, the manifest's settings."""
    from . import core, settings
    return Mirror(
        db_path or (settings.hermes_home() / "inbox-mirror.db"),
        cards=core.attention_cards,
        archive=core.archive_card,
        answer=core.answer_card,
        comment=core.comment_card,
        keep_resolved=lambda: bool(settings.get("discord_keep_resolved", False)),
    )
