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

Actions (archive / open / answer) are *not* part of the surface contract: they arrive from the
platform's own callbacks, which call ``Mirror.handle_action(...)``. The surface only renders and
stores; the mirror owns what an action means.
"""
from __future__ import annotations

from dataclasses import dataclass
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
        )

    @property
    def key(self) -> tuple[str, str]:
        return (self.board, self.task_id)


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
