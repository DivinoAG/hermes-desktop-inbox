"""Wire the chat mirror into the plugin (spec § F6).

`register(ctx)` calls `start_mirror(ctx)`, and that is the whole switch:

* `discord_channel` empty (the default) — nothing happens here at all: no handler, no thread,
  nothing in any channel;
* `discord_channel` set — `ctx.register_platform_handler("discord", factory)` so the gateway hands
  this plugin the live discord.py bot at connect, plus a 60 s daemon thread that reconciles the
  attention cards into the channel.

Why a daemon thread and not an idle task: idle tasks have a 1 h minimum interval and only run when
the host is idle (`hermes_cli/plugins_idle_tasks.py:1-12`), and a blocked card should reach the
phone while it still matters. This is the same daemon-thread shape as `webhook.ensure_server`.

The mapping between cards and messages is sqlite (`mirror.py`), because the pane backend runs in the
dashboard process and `register()` in the gateway: they share files, not memory.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

MIRROR_INTERVAL = 60  # seconds between reconciliations

_mirror_instance = None
_mirror_lock = threading.Lock()
_mirror_thread: threading.Thread | None = None


def get_mirror():
    """The one Mirror of this process, built on first use (the same one a button press uses).

    Not named `mirror`: `desktop_inbox.mirror` is this package's own module, and importing it would
    replace a same-named function in the package namespace.
    """
    global _mirror_instance
    with _mirror_lock:
        if _mirror_instance is None:
            from .mirror import default as build_mirror
            _mirror_instance = build_mirror()
        return _mirror_instance


def discord_factory(bot, adapter=None):
    """`ctx.register_platform_handler("discord", ...)` factory: called at connect with the live bot.

    Stays a plain function (the adapter calls it synchronously from async `connect()`), and every
    `discord` import lives inside it — a user without the Discord plugin never imports it, and the
    factory is simply never called when the platform is off.
    """
    try:
        import discord  # noqa: F401  the platform plugin's own dependency
        from . import discord_surface, settings, surfaces
    except Exception as exc:
        log.info("desktop-inbox: Discord is not available here (%s); the mirror stays off", exc)
        return
    channel = str(settings.get("discord_channel", "") or "").strip()
    if not channel:
        return
    try:
        surfaces.register_surface(discord_surface.attach(bot, channel, get_mirror()))
    except Exception:
        log.exception("desktop-inbox: could not attach the Discord surface")


def loop() -> None:
    """Reconcile every registered surface, once a minute, forever."""
    from . import surfaces
    # Let other plugins add a surface — once, at start. In its own thread: firing a plugin hook
    # waits on plugin discovery, and a slow sweep must not delay the first reconciliation.
    threading.Thread(target=surfaces.fire_registration_hook, name="desktop-inbox-surfaces",
                     daemon=True).start()
    while True:
        try:
            counts = get_mirror().sync(surfaces.registered())
            if any(counts.values()):
                log.info("desktop-inbox mirror: %s", counts)
        except Exception:
            log.exception("desktop-inbox: mirror tick failed")
        time.sleep(MIRROR_INTERVAL)


def start_mirror(ctx) -> bool:
    """Register the Discord handler and start the thread, unless the mirror is off. Never raises."""
    global _mirror_thread
    try:
        from . import settings
        channel = str(settings.get("discord_channel", "") or "").strip()
        if not channel:
            return False  # off: no handler, no thread, nothing in the channel
        ctx.register_platform_handler("discord", discord_factory)
        if _mirror_thread is not None and _mirror_thread.is_alive():
            return True  # a second register() (reload) must not double the loop
        _mirror_thread = threading.Thread(target=loop, name="desktop-inbox-mirror", daemon=True)
        _mirror_thread.start()
        log.info("desktop-inbox: mirroring attention cards into Discord channel %r every %ss",
                 channel, MIRROR_INTERVAL)
        return True
    except Exception:
        log.exception("desktop-inbox: could not start the chat mirror")
        return False
