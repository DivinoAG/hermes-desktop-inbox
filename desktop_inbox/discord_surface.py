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

    def post(self, item: MirrorItem) -> str:
        return self._call(self._post(item))

    def update(self, ref: MirrorRef, item: MirrorItem, resolved: bool = False) -> None:
        self._call(self._update(ref, item, resolved))

    def delete(self, ref: MirrorRef) -> bool:
        return bool(self._call(self._delete(ref)))

    def open_thread(self, ref: MirrorRef, item: MirrorItem) -> str | None:
        return self._call(self._open_thread(ref, item))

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

    async def _open_thread(self, ref: MirrorRef, item: MirrorItem) -> str | None:
        import discord
        channel = await self._ready_channel()
        if ref.thread_id:
            existing = (getattr(self.bot, "get_channel", lambda _id: None)(int(ref.thread_id))
                        or await self._fetch_quietly(int(ref.thread_id)))
            if existing is not None:
                return str(existing.id)  # pressing Open twice reuses the thread
        message = channel.get_partial_message(int(ref.message_id))
        thread = await message.create_thread(name=_thread_name(item), auto_archive_duration=1440)
        try:
            await thread.send(content=_seed(item), view=self._options_view(item),
                              allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("discord: could not seed thread %s", thread.id)
        log.info("discord: opened thread %s for %s/%s", thread.id, item.board, item.task_id)
        return str(thread.id)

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
        return self.views[1]([str(o) for o in options[:MAX_OPTIONS]])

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
        got = await asyncio.to_thread(self.mirror.handle_action, self.name, ref.board, ref.task_id,
                                      action, who, text)
        if not got.get("ok"):
            await _reply_error(interaction, f"Could not {action}: {got.get('error') or 'unknown error'}")
            return
        log.info("discord: %s %s/%s by %s", action, ref.board, ref.task_id, who)
        if action != "open":
            self.request_sync()  # the post goes away now, not at the next tick

    async def _on_message(self, message) -> None:
        import discord
        if getattr(getattr(message, "author", None), "bot", False):
            return
        channel = getattr(message, "channel", None)
        if not isinstance(channel, discord.Thread):
            return
        ref = self.mirror.ref_for(self.name, thread_id=str(getattr(channel, "id", "") or ""))
        if ref is None:
            return  # not a thread this mirror opened
        text = (getattr(message, "content", "") or "").strip()
        if not text:
            return
        who = _display_name(message.author)
        got = await asyncio.to_thread(self.mirror.handle_action, self.name, ref.board, ref.task_id,
                                      "answer", who, text)
        if not got.get("ok"):
            await channel.send(f"Could not answer: {got.get('error') or 'unknown error'}")
            return
        self.request_sync()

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
    title = item.title or item.task_id
    if resolved:
        head = f"✓ answered by {actor}" if actor else "✓ resolved"
        if item.project:
            head += f" · {item.project}"
        return _clip(f"~~{title}~~\n{head} · `{item.board}`")
    lines = [f"**{title}**"]
    meta = " · ".join(part for part in (f"`{item.board}`", item.project, item.status) if part)
    if meta:
        lines.append(meta)
    if item.reason:
        lines.append(item.reason)
    decision = item.decision or {}
    if isinstance(decision, dict) and decision.get("question"):
        lines.append(f"⚖️ {decision['question']}")
    return _clip("\n".join(lines))


def _seed(item: MirrorItem) -> str:
    lines = [f"**{item.title or item.task_id}**"]
    if item.reason:
        lines.append(item.reason)
    decision = item.decision or {}
    if isinstance(decision, dict) and decision.get("options"):
        if decision.get("question"):
            lines.append(f"⚖️ {decision['question']}")
        lines.append("\n".join(f"{i + 1}. {opt}" for i, opt in enumerate(decision["options"])))
        lines.append("_Pick an option above, or reply here in your own words._")
    else:
        lines.append("_Reply in this thread and it is filed as `ANSWER:` on the card._")
    return _clip("\n".join(lines))


def _thread_name(item: MirrorItem) -> str:
    base = f"{item.project}: {item.title}" if item.project else item.title
    return ("Thread: " + (base or item.task_id))[:100]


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
