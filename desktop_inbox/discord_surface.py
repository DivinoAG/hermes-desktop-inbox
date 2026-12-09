"""Discord: the first ChatSurface, on the bot Hermes already runs.

Wired from `register(ctx)` with `ctx.register_platform_handler("discord", factory)`: at connect the
gateway calls `factory(bot, adapter)`, which calls `attach(bot, channel, mirror)`. Nothing here is a
second bot, a second token or a new dependency — `discord.py` ships with the Discord platform.

Three rules this file keeps:

* **No `discord` import at module scope.** A user without the Discord plugin must load the Inbox
  without importing anything it does not have.
* **Sync in, async out.** `post/update/delete/open_thread` are called from the mirror's worker
  thread and hop onto the bot's loop with `run_coroutine_threadsafe`. Press handlers run on the
  loop, so they hand the action to `asyncio.to_thread` — never the other way round (that deadlock
  is why `handle_action` is never awaited directly on the loop).
* **No ephemeral on success.** A press is acknowledged with a bare `defer()` (type 6: no visible
  message) and the visible result is the feedback: the post disappears, the thread appears.
  Ephemerals are errors only.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime
from typing import Any

from . import surfaces
from .surfaces import MirrorItem, MirrorRef

log = logging.getLogger(__name__)

CALL_TIMEOUT = 30
ARCHIVE_ID = "inbox:archive"
OPEN_ID = "inbox:open"
ANSWER_PREFIX = "inbox:answer:"
MAX_OPTIONS = 5  # one action row; a sixth option would need a select menu
MAX_TEXT = 2000  # Discord's message limit
_warned_channels: set[str] = set()


class DiscordSurface:
    """One channel in the guild as a mirror surface."""

    name = "discord"

    def __init__(self, bot, channel_ref, mirror):
        self.bot = bot
        self.mirror = mirror
        self.channel_ref = str(channel_ref or "").strip().lstrip("#")
        self._channel = None
        self.views: tuple = ()  # (CardView, OptionsView), filled by attach()

    # ── sync -> asyncio ──────────────────────────────────────────────────

    def _call(self, coro, timeout: int = CALL_TIMEOUT):
        """Run a coroutine on the bot's loop from a worker thread. Never call this on the loop."""
        loop = getattr(self.bot, "loop", None)
        if loop is None or not loop.is_running():
            coro.close()
            raise RuntimeError("the Discord client is not connected")
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)

    def channel(self):
        """The configured channel, resolved from the bot's cache: an id, or the channel's name."""
        if self._channel is not None or not self.channel_ref:
            return self._channel
        found = None
        if self.channel_ref.isdigit() and callable(getattr(self.bot, "get_channel", None)):
            found = self.bot.get_channel(int(self.channel_ref))
        else:
            for guild in getattr(self.bot, "guilds", ()) or ():
                found = next((c for c in getattr(guild, "channels", ()) or ()
                              if getattr(c, "name", None) == self.channel_ref
                              and callable(getattr(c, "send", None))), None)
                if found is not None:
                    break
        if found is not None:
            self._channel = found
        elif self.channel_ref not in _warned_channels:
            _warned_channels.add(self.channel_ref)
            visible = sorted(c.name for g in getattr(self.bot, "guilds", ()) or ()
                             for c in getattr(g, "channels", ()) or () if getattr(c, "name", None))
            log.warning("discord: channel %r not found; the bot can see %s",
                        self.channel_ref, visible or "no channels")
        return found

    async def _ready_channel(self):
        channel = self.channel()
        if channel is None:
            raise RuntimeError(f"discord channel {self.channel_ref!r} not found "
                               "(check discord_channel and the bot's View Channel permission)")
        return channel

    # ── ChatSurface ──────────────────────────────────────────────────────

    def post_notice(self, text: str) -> str:
        """F7: one prompt notice — plain text, no view, no thread, nothing pressable."""
        return self._call(self._post_notice(text))

    def post(self, item: MirrorItem) -> str:
        return self._call(self._post(item))

    def update(self, ref: MirrorRef, item: MirrorItem, resolved: bool = False) -> None:
        # A prompt notice edits with the settled line; a card edits with its re-rendered post.
        if isinstance(item, str):
            self._call(self._edit_notice(ref, item))
            return
        self._call(self._update(ref, item, resolved))

    def delete(self, ref: MirrorRef) -> bool:
        return bool(self._call(self._delete(ref)))

    def open_thread(self, ref: MirrorRef, item: MirrorItem) -> str | None:
        return self._call(self._open_thread(ref, item))

    async def _post_notice(self, text: str) -> str:
        import discord
        channel = await self._ready_channel()
        message = await channel.send(content=_clip(text),
                                     allowed_mentions=discord.AllowedMentions.none())
        log.info("discord: posted a prompt notice message=%s", message.id)
        return str(message.id)

    async def _edit_notice(self, ref, text: str) -> None:
        import discord
        channel = await self._ready_channel()
        message = channel.get_partial_message(int(ref.message_id))
        try:
            await message.edit(content=_clip(text), view=None,
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            return  # already gone

    async def _post(self, item: MirrorItem) -> str:
        import discord
        channel = await self._ready_channel()
        view = self.views[0]()
        message = await channel.send(content=_render(item), view=view,
                                     allowed_mentions=discord.AllowedMentions.none())
        log.info("discord: posted %s/%s message=%s", item.board, item.task_id, message.id)
        return str(message.id)

    async def _update(self, ref: MirrorRef, item: MirrorItem, resolved: bool) -> None:
        import discord
        channel = await self._ready_channel()
        message = channel.get_partial_message(int(ref.message_id))
        if resolved:
            # Same ordering as `_delete`: the thread is archived and locked before the post is
            # touched, so the record survives whatever happens to the message.
            await self._close_thread(ref)
        try:
            # view=None removes the buttons: a resolved post must not stay clickable.
            await message.edit(content=_render(item, resolved=resolved,
                                              actor=getattr(ref, "actor", "") or ""),
                               view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            return  # already gone

    async def _delete(self, ref: MirrorRef) -> bool:
        import discord
        channel = await self._ready_channel()
        # The thread goes first — archived and locked, never deleted — because deleting only the
        # post left the thread alive as an orphan with an "original message was deleted"
        # placeholder (observed live). The archive is log-and-continue: an unarchivable thread
        # must not leave the post behind, which is the opposite of Inbox Zero.
        await self._close_thread(ref)
        message = channel.get_partial_message(int(ref.message_id))
        try:
            await message.delete()
        except discord.NotFound:
            return True
        except discord.Forbidden:
            log.warning("discord: no Manage Messages; keeping message %s as a resolved log",
                        ref.message_id)
            return False
        return True

    async def _thread(self, ref: MirrorRef) -> Any:
        """The thread channel behind a row, from the cache or a fetch. None when it has none.

        A prompt notice (`PromptRef`) has no thread at all, so it is asked with `getattr`.
        """
        if not getattr(ref, "thread_id", None):
            return None
        try:
            thread_id = int(ref.thread_id)
        except (TypeError, ValueError):
            return None
        getter = getattr(self.bot, "get_channel", None)
        found = getter(thread_id) if callable(getter) else None
        return found or await self._fetch_quietly(thread_id)

    async def _close_thread(self, ref: MirrorRef) -> None:
        """Archive and lock the thread. Never deleted: the owner keeps the log, and anyone who
        follows a link can still read it. A locked thread cannot collect replies after settle,
        so a stray message cannot reopen a closed decision.

        Best effort by design: a failure is logged and the caller carries on (the post still
        goes, so the inbox stays clear).
        """
        thread = await self._thread(ref)
        if thread is None:
            return
        try:
            await thread.edit(archived=True, locked=True)
        except Exception:
            log.warning("discord: could not archive thread %s (no Manage Threads?)",
                        ref.thread_id)

    async def _open_thread(self, ref: MirrorRef, item: MirrorItem) -> str | None:
        import discord
        channel = await self._ready_channel()
        if ref.thread_id:
            existing = await self._thread(ref)
            if existing is not None:
                return str(existing.id)  # pressing Open twice reuses the thread
        message = channel.get_partial_message(int(ref.message_id))
        thread = await message.create_thread(name=_thread_name(item), auto_archive_duration=1440)
        await self._drop_thread_notice(channel, thread)
        try:
            await thread.send(content=surfaces.render_seed(item), view=self._options_view(item),
                              allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("discord: could not seed thread %s", thread.id)
        log.info("discord: opened thread %s for %s/%s", thread.id, item.board, item.task_id)
        return str(thread.id)

    async def _drop_thread_notice(self, channel, thread) -> None:
        """Delete the `thread_created` system message Discord posts next to a new thread.

        That notice used to disappear with the thread, because settle deleted the thread.
        Settle now archives and locks instead (F6b), so nothing removes it any more and it
        stayed in the channel as `… started a thread: …` after the post was gone. Removing it
        at creation is the fix; best effort, because a missing Manage Messages must never fail
        an Open — the owner would still be left with a hung button.
        """
        import discord
        try:
            async for note in channel.history(limit=10):
                if note.type is not discord.MessageType.thread_created:
                    continue
                if getattr(note.thread, "id", None) != thread.id:
                    continue  # someone else's thread notice, including a concurrent Open
                await note.delete()
                return
        except Exception:
            log.warning("discord: could not delete the thread-created notice for thread %s "
                        "(no Manage Messages?) — leaving it in the channel", thread.id)

    async def _fetch_quietly(self, channel_id: int):
        fetch = getattr(self.bot, "fetch_channel", None)
        if not callable(fetch):
            return None
        try:
            return await fetch(channel_id)
        except Exception:
            return None

    def _options_view(self, item: MirrorItem) -> "object | None":
        decision = item.decision or {}
        options = decision.get("options") if isinstance(decision, dict) else None
        if not options:
            return None
        # Labels only: the " — hint" half of an option belongs in the seed text, not on a button.
        return self.views[1]([surfaces.option_label(o) or str(o) for o in list(options)[:MAX_OPTIONS]])

    # ── actions from Discord ─────────────────────────────────────────────

    def _ref_for(self, interaction) -> MirrorRef | None:
        message_id = str(getattr(getattr(interaction, "message", None), "id", "") or "")
        thread_id = str(getattr(interaction, "channel_id", "") or "")
        return (self.mirror.ref_for(self.name, message_id=message_id) if message_id else None) \
            or (self.mirror.ref_for(self.name, thread_id=thread_id) if thread_id else None)

    def _decode(self, custom_id: str, ref: MirrorRef) -> tuple[str | None, str]:
        if custom_id == ARCHIVE_ID:
            return "archive", ""
        if custom_id == OPEN_ID:
            return "open", ""
        if custom_id.startswith(ANSWER_PREFIX):
            try:
                index = int(custom_id[len(ANSWER_PREFIX):])
            except ValueError:
                return None, ""
            decision = (self.mirror.card(ref.board, ref.task_id) or {}).get("decision") or {}
            options = decision.get("options") if isinstance(decision, dict) else None
            if options and 0 <= index < len(options):
                return "answer", str(options[index])
        return None, ""

    async def _on_button(self, interaction, custom_id: str) -> None:
        try:
            # type 6: acknowledge without a message, so nothing lingers in the channel.
            await interaction.response.defer()
        except Exception:
            log.warning("discord: press %s could not be acknowledged (stale interaction)", custom_id)
            return
        ref = self._ref_for(interaction)
        if ref is None:
            await _reply_error(interaction, "That card is no longer in the inbox.")
            return
        action, text = self._decode(custom_id, ref)
        if action is None:
            await _reply_error(interaction, "This button does not match the card any more.")
            return
        who = _display_name(getattr(interaction, "user", None))
        if action != "open":
            # Kill the buttons before the backend call, not after: `hermes kanban` takes 20-40 s
            # here, and a live button during that window is what got pressed four times.
            await self._kill_views(interaction, ref)
        got = await asyncio.to_thread(self.mirror.handle_action, self.name, ref.board, ref.task_id,
                                      action, who, text)
        if not got.get("ok"):
            if action != "open":
                await self._restore_views(interaction, ref)  # a refused press must stay pressable
            await _reply_error(interaction, f"Could not {action}: {got.get('error') or 'unknown error'}")
            return
        log.info("discord: %s %s/%s by %s", action, ref.board, ref.task_id, who)
        if action == "open":
            return
        await self._receipt(ref, action, text, who)
        self.request_sync()  # the post goes away now, not at the next tick

    async def _kill_views(self, interaction, ref: MirrorRef) -> None:
        """Remove every button on this card's press message and post. Nothing pressable twice."""
        import discord
        channel = await self._ready_channel()
        try:
            post = channel.get_partial_message(int(ref.message_id))
        except (TypeError, ValueError):
            post = None
        for message in (getattr(interaction, "message", None), post):
            if message is None:
                continue
            try:
                await message.edit(view=None)
            except discord.NotFound:
                continue
            except Exception:
                log.warning("discord: could not remove the buttons on %s",
                            getattr(message, "id", ref.message_id))

    async def _restore_views(self, interaction, ref: MirrorRef) -> None:
        """Best effort: undo `_kill_views` when the action was refused, so the card still works."""
        import discord
        channel = await self._ready_channel()
        card = self.mirror.card(ref.board, ref.task_id)
        pressed = getattr(interaction, "message", None)
        in_thread = str(getattr(interaction, "channel_id", "")) == str(ref.thread_id or "")
        try:
            if in_thread and pressed is not None and card is not None:
                view = self._options_view(MirrorItem.from_card(card))
                if view is not None:
                    await pressed.edit(view=view)
            await channel.get_partial_message(int(ref.message_id)).edit(view=self.views[0]())
        except discord.NotFound:
            pass
        except Exception:
            log.warning("discord: could not restore the buttons for %s", ref.message_id)

    async def _receipt(self, ref: MirrorRef, action: str, text: str, who: str) -> None:
        """One visible receipt line in the thread: `✓ Yes, ship it — kemwer`.

        A real state change, not the ephemeral confirmation we banned: Discord ephemerals linger
        per user, and a press with no visible result reads as "nothing happened".
        """
        import discord
        channel = await self._ready_channel()
        choice = "Archived" if action == "archive" else " ".join(str(text or "").split())
        line = f"✓ {choice} — {who}" if who else f"✓ {choice}"
        target = await self._thread(ref)
        try:
            await (target or channel).send(content=line,
                                           allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.warning("discord: could not post the receipt for %s", ref.message_id)

    async def _on_message(self, message) -> None:
        import discord
        # Anything this bot wrote — its post, the thread seed, its receipts, its error lines —
        # is never a reply from a person. Checked before anything else, so a receipt or an error
        # line can never be answered back into the card.
        if message.author.bot:
            return
        channel = getattr(message, "channel", None)
        if not isinstance(channel, discord.Thread):
            return  # a message on the post itself is not an answer
        ref = self.mirror.ref_for(self.name, thread_id=str(getattr(channel, "id", "") or ""))
        if ref is None:
            return  # not a thread this mirror opened
        text = " ".join((getattr(message, "content", "") or "").split())
        if not text:
            # Attachment-only, or whitespace: there is nothing to read as an answer, so nothing
            # settles. Said once — silence would read as a handler that did not fire.
            await _say(channel, "Could not read an answer from that message.")
            return
        who = _display_name(message.author)
        # A reply in the thread is the answer, not a comment: the same path a button takes —
        # `ANSWER: <text>`, unblock, read-back, ✓ line, thread archived + locked, post gone. A
        # comment on a blocked card wakes nobody (the worker reads comments only once the card
        # is unblocked), so a reply that does not settle the card is noise.
        got = await asyncio.to_thread(self.mirror.handle_action, self.name, ref.board, ref.task_id,
                                      "answer", who, text)
        if not got.get("ok"):
            await _say(channel, f"Could not answer: {got.get('error') or 'unknown error'}")
            return
        log.info("discord: reply answered %s/%s by %s", ref.board, ref.task_id, who)
        await self._receipt(ref, "answer", text, who)
        self.request_sync()  # the post goes away now, not at the next tick

    def request_sync(self) -> None:
        """Apply the visible consequence immediately (a press should not wait up to a minute)."""
        threading.Thread(target=self._sync_now, name="desktop-inbox-mirror-sync", daemon=True).start()

    def _sync_now(self) -> None:
        try:
            self.mirror.sync(surfaces.registered())
        except Exception:
            log.exception("discord: mirror sync after an action failed")


# ── wiring ───────────────────────────────────────────────────────────────


def attach(bot, channel_ref, mirror) -> DiscordSurface:
    """Build the surface for this bot, register its persistent views, add the listeners.

    Called from the platform-handler factory, which the adapter invokes at the end of `connect()`
    (after READY) and again on a late plugin load. The factory is deduped per native client, so
    this runs once per live connection; a reconnect gets a fresh bot and a fresh surface.
    """
    import discord

    surface = DiscordSurface(bot, channel_ref, mirror)
    surface.views = _build_views(discord, surface)
    try:
        bot.add_view(surface.views[0]())  # Archive / Open on every card post
        bot.add_view(surface.views[1]([f"Option {i + 1}" for i in range(MAX_OPTIONS)]))
    except Exception:
        log.exception("discord: could not register the persistent views; buttons die on restart")
    bot.add_listener(surface._on_message, "on_message")
    log.info("discord: surface attached to channel %r", surface.channel_ref or "(unset)")
    return surface


def _build_views(discord, surface: DiscordSurface):
    """The two view classes. Built here because `discord` is imported inside a function."""

    class _Button(discord.ui.Button):
        async def callback(self, interaction):
            await surface._on_button(interaction, self.custom_id)

    class CardView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)
            self.add_item(_Button(label="Archive", custom_id=ARCHIVE_ID,
                                  style=discord.ButtonStyle.danger))
            self.add_item(_Button(label="Open", custom_id=OPEN_ID,
                                  style=discord.ButtonStyle.secondary))

    class OptionsView(discord.ui.View):
        def __init__(self, labels):
            super().__init__(timeout=None)
            for index, label in enumerate(list(labels or [])[:MAX_OPTIONS]):
                self.add_item(_Button(label=label[:80], custom_id=f"{ANSWER_PREFIX}{index}",
                                      style=discord.ButtonStyle.primary))

    return CardView, OptionsView


# ── rendering ────────────────────────────────────────────────────────────


def _render(item: MirrorItem, resolved: bool = False, actor: str = "") -> str:
    """The post the thread hangs from: title, meta line, the problem — and nothing twice.

    The meta line is read by a person, not by the board: board only when it is not `default`
    (the same rule the pane's rows follow), project first, then the status in plain words with
    how long it has been there — `Alacrine · waiting 3 h`. So the mutable part sits on the right.

    The question and its options live in the thread seed, so they are not echoed here; the raw
    `Decision:` block never leaves the card.
    """
    title = item.title or item.task_id
    if resolved:
        head = f"✓ answered by {actor}" if actor else "✓ resolved"
        return _clip(f"~~{title}~~\n" + " · ".join([head, *_meta_parts(item, status=False)]))
    lines = [f"**{title}**"]
    meta = " · ".join(_meta_parts(item))
    if meta:
        lines.append(meta)
    problem = surfaces.problem_text(item)
    if problem:
        lines.append(problem)
    return _clip("\n".join(lines))


# `blocked` and `triage` are the board's words; the channel says what they mean to a reader.
STATUS_WORDS = {"blocked": "waiting", "triage": "needs sorting"}


def _meta_parts(item: MirrorItem, status: bool = True) -> list[str]:
    """The meta line's parts, in reading order: board (if not `default`), project, status + age."""
    parts = []
    if item.board and item.board != "default":
        parts.append(item.board)
    if item.project:
        parts.append(item.project)
    if status and item.status:
        parts.append(_status_phrase(item))
    return parts


def _status_phrase(item: MirrorItem) -> str:
    word = STATUS_WORDS.get(item.status, str(item.status).replace("_", " "))
    age = _age(item.since)
    return f"{word} {age}" if age else word


def _age(since) -> str:
    """How long the card has been in this state: `3 h`, `12 m`, `2 d` — the pane's units, spaced."""
    stamp = surfaces.epoch_seconds(since)
    if stamp is None:
        return ""
    seconds = max(0.0, time.time() - stamp)
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{round(seconds / 60)} m"
    if seconds < 86400:
        return f"{round(seconds / 3600)} h"
    if seconds < 6 * 86400:
        return f"{round(seconds / 86400)} d"
    return datetime.fromtimestamp(stamp).strftime("%b %d").replace(" 0", " ")


def _thread_name(item: MirrorItem) -> str:
    # No prefix: Discord's own notice already says "started a thread", so `Thread: ` only stuttered.
    base = f"{item.project}: {item.title}" if item.project else item.title
    return (base or item.task_id)[:100]


def _clip(text: str) -> str:
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def _display_name(user) -> str:
    if user is None:
        return ""
    name = getattr(user, "display_name", None) or getattr(user, "name", "") or str(user)
    return str(name)[:64]


async def _reply_error(interaction, text: str) -> None:
    try:
        await interaction.followup.send(text, ephemeral=True)
    except Exception:
        log.warning("discord: could not report %r to the person who pressed", text)


async def _say(channel, text: str) -> None:
    """One short line in the thread. Best effort: a failed error line must not kill the listener."""
    import discord
    try:
        await channel.send(content=text, allowed_mentions=discord.AllowedMentions.none())
    except Exception:
        log.warning("discord: could not say %r in %s", text, getattr(channel, "id", "?"))
