"""The chat-surface seam: what the mirror loop needs from any chat platform.

The loop (`desktop_inbox/mirror.py`) never imports a platform SDK. It posts, edits and deletes
through this interface, so adding Telegram, Slack or anything else is a new file that calls
`register_surface()` — not a change to the loop.

A surface is anything with:

  ``name``                                    the registry key, e.g. ``"discord"``
  ``post(item) -> str``                       publish one card, return the message id
  ``update(ref, item, resolved=False)``       edit a post (``resolved=True`` = struck-through log;
                                              ``ref.actor`` names who answered, when known)
  ``delete(ref) -> bool``                     remove a post; ``False`` = the platform refused
  ``open_thread(ref, item) -> str | None``    a thread on that post, if the card is a decision

An open chat prompt is not a card: it gets a **notice** (spec § F7), with no buttons and no thread,
because a plugin cannot answer a gateway prompt. A surface that posts notices also provides
``post_notice(text) -> id``, and edits/removes one through the same ``update(ref, text)`` /
``delete(ref)`` — the ref is a ``PromptRef`` and the text is the rendered notice.

Actions (archive / open / answer / comment) are *not* part of the surface contract: they arrive
from the platform's own callbacks, which call ``Mirror.handle_action(...)``. The surface only
renders and stores; the mirror owns what an action means. ``render_seed(item)`` is the thread's
opening message, shared by every surface so the wording lives in one place.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

# Fired once at plugin start (after the plugin host has finished discovering plugins), so another
# plugin can add a platform without importing the loop:
#
#     def register(ctx):
#         ctx.register_hook("desktop_inbox_register_surfaces", add_telegram)
#
#     def add_telegram(register=None, surfaces=None, **_):
#         register(TelegramSurface(...))
HOOK = "desktop_inbox_register_surfaces"


def epoch_seconds(value) -> float | None:
    """Epoch seconds from a number or an ISO string (cron writes those); None when unusable."""
    if isinstance(value, (int, float)):
        return float(value) or None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return float(text) or None
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


@dataclass(frozen=True)
class MirrorItem:
    """One attention card, reduced to what a chat post shows."""

    board: str
    task_id: str
    title: str
    project: str = ""
    reason: str = ""
    status: str = ""
    chat_id: str | None = None
    decision: dict | None = None  # {"question": str, "options": [str, ...]} or None
    body: str = ""                # the card body; its first paragraph is the thread's "problem"
    since: float | None = None    # when the card entered this state (epoch seconds), for the age

    @classmethod
    def from_card(cls, card: dict) -> "MirrorItem":
        """From an `attention_cards()` row (tolerant: fixture boards carry fewer fields)."""
        return cls(
            board=str(card.get("board") or ""),
            task_id=str(card.get("id") or ""),
            title=str(card.get("title") or ""),
            project=str(card.get("project") or ""),
            reason=str(card.get("reason") or ""),
            status=str(card.get("status") or ""),
            chat_id=card.get("chat_id"),
            decision=card.get("decision") if isinstance(card.get("decision"), dict) else None,
            body=str(card.get("body") or ""),
            since=epoch_seconds(card.get("since")),
        )

    @property
    def key(self) -> tuple[str, str]:
        return (self.board, self.task_id)


@dataclass
class PromptRef:
    """A posted prompt notice: which message carries which open prompt on which surface (F7)."""

    surface: str
    session_id: str
    prompt_id: str
    message_id: str
    state: str = "posted"  # posted | settled


@dataclass
class MirrorRef:
    """A stored post: which message carries which card on which surface."""

    surface: str
    board: str
    task_id: str
    message_id: str
    thread_id: str | None = None
    state: str = "posted"  # posted | resolved | kept
    title: str = ""
    project: str = ""
    actor: str = ""  # who answered it in chat, for the `✓ answered by <user>` log line

    @property
    def key(self) -> tuple[str, str]:
        return (self.board, self.task_id)


@runtime_checkable
class ChatSurface(Protocol):
    name: str

    def post(self, item: MirrorItem) -> str: ...

    def update(self, ref: MirrorRef, item: MirrorItem, resolved: bool = False) -> None: ...

    def delete(self, ref: MirrorRef) -> bool: ...

    def open_thread(self, ref: MirrorRef, item: MirrorItem) -> str | None: ...


_REGISTRY: dict[str, ChatSurface] = {}
_hook_fired = False

# ── the thread seed ──────────────────────────────────────────────────────
# The thread says each thing once: the question, the problem, the options, one instruction.
# The title is the thread's own name, the raw `Decision:` block never leaves the card, and the
# buttons below the seed carry the option labels only.

SEED_INSTRUCTION = "*Pick an option below, or reply with your answer — a reply settles the card.*"
SEED_INSTRUCTION_NO_OPTIONS = "*Reply with your answer — a reply settles the card.*"
_HINT_SEP = " — "
_DECISION_LINE = re.compile(r"\s*Decision:\s*\S")
_BULLET_LINE = re.compile(r"\s*[-*]\s+\S")


def option_label(text: str) -> str:
    """The button label: the part of an option before its " — " hint."""
    label = str(text or "").strip()
    return label.split(_HINT_SEP, 1)[0].strip() or label


def _strip_decision(text: str) -> str:
    """Drop a `Decision:` header and its bullets, keeping the prose around it."""
    kept, skipping = [], False
    for line in (text or "").splitlines():
        if _DECISION_LINE.match(line):
            skipping = True
            continue
        if skipping:
            if not line.strip():
                skipping = False
            elif _BULLET_LINE.match(line):
                continue
            else:
                skipping = False
        kept.append(line)
    return "\n".join(kept).strip()


def problem_text(item) -> str:
    """The card's first real paragraph; the reason (Decision block stripped) when there is none.

    A paragraph of nothing but markdown headings is not prose — card bodies start with
    `## What`, and quoting that back helps nobody.
    """
    body = str(getattr(item, "body", "") or "")
    for para in re.split(r"\n\s*\n", body):
        block = para.strip()
        if not block:
            continue
        lines = [line for line in block.splitlines() if line.strip()]
        if lines and all(line.lstrip().startswith("#") for line in lines):
            continue
        return " ".join(block.split())
    return " ".join(_strip_decision(str(getattr(item, "reason", "") or "")).split())


def render_seed(item: MirrorItem) -> str:
    """The thread's opening message. Falls back to the title when the card says nothing."""
    decision = item.decision if isinstance(item.decision, dict) else {}
    question = " ".join(str(decision.get("question") or "").split())
    options = [" ".join(str(o).split()) for o in (decision.get("options") or []) if str(o).strip()]
    blocks = []
    if question:
        blocks.append(question)
    problem = problem_text(item)
    if problem:
        blocks.append(problem)
    if options:
        blocks.append("\n".join(f"{i + 1}. {option}" for i, option in enumerate(options)))
        blocks.append(SEED_INSTRUCTION)
    else:
        blocks.append(SEED_INSTRUCTION_NO_OPTIONS)
    return "\n\n".join(blocks) or str(item.title or item.task_id)


# ── the prompt notice (F7) ──────────────────────────────────────────────
# A prompt is a notice, not a decision row: the answer happens in the desktop app, and a plugin
# has no sanctioned way to deliver it (spikes t_8d886182 / t_8d886182b). The copy says so.

PROMPT_ANSWER_LINE = "Answer in the Hermes desktop. This channel is a notice, not a reply box."


def render_prompt(event) -> str:
    """The notice for one open prompt: what is asked, its choices, and where to answer it.

    ``event`` is the ping's own dict — ``kind``, ``question``, ``choices`` (+ the ids it is keyed
    on). The question appears once, bolded, and the closing line always says the answer is not in
    this channel. A free-text clarify has no choices, and then the list is left out entirely.
    """
    event = event if isinstance(event, dict) else {}
    kind = " ".join(str(event.get("kind") or "").split()) or "prompt"
    question = " ".join(str(event.get("question") or "").split())
    choices = [" ".join(str(choice).split()) for choice in (event.get("choices") or [])
               if str(choice).strip()]
    blocks = [f"Hermes is waiting for a decision — {kind}"]
    if question:
        blocks.append(f"**{question}**")
    if choices:
        blocks.append("\n".join(f"{index + 1}. {choice}" for index, choice in enumerate(choices)))
    blocks.append(PROMPT_ANSWER_LINE)
    return "\n\n".join(blocks)


def render_prompt_settled(event) -> str:
    """The notice after its prompt settled, for `<surface>_keep_resolved` owners.

    The question is not repeated: it lived on the post, not in the mapping table, and a settled
    line that guesses at it would be worse than one that says the answer is already given.
    """
    event = event if isinstance(event, dict) else {}
    kind = " ".join(str(event.get("kind") or "").split())
    head = f"Hermes is no longer waiting — {kind}" if kind else "Hermes is no longer waiting"
    return f"{head}\n\nSettled: the answer was given in the Hermes desktop."


def register_surface(surface: ChatSurface) -> ChatSurface:
    """Add (or replace) a surface. Returns it, so ``register(MySurface(...))`` reads well."""
    name = str(getattr(surface, "name", "") or "").strip()
    if not name:
        raise ValueError("a chat surface needs a non-empty name")
    for method in ("post", "update", "delete", "open_thread"):
        if not callable(getattr(surface, method, None)):
            raise ValueError(f"chat surface {name!r} has no {method}()")
    _REGISTRY[name] = surface
    return surface


def unregister_surface(name: str) -> None:
    _REGISTRY.pop(str(name or "").strip(), None)


def get_surface(name: str) -> ChatSurface | None:
    return _REGISTRY.get(str(name or "").strip())


def registered() -> list[ChatSurface]:
    return list(_REGISTRY.values())


def fire_registration_hook() -> list[str]:
    """Give other plugins their one chance to add a surface. Never raises.

    Runs off the plugin-discovery path (the mirror thread calls it), because firing a hook from
    inside ``register()`` would re-enter discovery and wait on the sweep that is loading us.
    Returns the surface names now in the registry.
    """
    global _hook_fired
    if not _hook_fired:
        _hook_fired = True
        try:
            from hermes_cli.lifecycle import invoke_hook
            invoke_hook(HOOK, register=register_surface, surfaces=_REGISTRY)
        except Exception:
            pass  # no plugin host (a bare script, the unit tests): the registry stays as built
    return sorted(_REGISTRY)
