"""Wire the chat mirror into the plugin (spec § F6) and the prompt notice (§ F7).

`register(ctx)` calls `start_mirror(ctx)`, and that is the whole switch:

* `discord_channel` empty (the default) — nothing happens here at all: no handler, no hooks, no
  thread, nothing in any channel;
* `discord_channel` set — `ctx.register_platform_handler("discord", factory)` so the gateway hands
  this plugin the live discord.py bot at connect, plus a 60 s daemon thread that reconciles the
  attention cards into the channel, plus the two prompt hooks.

F7 is a **notice**, never an answer: `on_session_prompt` posts what is being asked and says the
answer happens in the desktop; `on_session_prompt_settled` withdraws it. A plugin has no sanctioned
way to answer a gateway prompt (spikes t_8d886182 / t_8d886182b), so nothing here tries to.

Why a daemon thread and not an idle task: idle tasks have a 1 h minimum interval and only run when
the host is idle (`hermes_cli/plugins_idle_tasks.py:1-12`), and a blocked card should reach the
phone while it still matters. This is the same daemon-thread shape as `webhook.ensure_server`.

The mapping between cards and messages is sqlite (`mirror.py`), because the pane backend runs in the
dashboard process and `register()` in the gateway: they share files, not memory.

The Discord half is feature-detected, not version-gated: `register_platform_handler` and the
`on_session_prompt*` hooks are probed on the `ctx` we are handed. A Hermes without them logs one
INFO line, loses the mirror and the notices, and keeps the pane, cards, answers and page — none of
which touch Discord.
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

_ping_instance = None
_ping_lock = threading.Lock()
_prompt_hooks_registered = False
_no_platform_handler_logged = False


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


def get_prompt_ping():
    """The one PromptPing of this process, built on first use (F7's notice store)."""
    global _ping_instance
    with _ping_lock:
        if _ping_instance is None:
            from .mirror import default_prompt_ping as build_ping
            _ping_instance = build_ping()
        return _ping_instance


def notice_surfaces() -> list:
    """The registered surfaces that can hold a prompt notice (they provide `post_notice`)."""
    from . import surfaces
    return [s for s in surfaces.registered() if callable(getattr(s, "post_notice", None))]


def prompt_opened(*, session_id="", kind="", prompt_id="", params=None, **_):
    """`on_session_prompt`: post the notice for an open prompt. It reads; it never answers.

    Every field is used as the hook delivered it — the spike (t_8d886182) proved `params` arrives
    with the question and the choices intact, because the redactor only rewrites credential-shaped
    strings. The notice only says what is being asked and that the answer is elsewhere.
    """
    try:
        params = params if isinstance(params, dict) else {}
        # An `approval` prompt carries no `question`: the description (or the command) is what the
        # person has to see to know what is being asked. `vault.*` and `secret` carry their own.
        question = params.get("question") or params.get("description") or params.get("command") or ""
        get_prompt_ping().opened(notice_surfaces(), {
            "session_id": session_id, "prompt_id": prompt_id, "kind": kind,
            "question": question, "choices": params.get("choices")})
    except Exception:
        log.exception("desktop-inbox: could not post the prompt notice")


def prompt_settled(*, session_id="", kind="", prompt_id="", reason="", **_):
    """`on_session_prompt_settled`: withdraw the notice — deleted, or edited to a settled line."""
    try:
        get_prompt_ping().settled(notice_surfaces(), {
            "session_id": session_id, "prompt_id": prompt_id, "kind": kind, "reason": reason})
    except Exception:
        log.exception("desktop-inbox: could not withdraw the prompt notice")


def register_prompt_hooks(ctx) -> bool:
    """`on_session_prompt` / `on_session_prompt_settled`, once per process. Never raises.

    Each hook is registered on its own: a Hermes that has no plugin hooks, or refuses these names,
    loses that notice and logs it once — the rest of the plugin never depends on them.
    """
    global _prompt_hooks_registered
    if _prompt_hooks_registered:
        return True
    registered = 0
    register_hook = getattr(ctx, "register_hook", None)
    for hook, callback in (("on_session_prompt", prompt_opened),
                           ("on_session_prompt_settled", prompt_settled)):
        if not callable(register_hook):
            log.info("desktop-inbox: %s notices unavailable: this Hermes has no plugin hooks", hook)
            continue
        try:
            register_hook(hook, callback)
            registered += 1
        except Exception as exc:
            log.info("desktop-inbox: %s notices unavailable: this Hermes refused the hook (%s)",
                     hook, exc)
    _prompt_hooks_registered = True  # one attempt per process: a reload must not double them
    if registered:
        log.info("desktop-inbox: prompt notices are on (%s registered)", registered)
    return bool(registered)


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
    """Register the Discord handler, the prompt hooks and the thread, unless the mirror is off.

    Never raises. `discord_channel` empty means nothing is registered at all — no handler, no
    hooks, no thread — so a user who never named a channel gets no Discord behaviour from F6 or F7.

    Feature-detected: `ctx.register_platform_handler` is only called when the `ctx` we were handed
    actually has it. Without it there is no Discord surface to reconcile into, so no thread starts —
    polling the board forever for a surface that does not exist would be worse than no mirror. The
    prompt hooks are probed the same way, one by one, and the plugin works with neither.
    """
    global _mirror_thread, _no_platform_handler_logged
    try:
        from . import settings
        channel = str(settings.get("discord_channel", "") or "").strip()
        if not channel:
            return False  # off: no handler, no hooks, no thread, nothing in the channel
        register_handler = getattr(ctx, "register_platform_handler", None)
        handler_available = callable(register_handler)
        if handler_available:
            register_handler("discord", discord_factory)
        elif not _no_platform_handler_logged:
            _no_platform_handler_logged = True  # once per process, however many reloads
            log.info("Discord mirror unavailable: this Hermes has no plugin platform handler")
        # F7: prompts are event-driven — the hook fires when one opens, nothing polls.
        register_prompt_hooks(ctx)
        if not handler_available:
            return False  # no handler, no surface: the thread has nothing to mirror into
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
