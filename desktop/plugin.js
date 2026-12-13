/**
 * Inbox for Hermes Desktop.
 * Items are Hermes-started Desktop conversations in the inbox folder (a Desktop project), filed by
 * `hermes desktop-inbox new` from cron jobs, scripts or the webhook. Data and actions come from this
 * package's backend (/api/plugins/desktop-inbox, dashboard/plugin_api.py). Done = archived by the user.
 *
 * The pane is a triage queue: every row says what it needs (the item's ask line), actions are
 * optimistic with an Undo toast, and the keyboard works it top to bottom
 * (j/k move, Enter open, e done, s snooze, z undo).
 *
 * Two surfaces, one model. Classic (status bar + right dock) keeps the pane: the status-bar chip is
 * a count and a toggle, and the ⌘K command "Open Inbox" / mod+alt+i reach it with the status bar
 * hidden. The Hermes 1.0 redesign (no status bar, no right-pane strip) gets a full page at
 * /desktop-inbox plus a rail row, and keeps the pane as the second door. Merging the two is a
 * deliberate state of this branch, not a design: see UP-1.
 */
import {
  cn,
  Codicon,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
  haptic,
  host,
  Kbd,
  KEYBINDS_AREA,
  MessageTextContent,
  PALETTE_AREA,
  Popover,
  PopoverContent,
  PopoverTrigger,
  queryClient,
  ROUTES_AREA,
  ScrollArea,
  SIDEBAR_NAV_AREA,
  Tip,
  useQuery,
  writeClipboardText
} from '@hermes/plugin-sdk'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'desktop-inbox'
const PANE_ID = `${ID}:pane`
const POLL_MS = 60_000
const KEY = [ID, 'items']
const UNDO_MS = 5_000
const LEAVE_MS = 200

// Older desktops have no paneVisibility; the chip then trusts its own registration.
const hasPaneVisibility = typeof host.paneVisibility === 'function'

// Built-in types; the backend sends the merged list (built-in plus the `types` setting) as ui.types.
const BUILTIN_TYPES = {
  read: { label: 'Read', icon: 'book' },
  answer: { label: 'Answer', icon: 'comment' },
  decide: { label: 'Decide', icon: 'git-merge' },
  do: { label: 'Do', icon: 'checklist' }
}
let TYPES = BUILTIN_TYPES
// The redesign draws icons from a pixel set; 'law' has no pixel twin and renders as a thin slash.
const ICON_ALIAS = { law: 'git-merge' }
const withIcons = types => Object.fromEntries(Object.entries(types).map(([k, t]) => [k, { ...t, icon: ICON_ALIAS[t.icon] || t.icon }]))

let pluginCtx = null

const rest = (path, opts) => pluginCtx.rest(path, opts)
async function fetchItems(all) {
  const startedAt = Date.now()
  const data = await rest(`/items?all=${all ? 1 : 0}`)
  settlePendingCards(data?.cards, startedAt)
  return data
}
const refresh = () => queryClient.invalidateQueries({ queryKey: [ID] })
const openChat = id => id && host.openSession(id, { intent: 'tab' })
// A card with no chat has one destination: the board itself. There is no per-card deep link in
// the kanban plugin (no query or path parameter), so *Open in board* lands on the board.
const openBoard = () => host.navigate('/kanban')
const tap = () => haptic('tap')

// Hermes 1.0 redesign (<html data-shell="portal">): no status bar and no right pane strip by
// default, so the Inbox gets a page and a rail button there. Classic keeps the pane and the chip.
const PAGE_PATH = '/desktop-inbox'
const isPortal = () => typeof document !== 'undefined' && document.documentElement.dataset.shell === 'portal'
// Where "show me the inbox" lands, per shell: the page in the redesign, the pane in classic. Classic
// goes through openPane() and not `revealPane` alone: the chip hides the pane by DISPOSING its
// contribution, and revealing an unregistered pane is a no-op — the notification's Show would die.
const showInbox = () => {
  if (isPortal()) host.navigate(PAGE_PATH)
  else openPane()
  requestAnimationFrame(() => document.querySelector('.ibx-pane')?.focus())
}

function useItems(all = false) {
  return useQuery({ queryKey: [...KEY, all], queryFn: () => fetchItems(all), refetchInterval: POLL_MS, staleTime: 10_000 })
}

// Live chats parked on a clarify / approval (the amber sidebar dot). Answering happens in THAT chat:
// a pending prompt can only be resolved there, so the pane links to it instead of copying it.
function useWaiting() {
  return useQuery({
    queryKey: [ID, 'waiting'],
    queryFn: async () => {
      const res = await host.request('session.active_list', {})
      return (res?.sessions || []).filter(s => s.status === 'waiting')
    },
    refetchInterval: 15_000,
    staleTime: 5_000
  })
}

// ── formatting ───────────────────────────────────────────────────────────

// Seconds since the epoch, or an ISO string (cron writes those).
const secs = ts => (typeof ts === 'string' ? Date.parse(ts) / 1000 : ts)

function ago(value) {
  const ts = secs(value)
  if (!ts || Number.isNaN(ts)) return ''
  const s = Math.max(0, Date.now() / 1000 - ts)
  if (s < 60) return 'now'
  if (s < 3600) return `${Math.round(s / 60)}m`
  if (s < 86400) return `${Math.round(s / 3600)}h`
  if (s < 6 * 86400) return `${Math.round(s / 86400)}d`
  return new Date(ts * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' })
}

const hhmm = d => d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })

// "15:40" today, "Wed 09:00" this week, "Nov 18" later.
function at(tsOrDate) {
  const d = tsOrDate instanceof Date ? tsOrDate : new Date(tsOrDate * 1000)
  const now = new Date()
  if (d.toDateString() === now.toDateString()) return hhmm(d)
  if (d - now < 6 * 86400_000) return `${d.toLocaleDateString([], { weekday: 'short' })} ${hhmm(d)}`
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

// "📖 Morning brief · Nov 10 #2" -> "Morning brief". The type has its own icon and the row its own time.
function cleanTitle(title) {
  let t = String(title || '').trim()
  const sp = t.indexOf(' ')
  if (sp > 0 && !/[\p{L}\p{N}]/u.test(t.slice(0, sp))) t = t.slice(sp + 1)
  return t.replace(/ · [A-Z][a-z]{2} \d{1,2}( #\d+)?$/, '') || 'Untitled'
}

// Snooze hours from the morning_hour / evening_hour settings (sent by the backend as ui.*_hour).
let HOURS = { morning: 9, evening: 20 }

// Cards under a header per project, from the group_by_project setting (sent as ui.group_by_project).
let GROUP_BY_PROJECT = true

// Mirrors core.parse_when, but the pane sends the exact timestamp so the shown time is the stored one.
function snoozeOptions(now = new Date()) {
  const { morning, evening } = HOURS
  const day = (plus, hour) => {
    const d = new Date(now)
    d.setDate(d.getDate() + plus)
    d.setHours(hour, 0, 0, 0)
    return d
  }
  const opts = [{ label: 'Later today', at: new Date(+now + 3 * 3600_000) }]
  if (now.getHours() < evening - 2) opts.push({ label: 'This evening', at: day(0, evening) })
  opts.push({ label: 'Tomorrow morning', at: day(1, morning) })
  const monday = day(1, morning)
  monday.setDate(monday.getDate() + ((7 - ((monday.getDay() + 6) % 7)) % 7 || 7))
  opts.push({ label: 'Next week', at: monday })
  return opts
}

// ── server calls + optimistic cache ──────────────────────────────────────

async function post(path, body) {
  let res
  try {
    res = await rest(path, { method: 'POST', body })
  } catch (e) {
    res = { ok: false, error: e?.message }
  }
  if (!res?.ok) host.notify({ kind: 'error', message: `Inbox: ${res?.error || 'request failed'}` })
  refresh()
  return res
}

// Optimistic writes cancel any poll in flight first, or its older answer would undo them.
function patchItem(id, patch) {
  queryClient.cancelQueries({ queryKey: KEY })
  queryClient.setQueriesData({ queryKey: KEY }, d =>
    d?.items ? { ...d, items: d.items.map(i => (i.id === id ? { ...i, ...patch } : i)) } : d
  )
}

// Undo: a refetch may already have dropped the item from the cache, so put the snapshot back.
function restoreItem(item, patch) {
  queryClient.cancelQueries({ queryKey: KEY })
  queryClient.setQueriesData({ queryKey: KEY }, d => {
    if (!d?.items) return d
    const has = d.items.some(i => i.id === item.id)
    return { ...d, items: has ? d.items.map(i => (i.id === item.id ? { ...item, ...patch } : i)) : [...d.items, { ...item, ...patch }] }
  })
}

// Cards have no un-archive, so archiving waits out the undo window before it reaches the server.
// Module scope: a pending archive survives the pane re-rendering or closing.
//
// The filter outlives the call that removes the card. It lifts only when a fetch that started
// after the archive reached the server comes back without the card — or when the poll window runs
// out, or the call fails. Dropping it when the call returned (as before) let any render landing
// before the confirming refetch repaint the row, header included: opening "Done" did exactly that
// for one frame.
const pendingCards = new Map() // key -> { timer, sentAt }
const cardKey = c => `${c.board}:${c.id}`

function dropPendingCard(key) {
  const entry = pendingCards.get(key)
  if (!entry) return
  clearTimeout(entry.timer)
  pendingCards.delete(key)
}

// Every fetched card list passes through here with the time its fetch started, so a card the user
// removed stays hidden until the server's own answer agrees it is gone. A list from a fetch that
// began before the archive was even sent still carries the card and settles nothing.
function settlePendingCards(cards, startedAt) {
  if (!Array.isArray(cards)) return
  const live = new Set(cards.map(cardKey))
  for (const [key, entry] of pendingCards) {
    if (entry.sentAt != null && startedAt >= entry.sentAt && !live.has(key)) dropPendingCard(key)
  }
}

// ── undo toast (one at a time) ───────────────────────────────────────────

let toast = null
const toastSubs = new Set()
const setToast = t => {
  toast = t
  toastSubs.forEach(f => f())
}
const useToast = () =>
  useSyncExternalStore(
    f => (toastSubs.add(f), () => toastSubs.delete(f)),
    () => toast
  )

function showUndo(message, undo, key) {
  const t = { id: Math.random(), message, undo, key }
  clearTimeout(showUndo.timer)
  showUndo.timer = setTimeout(() => toast?.id === t.id && setToast(null), UNDO_MS)
  setToast(t)
}

// Returns the restored row's key (or null) so the pane can select it again.
function runUndo() {
  const t = toast
  if (!t?.undo) return null
  setToast(null)
  tap()
  t.undo()
  return t.key ?? ''
}

// ── actions (shared by clicks and keys) ──────────────────────────────────

function makeActions(leave) {
  return {
    done(item) {
      tap()
      leave(item.id, () => patchItem(item.id, { done: true, unread: false }))
      post('/done', { id: item.id })
      showUndo(`Done · ${cleanTitle(item.title)}`, () => {
        restoreItem(item, { done: false })
        post('/reopen', { id: item.id })
      }, item.id)
    },
    snooze(item, opt) {
      tap()
      const wake = Math.round(+opt.at / 1000)
      leave(item.id, () => patchItem(item.id, { wake_at: wake }))
      post('/snooze', { id: item.id, when: String(wake) })
      showUndo(`Snoozed until ${at(opt.at)}`, () => {
        restoreItem(item, { wake_at: null })
        post('/wake', { id: item.id })
      }, item.id)
    },
    wake(item) {
      tap()
      const was = item.wake_at
      leave(item.id, () => patchItem(item.id, { wake_at: null }))
      post('/wake', { id: item.id })
      showUndo(`Back in the inbox · ${cleanTitle(item.title)}`, () => {
        restoreItem(item, { wake_at: was })
        post('/snooze', { id: item.id, when: String(was) })
      })
    },
    reopen(item) {
      tap()
      leave(item.id, () => patchItem(item.id, { done: false }))
      post('/reopen', { id: item.id })
      showUndo(`Back in the inbox · ${cleanTitle(item.title)}`, () => {
        restoreItem(item, { done: true })
        post('/done', { id: item.id })
      })
    },
    archiveCard(card) {
      tap()
      const key = cardKey(card)
      leave(key, () => {
        // Entry set before the render that ends the leave animation, so the row never reappears
        // between the local hide and the server confirming it.
        const entry = { sentAt: null, timer: null }
        entry.timer = setTimeout(() => {
          entry.sentAt = Date.now()
          // A poll later the card still being listed means it never left the board: stop hiding it.
          entry.timer = setTimeout(() => dropPendingCard(key), POLL_MS)
          post('/archive-card', { id: card.id, board: card.board }).then(res => {
            if (!res?.ok) dropPendingCard(key)
          })
        }, UNDO_MS - LEAVE_MS)
        pendingCards.set(key, entry)
        refresh()
      })
      showUndo(`Card archived · ${card.title}`, () => {
        dropPendingCard(key)
        refresh()
      }, key)
    }
  }
}

// ── pieces ───────────────────────────────────────────────────────────────

function IconButton({ label, icon, onClick, tone, ...rest }) {
  return jsx(Tip, {
    label,
    children: jsx('button', {
      type: 'button',
      'aria-label': label,
      className: 'ibx-btn',
      'data-tone': tone,
      tabIndex: -1,
      onClick: e => {
        e.stopPropagation()
        onClick?.(e)
      },
      ...rest,
      children: jsx(Codicon, { name: icon })
    })
  })
}

function SnoozeMenu({ item, open, onOpenChange, onPick, onClosed, label }) {
  const opts = open ? snoozeOptions() : []
  return jsxs(DropdownMenu, {
    open,
    onOpenChange,
    modal: false,
    children: [
      jsx(DropdownMenuTrigger, {
        asChild: true,
        children: jsx('button', {
          type: 'button',
          'aria-label': 'Snooze',
          title: 'Snooze (s)',
          className: label ? 'ibx-pbtn' : 'ibx-btn',
          'data-open': open || undefined,
          tabIndex: -1,
          onClick: e => e.stopPropagation(),
          children: label ? [jsx(Codicon, { name: 'clock' }, 'i'), 'Snooze', jsx(Kbd, { children: 's' }, 'k')] : jsx(Codicon, { name: 'clock' })
        })
      }),
      jsx(DropdownMenuContent, {
        align: 'end',
        sideOffset: 4,
        className: 'ibx-menu',
        onClick: e => e.stopPropagation(),
        // Hand focus back to the row (not the trigger), so the keyboard flow continues.
        onCloseAutoFocus: e => {
          e.preventDefault()
          onClosed?.()
        },
        onKeyDown: e => {
          const o = opts[Number(e.key) - 1]
          if (o) {
            e.preventDefault()
            onOpenChange(false)
            onPick(item, o)
          }
        },
        children: [
          jsx('div', { className: 'ibx-menu-label', children: 'Snooze until' }, 'label'),
          ...opts.map((o, i) =>
            jsxs(
              DropdownMenuItem,
              {
                className: 'ibx-menu-item',
                onSelect: () => onPick(item, o),
                children: [
                  jsx('span', { className: 'ibx-menu-key', children: i + 1 }),
                  jsx('span', { className: 'flex-1', children: o.label }),
                  jsx('span', { className: 'ibx-mono ibx-dim', children: at(o.at) })
                ]
              },
              o.label
            )
          )
        ]
      })
    ]
  })
}

function Row({ rowKey, icon, iconTone, iconTip, title, sub, time, unread, muted, busy, actions, onOpen, onClick, haspopup, expanded, nav, i }) {
  const selected = nav.sel === rowKey
  return jsx('div', {
    className: 'ibx-collapse',
    'data-leaving': nav.leaving.has(rowKey) || undefined,
    style: { '--i': Math.min(i ?? 0, 12) },
    children: jsx('div', {
      children: jsxs('div', {
        role: 'button',
        tabIndex: selected ? 0 : -1,
        'data-row': rowKey,
        'data-selected': selected || undefined,
        'data-unread': unread || undefined,
        'data-muted': muted || undefined,
        'aria-busy': busy || undefined,
        // Radix puts these on the trigger of an open row; a closed card row advertises the same
        // thing, so the popover does not exist for a screen reader only while it is open.
        'aria-haspopup': haspopup ? 'dialog' : undefined,
        'aria-expanded': haspopup ? !!expanded : undefined,
        className: cn('ibx-row', nav.entering && 'ibx-enter'),
        onClick: () => {
          nav.select(rowKey)
          // A row may have a click that is not "open": a card row's click is its popover.
          const go = onClick || onOpen
          go?.()
        },
        onFocus: () => nav.select(rowKey, false),
        children: [
          jsx(Tip, {
            label: iconTip,
            children: jsx('span', { className: 'ibx-icon', 'data-tone': iconTone, children: jsx(Codicon, { name: busy ? 'loading' : icon, spinning: busy }) })
          }),
          jsxs('div', {
            className: 'ibx-main',
            children: [
              jsxs('div', {
                className: 'ibx-line',
                children: [
                  jsx('span', { className: 'ibx-title', children: title }),
                  jsxs('span', {
                    className: 'ibx-meta',
                    children: [unread && jsx('span', { className: 'ibx-dot' }), jsx('span', { className: 'ibx-mono', children: time })]
                  }),
                  actions && jsx('span', { className: 'ibx-actions', children: actions })
                ]
              }),
              sub && jsx('div', { className: 'ibx-sub', children: sub })
            ]
          })
        ]
      })
    })
  })
}

function ItemRow({ item, nav, act, i }) {
  const t = TYPES[item.type] || TYPES.read
  const snoozed = !!item.wake_at && !item.done
  const actions = item.done
    ? jsx(IconButton, { label: 'Put back in the inbox', icon: 'discard', onClick: () => act.reopen(item) })
    : snoozed
      ? jsx(IconButton, { label: 'Wake now', icon: 'bell', onClick: () => act.wake(item) })
      : [
          jsx(SnoozeMenu, { item, open: nav.snoozeFor === item.id, onOpenChange: o => nav.setSnoozeFor(o ? item.id : null), onPick: act.snooze, onClosed: () => nav.select(item.id) }, 's'),
          jsx(IconButton, { label: item.type === 'read' ? 'Mark read (e)' : 'Mark done (e)', icon: 'check', tone: 'ok', onClick: () => act.done(item) }, 'd')
        ]
  return jsx(Row, {
    rowKey: item.id,
    i,
    icon: t.icon,
    iconTip: `${t.label}${item.source ? ` · from ${item.source}` : ''}`,
    title: cleanTitle(item.title),
    sub: item.ask || (item.unread ? `${t.label} item` : 'You replied'),
    time: snoozed ? `back ${at(item.wake_at)}` : ago(item.started_at),
    unread: item.unread && !snoozed,
    muted: item.done || snoozed,
    actions,
    onOpen: () => openChat(item.id),
    nav
  })
}

function WaitingRow({ s, nav, i }) {
  return jsx(Row, {
    rowKey: `w:${s.id}`,
    i,
    icon: 'comment-discussion',
    iconTone: 'warn',
    iconTip: 'A chat is waiting for your answer',
    title: s.title || 'Untitled chat',
    sub: s.preview || 'Waiting for your answer',
    time: ago(s.last_active),
    unread: true,
    onOpen: () => openChat(s.session_key || s.id),
    nav
  })
}

// Clicking a card opens a details popover, not the chat: a single click gets the details, Enter (or
// the popover's *Open chat*) opens the conversation, so the keyboard path never pays for a popover it
// did not ask for. The popover is a Radix popover portaled out of the 300 px column, so it escapes
// the dock and stays inside the window on the last row of a long list.
// A card with no chat has no conversation to open: the popover shows *Open in board* instead, and
// Enter keeps going to the board as it did before the popover existed.
//
// There is ONE popover for the queue, mounted by the pane and anchored to the open row (see
// CardDetailPanel). A popover per row gave every row its own dismissable layer: clicking row B
// dismissed row A's layer, mounted B's inside the same click, and then A's close — deferred by
// Radix's focus scope — landed outside B's new layer and dismissed that one too. One click, and a
// panel that flashed open and shut.
function CardRow({ card, nav, act, i, open, onOpenChange }) {
  const kind = card.block_kind ? card.block_kind.replace('_', ' ') : 'blocked'
  const what = card.status === 'triage' ? 'Triage' : kind[0].toUpperCase() + kind.slice(1)
  const board = card.board && card.board !== 'default' && jsx('span', { className: 'ibx-tag', children: card.board }, 'board')
  const key = cardKey(card)
  // The one "open" this card has: its chat, or the board when there is none.
  const openCard = () => (card.chat_id ? openChat(card.chat_id) : openBoard())
  const anchor = jsxs('div', {
    className: 'ibx-detail-anchor',
    children: [
      // The popover's anchor is a point stretched over the row (`inset: 0`), so Radix measures the
      // row's own box and the panel lands where it always did. It is a sibling of the row, not a
      // wrapper: opening the popover must never re-mount the row, or the caret it just got is lost.
      // It takes no pointer events — the row below owns the click.
      open &&
        jsx(PopoverTrigger, {
          asChild: true,
          children: jsx('span', { className: 'ibx-detail-anchor-point', 'aria-hidden': true })
        }, 'anchor'),
      jsx(Row, {
        rowKey: key,
        i,
        icon: 'project',
        iconTone: 'warn',
        iconTip: `Kanban card · ${card.board} · ${card.id}`,
        title: card.title,
        sub: [board, `${what}${card.reason ? ` · ${card.reason}` : ''}`],
        time: ago(card.since),
        actions: jsx(IconButton, { label: 'Archive card (e)', icon: 'archive', onClick: () => act.archiveCard(card) }),
        // The row selects the card and opens the popover on it; a second click on the row that owns
        // the open popover closes it.
        onClick: () => onOpenChange(open ? null : key),
        onOpen: openCard,
        haspopup: true,
        expanded: open,
        nav
      }, 'row')
    ].filter(Boolean)
  })
  // The open row IS the popover's anchor. The SDK exports no PopoverAnchor, but Popover's trigger
  // places its own popper anchor when the popover has no custom one — so the row that owns the
  // popover carries it, and the other rows are plain rows with no layer to dismiss.
  return anchor
}

// The one popover's body: whatever card is selected. Keyed by the card, so the answer box and the
// lazily fetched card detail belong to the card on screen and never carry over to the next one.
function CardDetailPanel({ card, onClose, focusRow }) {
  // The popover's action mirrors the row: *Open chat* with a conversation, *Open in board* without.
  const openAction = card.chat_id
    ? { icon: 'comment-discussion', label: 'Open chat', run: () => { onClose(); openChat(card.chat_id) } }
    : { icon: 'project', label: 'Open in board', run: () => { onClose(); openBoard() } }
  return jsx(PopoverContent, {
    className: 'ibx-detail',
    'data-ibx-detail': '',
    'aria-label': card.title,
    side: 'left', // the pane is a right dock: the panel opens over the app, never off-screen
    align: 'start',
    sideOffset: 8,
    collisionPadding: 8, // Radix flips/shifts, so the last row of a long list still fits
    // A press on a card row is a switch, not a dismissal: that row's click moves the popover to it.
    // Closing the layer here would unmount it mid-interaction, and the close-focus Radix defers
    // then lands outside the reopened layer and shuts it — one click, a panel that flashes. Only
    // card rows count: a press anywhere else (an inbox row, the app behind the dock) still closes.
    onInteractOutside: e => {
      if (e.detail.originalEvent.target?.closest?.('.ibx-detail-anchor')) e.preventDefault()
    },
    onCloseAutoFocus: e => {
      e.preventDefault() // not the anchor: back to the row, where j/k/e live
      focusRow()
    },
    // An answer closes the popover; the refetch that follows is what removes the row. `CardDetail`
    // is keyed by the card, so the answer box and the fetched detail reset with the card while the
    // panel — and its layer — stay mounted across a switch.
    children: jsx(CardDetail, { card, openAction, onAnswered: onClose }, cardKey(card))
  })
}

const KB = 1024
function bytes(n) {
  n = Number(n) || 0
  if (n < KB) return `${n} B`
  if (n < KB * KB) return `${Math.round(n / KB)} KB`
  return `${(n / (KB * KB)).toFixed(1)} MB`
}

// What the popover shows. A board over core's detail cap sends rows without body/comments, so the
// first open fetches that one card (`GET /card/<board>/<id>`) behind a small loading line; a failed
// read or a failed *Open folder* reports itself inline instead of leaving a blank panel.
//
// The answer block is the point of the pane: a card whose block reason (or body) carries a
// `Decision:` block gets a button per option, and every card gets the free-text line. Answering
// writes `ANSWER: <text>` and unblocks on the backend; `ok` there means the read-back left
// `blocked`, so a success closes the popover and the next fetch drops the row. Nothing is removed
// locally: the row leaves when the server stops listing it.
const DECISION_BUTTONS = 4

// Two options or it is not a choice: never a block titled Decision with one button under it.
const asDecision = value =>
  value && Array.isArray(value.options) && value.options.length >= 2 ? value : null

// "Ship it — needs a migration first" is a label and its hint. A button carries the label only,
// and the hint stays reachable on hover, so a long hint cannot turn the answer row into a wall.
const decisionLabel = option => {
  const text = String(option || '')
  const at = text.indexOf(' — ')
  return at < 0
    ? { label: text, hint: '' }
    : { label: text.slice(0, at).trim(), hint: text.slice(at + 3).trim() }
}

function CardDetail({ card, openAction, onAnswered }) {
  const [detail, setDetail] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [answerText, setAnswerText] = useState('')
  const [answerError, setAnswerError] = useState('')
  const [answering, setAnswering] = useState(false)
  const [more, setMore] = useState(false)
  const lazy = !card.body && !(card.comments || []).length

  useEffect(() => {
    if (!lazy) return
    let live = true
    setLoading(true)
    rest(`/card/${encodeURIComponent(card.board)}/${encodeURIComponent(card.id)}`)
      .then(res => {
        if (!live) return
        if (res?.ok) setDetail(res)
        else setError(res?.error || 'Could not load this card')
      })
      .catch(e => live && setError(e?.message || 'Could not load this card'))
      .finally(() => live && setLoading(false))
    return () => {
      live = false
    }
  }, [])

  const shown = detail || card
  const body = shown.body || ''
  const comments = shown.comments || []
  const attachments = shown.attachments || []
  const md = text => jsx(MessageTextContent, { text, isRunning: false, previewOnly: true, disableArtifacts: true })

  const copyId = () =>
    writeClipboardText(card.id)
      .then(() => host.notify({ kind: 'info', message: `Copied ${card.id}` }))
      .catch(e => setError(e?.message || 'Could not copy the id'))

  const reveal = async () => {
    setError('')
    const res = await rest('/reveal', { method: 'POST', body: { path: shown.workspace_path } })
      .catch(e => ({ ok: false, error: e?.message }))
    if (!res?.ok) setError(res?.error || 'Could not open that folder')
  }

  const decision = asDecision(card.decision) || asDecision(detail && detail.decision)
  const choices = decision ? decision.options : []
  const buttons = choices.slice(0, DECISION_BUTTONS)
  const extra = choices.slice(DECISION_BUTTONS)

  // One write path for a clicked option and for typed text. The controls lock while it runs, a
  // success closes the popover (the confirm fetch supplies the row's absence), a failure stays
  // visible above the input with everything enabled again.
  const answer = async value => {
    const text = String(value || '').trim()
    if (!text || answering) return
    setAnswering(true)
    setAnswerError('')
    const res = await rest(`/card/${encodeURIComponent(card.board)}/${encodeURIComponent(card.id)}/answer`, {
      method: 'POST',
      body: { text }
    }).catch(e => ({ ok: false, error: e?.message }))
    if (res?.ok) {
      tap()
      refresh()
      onAnswered?.()
      return
    }
    setAnswering(false)
    setAnswerError(res?.error || 'Could not answer this card')
  }

  // 1-4 answer with the keyboard while the popover holds focus; the caret in the input wins, and
  // Esc is left to Radix, which closes the popover without answering.
  const onAnswerKey = e => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return
    if (e.target?.closest?.('input, textarea, [contenteditable=true]')) return
    const n = Number(e.key)
    if (!Number.isInteger(n) || n < 1 || n > buttons.length) return
    e.preventDefault()
    answer(buttons[n - 1])
  }

  const choice = (option, k, withKey = true) =>
    jsxs('button', {
      type: 'button',
      className: 'ibx-detail-choice',
      disabled: answering,
      onClick: () => answer(option),
      children: [
        // Only the first four carry a number: that is the keyboard range, and a key badge on the
        // rest would promise a shortcut that answers nothing.
        withKey ? jsx('span', { className: 'ibx-detail-key', children: String(k + 1) }) : null,
        jsx('span', { className: 'ibx-detail-choice-text', children: option })
      ].filter(Boolean)
    }, `c${k}`)

  const action = (key, icon, label, onClick) =>
    jsx('button', { type: 'button', className: 'ibx-detail-action', onClick, children: [jsx(Codicon, { name: icon }), label] }, key)

  return jsxs('div', {
    className: 'ibx-detail-in',
    onKeyDown: onAnswerKey, // digits answer while the popover holds focus
    children: [
      jsxs('div', {
        className: 'ibx-detail-head',
        children: [
          jsx('span', { className: 'ibx-detail-title', children: card.title }),
          jsx('span', { className: 'ibx-mono ibx-dim', children: `${card.board} · ${card.id}` })
        ]
      }),
      loading && jsx('div', { className: 'ibx-detail-note', children: 'Loading card…' }),
      error && jsx('div', { className: 'ibx-detail-note', 'data-tone': 'err', children: error }),
      !loading && !body && !error && jsx('div', { className: 'ibx-detail-note', children: 'No body on this card.' }),
      body && jsx('div', { className: 'ibx-detail-body', children: md(body) }),
      comments.length > 0 &&
        jsxs('div', {
          className: 'ibx-detail-block',
          children: [
            jsx('div', { className: 'ibx-detail-label', children: comments.length === 1 ? 'Last comment' : `Last ${comments.length} comments` }),
            ...comments.map((c, k) =>
              jsxs('div', {
                className: 'ibx-detail-comment',
                children: [
                  jsxs('div', {
                    className: 'ibx-detail-who',
                    children: [
                      jsx('span', { children: c.author || 'someone' }),
                      jsx('span', { className: 'ibx-mono ibx-dim', children: ago(c.created_at) })
                    ]
                  }),
                  jsx('div', { className: 'ibx-detail-text', children: md(c.body || '') })
                ]
              }, k)
            )
          ]
        }),
      attachments.length > 0 &&
        jsxs('div', {
          className: 'ibx-detail-block',
          children: [
            jsx('div', { className: 'ibx-detail-label', children: attachments.length === 1 ? 'Attachment' : 'Attachments' }),
            ...attachments.map(a =>
              jsxs('div', {
                className: 'ibx-detail-file',
                children: [
                  jsx(Codicon, { name: 'file' }),
                  jsx('span', { className: 'ibx-detail-name', children: a.filename }),
                  jsx('span', { className: 'ibx-mono ibx-dim', children: bytes(a.size) })
                ]
              }, a.id)
            )
          ]
        }),
      jsxs('div', {
        className: 'ibx-detail-block ibx-detail-answer-block',
        children: [
          // A block only when there is a real choice: the question and its options.
          choices.length > 0 &&
            jsxs('div', {
              className: 'ibx-detail-decision',
              children: [
                jsx('div', { className: 'ibx-detail-label', children: 'Decision' }),
                jsx('div', { className: 'ibx-detail-question', children: decision.question }),
                jsx('div', { className: 'ibx-detail-choices', children: buttons.map(choice) }),
                extra.length > 0 &&
                  jsx('button', {
                    type: 'button',
                    className: 'ibx-detail-more',
                    'aria-expanded': more,
                    onClick: () => setMore(v => !v),
                    children: more ? 'Fewer options' : `More (${extra.length})`
                  }),
                more &&
                  jsx('div', { className: 'ibx-detail-choices', children: extra.map((o, k) => choice(o, k + DECISION_BUTTONS, false)) })
              ]
            }),
          answerError && jsx('div', { className: 'ibx-detail-note', 'data-tone': 'err', children: answerError }),
          // Always there: a card with no options is answered by typing, and so is one with options.
          jsxs('form', {
            className: 'ibx-detail-answer',
            onSubmit: e => {
              e.preventDefault()
              answer(answerText)
            },
            children: [
              jsx('input', {
                type: 'text',
                className: 'ibx-detail-input',
                value: answerText,
                disabled: answering,
                placeholder: choices.length > 0 ? 'Or type an answer…' : 'Answer this card…',
                'aria-label': 'Answer',
                onChange: e => setAnswerText(e.target.value)
              }),
              jsx('button', {
                type: 'submit',
                className: 'ibx-detail-send',
                disabled: answering || !answerText.trim(),
                children: answering ? 'Sending…' : 'Answer'
              })
            ]
          })
        ]
      }),
      jsxs('div', {
        className: 'ibx-detail-actions',
        children: [
          // The card's one "open": its chat, or the board when it has no conversation.
          openAction && action('open', openAction.icon, openAction.label, openAction.run),
          // Only when the folder is still there: the backend answers `workspace_exists`, the
          // renderer has no filesystem of its own.
          shown.workspace_exists && action('folder', 'folder-opened', 'Open folder', reveal),
          action('copy', 'copy', 'Copy id', copyId)
        ].filter(Boolean)
      })
    ]
  })
}

// Group cards by project name: a group exists only while it has a card, groups are ordered by
// their newest card, and Unassigned (no project) is always last.
const UNASSIGNED = 'Unassigned'

function cardGroups(cards) {
  const by = new Map()
  for (const card of cards) {
    const name = card.project || UNASSIGNED
    let g = by.get(name)
    if (!g) by.set(name, (g = { name, cards: [], since: 0 }))
    g.cards.push(card)
    g.since = Math.max(g.since, card.since || 0)
  }
  return [...by.values()].sort((a, b) => (a.name === UNASSIGNED) - (b.name === UNASSIGNED) || b.since - a.since)
}

// `group_by_project` on the page, by the pane's own rules — literally the same `cardGroups`: a
// header only where cards exist, groups newest card first with `Unassigned` last, and a single
// group keeps today's flat list. Rows that are not cards (a waiting chat, a failed job) cannot sit
// under a project header, so they stay in the one "Needs you" block above the cards instead of
// trailing the last project, where they would read as belonging to it.
function groupQueue(shown) {
  if (!GROUP_BY_PROJECT) return shown
  const cardRows = shown.filter(e => e.card)
  const groups = cardRows.length ? cardGroups(cardRows.map(e => e.card)) : []
  if (groups.length < 2) return shown
  const byKey = new Map(cardRows.map(e => [e.key, e]))
  const first = shown.findIndex(e => e.card)
  const last = shown.length - 1 - [...shown].reverse().findIndex(e => e.card)
  const trailing = shown.slice(last + 1)
  return [
    ...shown.slice(0, first),
    ...trailing.filter(e => e.filter === 'needs'),
    ...groups.flatMap(g =>
      g.cards.map(c => ({ ...byKey.get(cardKey(c)), group: g.name, groupCount: g.cards.length }))
    ),
    ...trailing.filter(e => e.filter !== 'needs')
  ]
}

// A project header inside "Needs you": the name, the count, and its rows folded or not. It is a
// row like any other for the keyboard, so j/k walks it and Enter folds it.
function CardGroupHeader({ name, count, open, onToggle, nav, rowKey }) {
  const selected = nav.sel === rowKey
  return jsx('button', {
    type: 'button',
    'data-row': rowKey,
    'data-selected': selected || undefined,
    tabIndex: selected ? 0 : -1,
    className: 'ibx-group-head ibx-section-toggle',
    'aria-expanded': open,
    onClick: () => {
      tap()
      onToggle()
    },
    onFocus: () => nav.select(rowKey, false),
    children: [
      jsx(Codicon, { name: 'chevron-right', className: 'ibx-caret' }),
      jsx('span', { className: 'ibx-group-name', children: name }),
      jsx('span', { className: 'ibx-mono ibx-count', children: count })
    ]
  })
}

// Click: file (or reuse) a "✅ Fix <job>" Do item and open it. Filing runs one short Hermes
// turn, so it takes a few seconds; the row shows that it is working.
function FailedRow({ job, nav, i }) {
  const [busy, setBusy] = useState(false)
  const open = async () => {
    if (busy) return
    tap()
    setBusy(true)
    const res = await post('/file-failure', { name: job.name }).finally(() => setBusy(false))
    if (res?.ok && res.id) openChat(res.id)
  }
  return jsx(Row, {
    rowKey: `f:${job.id}`,
    i,
    icon: 'warning',
    iconTone: 'err',
    iconTip: 'A cron job failed. Open to get it fixed',
    title: busy ? `Opening a fix for ${job.name}…` : `${job.name} failed`,
    sub: job.error || job.status,
    time: ago(job.at),
    busy,
    onOpen: open,
    nav
  })
}

function Section({ title, count, collapsible, open, onToggle, tools, children }) {
  return jsxs('section', {
    className: 'ibx-section',
    children: [
      jsxs('div', {
        className: 'ibx-section-bar',
        children: [
      collapsible
        ? jsxs('button', {
            type: 'button',
            className: 'ibx-section-head ibx-section-toggle',
            'aria-expanded': open,
            onClick: () => {
              tap()
              onToggle()
            },
            children: [
              jsx(Codicon, { name: 'chevron-right', className: 'ibx-caret' }),
              jsx('span', { children: title }),
              count != null && jsx('span', { className: 'ibx-mono ibx-count', children: count })
            ]
          })
        : jsxs('div', {
            className: 'ibx-section-head',
            children: [jsx('span', { children: title }), count != null && jsx('span', { className: 'ibx-mono ibx-count', children: count })]
          }),
          tools
        ]
      }),
      (!collapsible || open) && children
    ]
  })
}

function InboxZero({ celebrate, ui }) {
  return jsxs('div', {
    className: 'ibx-zero',
    'data-celebrate': celebrate || undefined,
    children: [
      jsxs('svg', {
        viewBox: '0 0 48 48',
        className: 'ibx-zero-mark',
        'aria-hidden': true,
        children: [
          jsx('circle', { cx: 24, cy: 24, r: 21, className: 'ibx-zero-ring' }),
          jsx('path', { d: 'M15 24.5l6.2 6.2L33.5 18', className: 'ibx-zero-check' })
        ]
      }),
      jsx('div', { className: 'ibx-zero-title', children: ui?.empty_title || 'Inbox zero' }),
      ui?.empty_message !== '' && jsx('div', { className: 'ibx-zero-line', children: ui?.empty_message || 'Nothing needs you.' })
    ]
  })
}

function UndoToast({ onUndo }) {
  const t = useToast()
  if (!t) return null
  return jsxs('div', {
    className: 'ibx-toast',
    role: 'status',
    children: [
      jsx('span', { className: 'ibx-toast-msg', children: t.message }),
      t.undo &&
        jsxs('button', {
          type: 'button',
          className: 'ibx-toast-undo',
          onClick: onUndo,
          children: ['Undo', jsx('span', { className: 'ibx-mono ibx-dim', children: 'z' })]
        }),
      jsx('span', { className: 'ibx-toast-bar', style: { animationDuration: `${UNDO_MS}ms` } }, t.id)
    ]
  })
}


// ── open tasks (a plain checklist at the top) ────────────────────────────
//
// Ad-hoc tasks typed into the pane. + in the header opens a task, Enter at the end of a task
// opens a new one under it, the checkbox turns the task into glitter and checks it
// off. Hermes adds and checks off tasks with `hermes desktop-inbox task ...`; a task that Hermes
// checks off glitters away on the next poll too.

const TASKS_KEY = [ID, 'tasks']
const GLITTER_MS = 900
const GLITTER_COLORS = ['#D0A215', '#DA702C', '#879A39', '#3AA99F', '#4385BE', '#8B7EC8', '#CE5D97', 'var(--ui-accent)']
const newTaskId = () => Array.from(crypto.getRandomValues(new Uint8Array(4)), b => b.toString(16).padStart(2, '0')).join('')

// Writes still on their way to the server. Every fetch lays them over the answer, so a poll that
// lands between a keystroke and its write never drops or reverts a row you are typing in.
const pendingTasks = { adds: new Map(), gone: new Set(), edits: new Map() }

async function fetchTasks() {
  const res = await rest('/tasks', { method: 'POST', body: { op: 'list' } })
  if (!res?.tasks) return res
  const list = res.tasks.filter(t => !pendingTasks.gone.has(t.id)).map(t => (pendingTasks.edits.has(t.id) ? { ...t, text: pendingTasks.edits.get(t.id) } : t))
  for (const [id, { task, after }] of pendingTasks.adds) {
    if (list.some(t => t.id === id) || pendingTasks.gone.has(id)) continue
    const i = after ? list.findIndex(t => t.id === after) : -1
    list.splice(i < 0 ? list.length : i + 1, 0, { ...task, text: pendingTasks.edits.get(id) ?? task.text })
  }
  return { ...res, tasks: list }
}

let taskWrites = 0
async function taskCall(body, mark) {
  taskWrites++
  let res
  try {
    res = await rest('/tasks', { method: 'POST', body })
  } catch (e) {
    res = { ok: false, error: e?.message }
  } finally {
    mark?.()
    taskWrites--
  }
  if (!res?.ok) host.notify({ kind: 'error', message: `Tasks: ${res?.error || 'request failed'}` })
  if (!taskWrites) queryClient.invalidateQueries({ queryKey: TASKS_KEY })
  return res
}

function useTasks() {
  return useQuery({
    queryKey: TASKS_KEY,
    queryFn: fetchTasks,
    refetchInterval: 15_000,
    staleTime: 5_000
  })
}

// Optimistic change to the cached list; cancel a poll in flight first so it cannot undo this.
function patchTasks(fn) {
  queryClient.cancelQueries({ queryKey: TASKS_KEY })
  queryClient.setQueryData(TASKS_KEY, d => (d?.tasks ? { ...d, tasks: fn(d.tasks) } : d))
}

// A row typed a moment ago may still be on its way to the server: wait for its add first.
async function afterAdd(id, run) {
  for (let i = 0; i < 100 && pendingTasks.adds.has(id); i++) await new Promise(r => setTimeout(r, 50))
  return run()
}

// Ids the pane itself removed, so the poll diff does not glitter them a second time.
const goneLocally = new Set()

function Glitter() {
  const bits = useRef(null)
  bits.current ??= Array.from({ length: 34 }, (_, k) => {
    const a = Math.random() * Math.PI * 2
    const r = 14 + Math.random() * 30
    return {
      k,
      style: {
        left: `${4 + Math.random() * 88}%`,
        top: `${20 + Math.random() * 60}%`,
        '--dx': `${Math.cos(a) * r}px`,
        '--dy': `${Math.sin(a) * r - 10}px`,
        '--s': (0.5 + Math.random() * 0.9).toFixed(2),
        '--c': GLITTER_COLORS[k % GLITTER_COLORS.length],
        animationDelay: `${Math.round(Math.random() * 160)}ms`
      },
      star: k % 4 === 0
    }
  })
  return jsx('span', {
    className: 'ibx-glitter',
    'aria-hidden': true,
    children: bits.current.map(b => jsx('i', { className: b.star ? 'ibx-star' : undefined, style: b.style }, b.k))
  })
}

function TaskRow({ task, glitter, onCheck, onEnter, onRemoveEmpty, onSave, onMove, onPasteLines, register }) {
  const [text, setText] = useState(task.text)
  const focused = useRef(false)
  const ref = useRef(null)
  useEffect(() => {
    if (!focused.current) setText(task.text)
  }, [task.text])
  useEffect(() => register(task.id, ref.current), [task.id])
  const save = () => text.trim() !== task.text && onSave(task, text.trim())

  return jsx('div', {
    className: 'ibx-collapse',
    'data-leaving': glitter === 'leave' || undefined,
    children: jsx('div', {
      children: jsxs('div', {
        className: 'ibx-task',
        'data-glitter': glitter ? '' : undefined,
        children: [
          jsx('button', {
            type: 'button',
            role: 'checkbox',
            'aria-checked': !!glitter,
            'aria-label': 'Check off',
            className: 'ibx-check',
            tabIndex: -1,
            disabled: !!glitter || !text.trim(),
            onMouseDown: e => e.preventDefault(), // keep the caret where it is
            onClick: () => {
              save()
              onCheck(task, text.trim())
            },
            children: jsx('svg', { viewBox: '0 0 16 16', 'aria-hidden': true, children: jsx('path', { d: 'M4 8.4l2.6 2.6L12 5.6' }) })
          }),
          jsxs('span', {
            className: 'ibx-task-body',
            children: [
              jsx('textarea', {
                ref,
                rows: 1,
                value: text,
                maxLength: 500,
                spellCheck: false,
                className: 'ibx-task-text',
                readOnly: !!glitter,
                onFocus: () => (focused.current = true),
                onBlur: () => {
                  focused.current = false
                  if (!text.trim()) onRemoveEmpty(task, false)
                  else save()
                },
                onChange: e => setText(e.target.value.replace(/\s*\n\s*/g, ' ')),
                onPaste: e => {
                  const lines = e.clipboardData.getData('text').split(/\r?\n/).map(l => l.trim()).filter(Boolean)
                  if (lines.length < 2) return
                  e.preventDefault()
                  const first = (text + lines[0]).trim()
                  setText(first)
                  onSave(task, first)
                  onPasteLines(task, lines.slice(1))
                },
                onKeyDown: e => {
                  if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault()
                    if (!text.trim()) return
                    save()
                    onEnter(task)
                  } else if (e.key === 'Backspace' && !text) {
                    e.preventDefault()
                    onRemoveEmpty(task, true)
                  } else if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
                    e.preventDefault()
                    onMove(task, e.key === 'ArrowUp' ? -1 : 1)
                  } else if (e.key === 'Escape') {
                    e.currentTarget.blur()
                  }
                }
              }),
              glitter && jsx(Glitter, {})
            ]
          })
        ]
      })
    })
  })
}

function TasksSection({ emptyState = false } = {}) {
  const q = useTasks()
  const tasks = (q.data?.tasks || []).filter(t => !t.done)
  const [glitter, setGlitter] = useState(() => new Map()) // id -> 'on' | 'leave'
  const [vanishing, setVanishing] = useState([]) // tasks Hermes checked off: [{task, index}]
  const inputs = useRef(new Map())
  const register = useCallback((id, el) => {
    if (el) inputs.current.set(id, el)
    return () => inputs.current.delete(id)
  }, [])

  // A row added a moment ago registers its input after the next paint: try for a few frames.
  const focusTask = (id, atEnd = true, tries = 12) =>
    requestAnimationFrame(() => {
      const el = inputs.current.get(id)
      if (!el) return tries > 0 && focusTask(id, atEnd, tries - 1)
      el.focus({ preventScroll: true })
      if (atEnd) el.setSelectionRange(el.value.length, el.value.length)
      el.scrollIntoView({ block: 'nearest' })
    })

  // Glitter tasks that left the list on a poll (Hermes checked them off from a chat).
  const prev = useRef(null)
  useEffect(() => {
    if (!q.data?.tasks) return
    const now = new Set(tasks.map(t => t.id))
    const before = prev.current
    prev.current = tasks
    if (!before) return
    const gone = before
      .map((t, index) => ({ task: t, index }))
      .filter(x => !now.has(x.task.id) && !goneLocally.has(x.task.id) && x.task.text)
    gone.forEach(x => goneLocally.add(x.task.id))
    if (!gone.length) return
    setVanishing(v => [...v, ...gone])
    const ids = gone.map(x => x.task.id)
    setGlitter(m => new Map([...m, ...ids.map(id => [id, 'on'])]))
    setTimeout(() => setGlitter(m => new Map([...m, ...ids.map(id => [id, 'leave'])])), GLITTER_MS)
    setTimeout(() => {
      setVanishing(v => v.filter(x => !ids.includes(x.task.id)))
      setGlitter(m => new Map([...m].filter(([k]) => !ids.includes(k))))
    }, GLITTER_MS + LEAVE_MS)
  }, [q.dataUpdatedAt])

  const shown = [...tasks]
  for (const v of vanishing) if (!shown.some(t => t.id === v.task.id)) shown.splice(Math.min(v.index, shown.length), 0, v.task)

  const insertAfter = (afterId, texts) => {
    const fresh = texts.map(text => ({ id: newTaskId(), text, done: false, created: Date.now() / 1000, done_at: null }))
    patchTasks(list => {
      const i = afterId ? list.findIndex(t => t.id === afterId) : -1
      const at = i < 0 ? list.length : i + 1
      return [...list.slice(0, at), ...fresh, ...list.slice(at)]
    })
    // One after another, so the server keeps the order.
    let after = afterId
    for (const t of fresh) {
      pendingTasks.adds.set(t.id, { task: t, after })
      after = t.id
    }
    ;(async () => {
      for (const t of fresh) {
        const { after } = pendingTasks.adds.get(t.id)
        await taskCall({ op: 'add', text: pendingTasks.edits.get(t.id) ?? t.text, after: after || undefined, new_id: t.id }, () => pendingTasks.adds.delete(t.id))
      }
    })()
    return fresh
  }

  const handlers = {
    register,
    onSave: (task, text) => {
      patchTasks(list => list.map(t => (t.id === task.id ? { ...t, text } : t)))
      pendingTasks.edits.set(task.id, text)
      afterAdd(task.id, () => taskCall({ op: 'edit', id: task.id, text }, () => pendingTasks.edits.get(task.id) === text && pendingTasks.edits.delete(task.id)))
    },
    onEnter: task => {
      const [t] = insertAfter(task.id, [''])
      focusTask(t.id)
    },
    onPasteLines: (task, lines) => {
      const fresh = insertAfter(task.id, lines)
      focusTask(fresh[fresh.length - 1].id)
    },
    onMove: (task, d) => {
      const i = tasks.findIndex(t => t.id === task.id)
      const next = tasks[i + d]
      if (next) focusTask(next.id)
    },
    onRemoveEmpty: (task, focusPrev) => {
      const i = tasks.findIndex(t => t.id === task.id)
      goneLocally.add(task.id)
      patchTasks(list => list.filter(t => t.id !== task.id))
      pendingTasks.gone.add(task.id)
      afterAdd(task.id, () => taskCall({ op: 'delete', id: task.id }, () => pendingTasks.gone.delete(task.id)))
      if (focusPrev) (tasks[i - 1] || tasks[i + 1]) && focusTask((tasks[i - 1] || tasks[i + 1]).id)
    },
    onCheck: (task, text) => {
      tap()
      haptic('success')
      goneLocally.add(task.id)
      const index = tasks.findIndex(t => t.id === task.id)
      setGlitter(m => new Map(m).set(task.id, 'on'))
      setTimeout(() => setGlitter(m => new Map(m).set(task.id, 'leave')), GLITTER_MS)
      setTimeout(() => {
        patchTasks(list => list.filter(t => t.id !== task.id))
        setGlitter(m => {
          const n = new Map(m)
          n.delete(task.id)
          return n
        })
        pendingTasks.gone.add(task.id)
        const done = afterAdd(task.id, () => taskCall({ op: 'done', id: task.id }, () => pendingTasks.gone.delete(task.id)))
        showUndo(`Done · ${text || task.text}`, async () => {
          goneLocally.delete(task.id)
          patchTasks(list => (list.some(t => t.id === task.id) ? list : [...list.slice(0, index), { ...task, text: text || task.text }, ...list.slice(index)]))
          await done
          taskCall({ op: 'reopen', id: task.id })
        })
      }, GLITTER_MS + LEAVE_MS)
    }
  }
  // +: open a blank task at the end (or go to the blank one that is already there).
  const openNew = () => {
    tap()
    const last = tasks[tasks.length - 1]
    // Read the row's field, not the cache: a row being typed in saves only on Enter or blur.
    const blank = last && !(inputs.current.get(last.id)?.value ?? last.text).trim()
    focusTask(blank ? last.id : insertAfter(last?.id ?? null, [''])[0].id)
  }

  const count = tasks.filter(t => t.text && !glitter.has(t.id)).length
  return jsxs(Section, {
    title: 'Open Tasks',
    count: count || null,
    tools: q.isSuccess && jsx('span', { className: 'ibx-tools', children: jsx(IconButton, { label: 'New task', icon: 'add', onClick: openNew, onMouseDown: e => e.preventDefault() }) }),
    children: [
      q.data?.ok === false && jsx('div', { className: 'ibx-note', children: `Tasks: ${q.data.error}` }),
      ...shown.map(t => jsx(TaskRow, { task: t, glitter: glitter.get(t.id), ...handlers }, t.id)),
      // The page's tasks card has room for an empty state; the classic pane stays compact.
      emptyState && q.isSuccess && !shown.length &&
        jsxs('button', {
          type: 'button',
          className: 'ibx-well',
          onClick: openNew,
          onMouseDown: e => e.preventDefault(),
          children: [jsx('span', { children: 'No open tasks.' }), jsx('span', { className: 'ibx-well-line', children: 'The well is still.' })]
        }, 'well')
    ]
  })
}

// ── the pane ─────────────────────────────────────────────────────────────

// The footer follows the selected row and advertises only the keys that row has. Snooze is an
// inbox-item action: a card row opens and archives, a project header folds. Offering `s` there was
// a hint for a silent no-op, which reads as a broken pane.
const HINTS = {
  default: ['j k move', ' · ', '↵ open', ' · ', 'e done', ' · ', 's snooze', ' · ', 'z undo'],
  // A card has a details popover of its own: Space shows it, Enter opens the chat when the card has
  // one and the kanban board when it has none.
  card: ['j k move', ' · ', 'space details', ' · ', '↵ open', ' · ', 'e archive', ' · ', 'z undo'],
  group: ['↵ fold']
}

function InboxPane() {
  const [showDone, setShowDone] = useState(false)
  const [showSnoozed, setShowSnoozed] = useState(false)
  const [sel, setSel] = useState(null)
  const [snoozeFor, setSnoozeFor] = useState(null)
  const [detail, setDetail] = useState(null) // cardKey whose details popover is open
  const [leaving, setLeaving] = useState(() => new Set())
  const [entering, setEntering] = useState(true)
  const [celebrate, setCelebrate] = useState(false)
  const [foldedGroups, setFoldedGroups] = useState(() => new Set())
  const rootRef = useRef(null)

  const q = useItems(showDone)
  if (q.data?.ui?.types) TYPES = withIcons({ ...BUILTIN_TYPES, ...q.data.ui.types })
  if (Number.isInteger(q.data?.ui?.morning_hour) && Number.isInteger(q.data?.ui?.evening_hour)) {
    HOURS = { morning: q.data.ui.morning_hour, evening: q.data.ui.evening_hour }
  }
  if (typeof q.data?.ui?.group_by_project === 'boolean') GROUP_BY_PROJECT = q.data.ui.group_by_project
  const waitingQ = useWaiting()
  const all = q.data?.items || []
  const byNew = (a, b) => (b.unread - a.unread) || (b.started_at || 0) - (a.started_at || 0)
  const open = all.filter(i => !i.done && !i.wake_at).sort(byNew)
  const snoozed = all.filter(i => i.wake_at && !i.done).sort((a, b) => a.wake_at - b.wake_at)
  const done = all.filter(i => i.done).sort((a, b) => (b.started_at || 0) - (a.started_at || 0))
  const failed = q.data?.failed_jobs || []
  const waiting = waitingQ.data || []
  const cards = (q.data?.cards || []).filter(c => !pendingCards.has(cardKey(c)))
  // Groups only when there is more than one: a single project (the common case) keeps the flat
  // list, and a group exists only while it has a card, so no project ever shows an empty header.
  const groups = GROUP_BY_PROJECT && cards.length ? cardGroups(cards) : []
  const grouped = groups.length > 1
  const toggleGroup = name =>
    setFoldedGroups(s => {
      const next = new Set(s)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  const hook = q.data?.webhook
  const attention = waiting.length + cards.length + failed.length
  const zero = q.isSuccess && q.data?.ok !== false && !open.length && !attention

  // Stagger only the first paint; later rows still fade in on their own mount.
  useEffect(() => {
    if (!q.isSuccess) return
    const t = setTimeout(() => setEntering(false), 700)
    return () => clearTimeout(t)
  }, [q.isSuccess])

  // The reward plays only when the user empties the inbox, not when they open an empty one.
  const prevOpen = useRef(null)
  useEffect(() => {
    if (!q.isSuccess) return
    const n = open.length + attention
    if (prevOpen.current > 0 && n === 0) setCelebrate(true)
    if (n > 0) setCelebrate(false)
    prevOpen.current = n
  }, [q.isSuccess, open.length, attention])

  const actedAt = useRef(0)
  const leave = useCallback((key, apply) => {
    actedAt.current = Date.now()
    setLeaving(s => new Set(s).add(key))
    setTimeout(() => {
      apply()
      setLeaving(s => {
        const n = new Set(s)
        n.delete(key)
        return n
      })
    }, LEAVE_MS)
  }, [])
  const act = useRef(null)
  act.current ??= makeActions(leave)

  // Flat order for the keyboard: what blocks you, then the inbox, then folded sections if open.
  // `kind` is what the footer and the key handlers read: a row may only offer the keys it has.
  // `detail` marks the rows with a details popover (Space).
  const cardRow = c => ({
    key: cardKey(c),
    kind: 'card',
    detail: true,
    // Enter opens the chat when the card has one; a chatless card goes to the board, as it did
    // before the popover existed. Space and a click always open the popover.
    open: c.chat_id ? () => openChat(c.chat_id) : openBoard,
    done: () => act.current.archiveCard(c)
  })
  const order = [
    ...waiting.map(s => ({ key: `w:${s.id}`, kind: 'waiting', open: () => openChat(s.session_key || s.id) })),
    ...(grouped
      ? groups.flatMap(g => [
          { key: `g:${g.name}`, kind: 'group', click: true },
          ...(foldedGroups.has(g.name) ? [] : g.cards.map(cardRow))
        ])
      : cards.map(cardRow)),
    ...failed.map(j => ({ key: `f:${j.id}`, kind: 'failed', click: true })),
    ...open.map(i => ({ key: i.id, kind: 'item', open: () => openChat(i.id), done: () => act.current.done(i), snooze: () => setSnoozeFor(i.id) })),
    ...(showSnoozed ? snoozed.map(i => ({ key: i.id, kind: 'item', open: () => openChat(i.id), done: () => act.current.wake(i) })) : []),
    ...(showDone ? done.map(i => ({ key: i.id, kind: 'item', open: () => openChat(i.id), done: () => act.current.reopen(i) })) : [])
  ].filter(r => !leaving.has(r.key))

  // An open popover belongs to a row that is still here; a row that left (archived) takes it with it.
  const detailKey = detail && order.some(r => r.key === detail) ? detail : null

  const focusRow = key => {
    const el = rootRef.current?.querySelector(`[data-row="${CSS.escape(key)}"]`)
    el?.focus({ preventScroll: true })
    el?.scrollIntoView({ block: 'nearest' })
  }

  // Keep a valid selection when rows leave: move to the row that took its place.
  const selIndex = order.findIndex(r => r.key === sel)
  const lastIndex = useRef(0)
  if (selIndex >= 0) lastIndex.current = selIndex
  // A removed row takes focus with it (document.activeElement falls back to body). Follow with
  // the next row only then; if the user is typing elsewhere, never steal focus.
  const hadFocus = useRef(false)
  useEffect(() => {
    if (sel && selIndex < 0 && order.length && !leaving.has(sel)) {
      const next = order[Math.min(lastIndex.current, order.length - 1)].key
      setSel(next)
      const lost = !document.activeElement || document.activeElement === document.body
      // Only right after a pane action: a row vanishing on a background poll never grabs focus.
      if (hadFocus.current && lost && Date.now() - actedAt.current < 1500) requestAnimationFrame(() => focusRow(next))
    }
  })

  const nav = {
    sel,
    select: (key, focus = true) => {
      setSel(key)
      if (focus) requestAnimationFrame(() => focusRow(key))
    },
    leaving,
    entering,
    snoozeFor,
    setSnoozeFor
  }

  const undo = () => {
    const key = runUndo()
    if (key) requestAnimationFrame(() => nav.select(key))
    return key
  }

  const onKeyDown = e => {
    if (e.target.closest?.('input, textarea, [contenteditable=true]')) return
    // An open details popover owns the keyboard: Radix closes it on Esc and hands focus back to the
    // row, and j/k must not move the list out from under it.
    if (detailKey) return
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) {
      if ((e.metaKey || e.ctrlKey) && e.key === 'z' && undo() != null) e.preventDefault()
      return
    }
    const i = order.findIndex(r => r.key === sel)
    const row = order[i]
    const move = d => {
      if (!order.length) return
      const n = order[i < 0 ? (d > 0 ? 0 : order.length - 1) : (i + d + order.length) % order.length]
      nav.select(n.key)
    }
    const k = e.key
    const openRow = r =>
      r.click
        ? rootRef.current?.querySelector(`[data-row="${CSS.escape(r.key)}"]`)?.click()
        : r.open?.()
    // A project header folds and nothing else. It is selected like any other row, so the guard
    // sits on the row kind, not on which methods a header row happens to carry: Enter toggles it,
    // and the action keys stop here so no handler downstream can act on a header.
    const header = row?.kind === 'group'
    if (k === 'j' || k === 'ArrowDown') move(1)
    else if (k === 'k' || k === 'ArrowUp') move(-1)
    else if (header && k === 'Enter') openRow(row)
    else if (header && (k === 'o' || k === 'e' || k === 's' || k === ' ')) {
      e.preventDefault()
      return
    } else if (k === ' ' && row?.detail) setDetail(row.key)
    else if ((k === 'Enter' || k === 'o') && row) openRow(row)
    else if (k === 'e' && row?.done) row.done()
    else if (k === 's' && row?.snooze) row.snooze()
    else if (k === 'z') undo()
    else if (k === 'Escape') rootRef.current?.focus()
    else return
    e.preventDefault()
  }

  // The tab already says "Inbox 8", so there is no header: refresh rides on the first section bar.
  const first = attention > 0 ? 'needs' : open.length > 0 ? 'inbox' : snoozed.length > 0 ? 'snoozed' : 'done'
  const tools = name =>
    name === first &&
    jsx('span', {
      className: 'ibx-tools',
      children: jsx(IconButton, {
        label: 'Refresh',
        icon: 'refresh',
        'data-spin': q.isFetching || undefined,
        onClick: () => {
          tap()
          refresh()
        }
      })
    })
  let n = 0
  const cardEl = c => jsx(CardRow, { card: c, nav, act: act.current, i: n++, open: detailKey === cardKey(c), onOpenChange: setDetail }, cardKey(c))
  // The card the one popover shows, and the seam where its layer lives: the popover is mounted by
  // the pane, not by a row, so selecting another card swaps the anchor and the body under a single
  // dismissable layer instead of closing one layer and mounting the next.
  const detailCard = detailKey ? cards.find(c => cardKey(c) === detailKey) : null

  return jsxs('div', {
    ref: rootRef,
    className: 'ibx-pane',
    tabIndex: -1,
    onKeyDown,
    // While the pane holds focus, Desktop's type-to-focus must not send j/k/e/s/z to the
    // composer. Desktop stands down while a [data-overlay-surface] element exists.
    onFocus: () => {
      hadFocus.current = true
      rootRef.current?.setAttribute('data-overlay-surface', '')
    },
    onBlur: e => {
      // Focus inside the details popover is still the pane's: it is portaled out of the column.
      if (rootRef.current?.contains(e.relatedTarget) || e.relatedTarget?.closest?.('[data-ibx-detail]')) return
      rootRef.current?.removeAttribute('data-overlay-surface')
      if (e.relatedTarget) hadFocus.current = false
    },
    children: [
      jsxs(Popover, {
        // One popover for the queue. `open` is the selection, so a row switch moves the panel
        // rather than closing one popover and opening the next.
        open: !!detailCard,
        onOpenChange: o => {
          if (!o) setDetail(null)
        },
        children: [
          jsx(ScrollArea, {
            className: 'min-h-0 flex-1',
            children: jsxs('div', {
              className: 'ibx-list',
              children: [
                jsx(TasksSection, {}, 'tasks'),
                q.isPending && jsx('div', { className: 'ibx-skeleton', children: [0, 1, 2].map(k => jsx('div', {}, k)) }),
                q.data?.ok === false && jsx('div', { className: 'ibx-note', children: `Backend error: ${q.data.error}` }),
                q.isError && !q.data && jsx('div', { className: 'ibx-note', children: 'Inbox backend unreachable. Is desktop-inbox enabled (hermes plugins enable desktop-inbox)?' }),
                hook && hook.enabled && hook.ok === false &&
                  jsx(Tip, { label: hook.error || 'The webhook listener could not start', children: jsx('div', { className: 'ibx-note', children: `Webhook listener down (port ${hook.port ?? '?'})` }) }),
                attention > 0 &&
                  jsxs(Section, {
                    title: 'Needs you',
                    count: attention,
                    tools: tools('needs'),
                    children: [
                      ...waiting.map(s => jsx(WaitingRow, { s, nav, i: n++ }, `w:${s.id}`)),
                      ...(grouped
                        ? groups.flatMap(g => [
                            jsx(CardGroupHeader, {
                              key: `g:${g.name}`,
                              rowKey: `g:${g.name}`,
                              name: g.name,
                              count: g.cards.length,
                              open: !foldedGroups.has(g.name),
                              onToggle: () => toggleGroup(g.name),
                              nav
                            }),
                            ...(foldedGroups.has(g.name) ? [] : g.cards.map(cardEl))
                          ])
                        : cards.map(cardEl)),
                      ...failed.map(j => jsx(FailedRow, { job: j, nav, i: n++ }, `f:${j.id}`))
                    ]
                  }),
                open.length > 0 &&
                  jsx(Section, { title: 'Inbox', count: open.length, tools: tools('inbox'), children: open.map(i => jsx(ItemRow, { item: i, nav, act: act.current, i: n++ }, i.id)) }),
                zero && jsx(InboxZero, { celebrate, ui: q.data?.ui }),
                snoozed.length > 0 &&
                  jsx(Section, {
                    title: 'Snoozed',
                    count: snoozed.length,
                    tools: tools('snoozed'),
                    collapsible: true,
                    open: showSnoozed,
                    onToggle: () => setShowSnoozed(v => !v),
                    children: snoozed.map(i => jsx(ItemRow, { item: i, nav, act: act.current }, i.id))
                  }),
                q.isSuccess &&
                  jsx(Section, {
                    title: 'Done',
                    count: showDone ? done.length : null,
                    tools: tools('done'),
                    collapsible: true,
                    open: showDone,
                    onToggle: () => setShowDone(v => !v),
                    children: showDone && done.length === 0 && !q.isFetching
                      ? jsx('div', { className: 'ibx-note', children: `Nothing closed in the last ${q.data?.ui?.done_days ?? 7} days.` })
                      : done.map(i => jsx(ItemRow, { item: i, nav, act: act.current }, i.id))
                  })
              ]
            })
          }),
          detailCard &&
            jsx(CardDetailPanel, {
              card: detailCard,
              onClose: () => setDetail(null),
              focusRow: () => focusRow(nav.sel)
            })
        ]
      }, 'popover'),
      jsxs('footer', {
        className: 'ibx-keys ibx-mono',
        children: HINTS[order[selIndex]?.kind] || HINTS.default
      }),
      jsx(UndoToast, { onUndo: undo })
    ]
  })
}

// ── doors + the pane contribution ────────────────────────────────────────
//
// The SDK shows a pane (`revealPane` / `undismissPane`) but never hides one,
// so the chip toggles by disposing the pane contribution and registering it
// again: `ctx.register` returns the disposer, and the tree keeps the pane's
// spot, so it comes back where it was. Exactly one pane contribution exists
// at any time.

let disposePane = null
let paneRegistered = false
let paneOnScreen = false
const paneSubs = new Set()
const emitPane = () => paneSubs.forEach(f => f())
const setPaneRegistered = value => {
  if (paneRegistered === value) return
  paneRegistered = value
  emitPane()
}

// What the chip's aria-pressed says: the pane is live and in front (an inactive
// tab in a shared zone counts as hidden). `paneVisibility` only knows tree panes,
// so without it the chip answers from the registration itself.
const panePressed = () => paneRegistered && (paneOnScreen || !hasPaneVisibility)
const usePanePressed = () =>
  useSyncExternalStore(
    f => (paneSubs.add(f), () => paneSubs.delete(f)),
    panePressed
  )

// The ⌘K command and mod+alt+i. Both toggle the docked pane, the same press
// semantics as the status-bar chip: there is no page route behind them, so they
// work with the status bar hidden and nothing can navigate away to a surface
// that does not exist.
function registerEntryPoints(ctx) {
  // One action id in two areas: the palette row names the keybind, so ⌘K shows
  // the live combo and a rebind moves both.
  ctx.register({
    id: 'open',
    area: PALETTE_AREA,
    data: {
      id: 'inbox.open',
      action: 'inbox.open',
      label: 'Toggle Inbox',
      keywords: ['inbox', 'tasks', 'cards', 'needs you', 'open inbox'],
      run: toggleInboxPane
    }
  })
  ctx.register({
    id: 'open',
    area: KEYBINDS_AREA,
    data: { id: 'inbox.open', category: 'view', defaults: ['mod+alt+i'], label: 'Open Inbox', run: toggleInboxPane }
  })
}

// The right side panel, with a normal tab. No standing-chrome flag: that one is
// for the left-edge sessions/Bots tabs, and on a right dock it left the zone
// without a normal tab.
// `uncloseable`: a single-pane plugin's ✕ runs setPluginEnabled(false) and takes
// the chip and the palette command with it. The chip is the close.
function paneData() {
  const tabTitle = () => jsx(InboxTabTitle, {})
  const tabTitleText = () => 'Inbox'
  return { placement: 'right', width: '300px', tabTitle, tabTitleText, uncloseable: true }
}

function openPane() {
  if (!disposePane) {
    disposePane = pluginCtx.register({ id: 'pane', area: 'panes', title: 'Inbox', data: paneData(), render: () => jsx(InboxPane, {}) })
    setPaneRegistered(true)
  }
  host.revealPane(PANE_ID) // adoption is silent; a press means "show it now"
}

function hidePane() {
  if (!disposePane) return
  const dispose = disposePane
  disposePane = null
  dispose()
  setPaneRegistered(false)
}

function toggleInboxPane() {
  // A later SDK may hide panes itself; prefer it over the register/dispose dance.
  if (typeof host.togglePane === 'function') return host.togglePane(PANE_ID)
  // Hidden covers both "not registered" and "registered but another tab of its
  // zone is in front": both mean the press should put the pane on screen.
  if (panePressed()) hidePane()
  else openPane()
}

function boot(ctx) {
  registerEntryPoints(ctx)
  if (hasPaneVisibility) {
    // The app's live answer, mirrored into the chip's store; retired with the plugin.
    // `listen` fires on change only, and a restored layout is already visible: read
    // the current value first or the chip never learns the pane is on screen.
    const atom = host.paneVisibility(PANE_ID)
    paneOnScreen = Boolean(atom.get())
    ctx.onDispose(
      atom.listen(visible => {
        paneOnScreen = Boolean(visible)
        emitPane()
      })
    )
  }
  openPane()
}

// ── status bar + tab badge + notifications ───────────────────────────────

// Everything that needs the user, one number (chip + pane tab badge share it).
function useAttention() {
  const q = useItems(false)
  const waiting = useWaiting().data || []
  const open = (q.data?.items || []).filter(i => !i.done && !i.wake_at)
  const cards = (q.data?.cards || []).filter(c => !pendingCards.has(cardKey(c)))
  return { open, waiting, cards, failed: q.data?.failed_jobs || [], q }
}

const total = a => a.open.length + a.failed.length + a.cards.length + a.waiting.length

// Pane tab label: "Inbox 3". The count is plain text in the tab's own font, tinted with the
// accent, so it reads like part of the label instead of a sticker (a filled pill looked off).
function InboxTabTitle() {
  const count = total(useAttention())
  return jsxs('span', {
    className: 'inline-flex items-baseline gap-1',
    children: ['Inbox', count > 0 && jsx('span', { className: 'tabular-nums text-(--ui-accent)', children: count > 99 ? '99+' : count })]
  })
}

// One announcement per batch: an in-app toast when Hermes has focus, an OS notification when not.
function announce(list, { title, one, many, open }) {
  if (!list.length) return
  const single = list.length === 1
  const body = single ? one(list[0]) : many(list.length)
  const go = () => (single ? open(list[0]) : showInbox())
  if (typeof document !== 'undefined' && document.hasFocus()) {
    host.notify({ kind: 'info', icon: 'inbox', title, message: body, action: { label: single ? 'Open' : 'Show', onClick: go } })
  } else {
    pluginCtx.os.notify({ title, body, onActivate: go })
  }
}

// Remember what was already seen; announce only what is new since the last poll. The first run
// after install only primes the list, so a fresh install does not fire a burst.
function diffSeen(name, keys) {
  const primed = pluginCtx.storage.get(`${name}Primed`, false)
  const seen = new Set(pluginCtx.storage.get(name, []))
  pluginCtx.storage.set(name, [...new Set([...keys, ...seen])].slice(0, 300))
  pluginCtx.storage.set(`${name}Primed`, true)
  return primed ? keys.filter(k => !seen.has(k)) : []
}

// Notifications. One mounted owner per shell: the status bar chip in classic, the
// title bar watcher in the redesign (it has no status bar).
function useAnnouncements(a, portalOwner) {
  const { q, open, cards } = a
  useEffect(() => {
    if (!q.data?.ok || !pluginCtx || isPortal() !== portalOwner) return
    // Snoozed items count as seen too, so waking one is not announced as new.
    const fresh = new Set(diffSeen('seenItems', (q.data.items || []).map(i => i.id)))
    announce(open.filter(i => fresh.has(i.id)), {
      title: 'Hermes Inbox',
      one: i => cleanTitle(i.title) + (i.ask ? `: ${i.ask}` : ''),
      many: n => `${n} new items`,
      open: i => openChat(i.id)
    })

    const ck = c => `${cardKey(c)}:${c.status}:${c.since}`
    const freshCards = new Set(diffSeen('seenCardKeys', cards.map(ck)))
    announce(cards.filter(c => freshCards.has(ck(c))), {
      title: 'A card needs you',
      one: c => `${c.status === 'triage' ? 'Triage' : 'Blocked'}: ${c.title}`,
      many: n => `${n} cards need you`,
      // No chat to land in: reveal the pane, where that card row and its details live.
      open: c => (c.chat_id ? openChat(c.chat_id) : openPane())
    })

    // Snooze wake-up: an item that was snoozed and now is open again gets its own notice,
    // otherwise snoozing past a closed pane would swallow the return.
    // Only a snooze whose time came counts; "Wake now" or Undo in the pane stays quiet.
    const wasSnoozed = pluginCtx.storage.get('snoozedAt', {})
    const nowSnoozed = Object.fromEntries((q.data.items || []).filter(i => i.wake_at).map(i => [i.id, i.wake_at]))
    const woke = open.filter(i => wasSnoozed[i.id] && wasSnoozed[i.id] <= Date.now() / 1000 + 60)
    pluginCtx.storage.set('snoozedAt', nowSnoozed)
    announce(woke, { title: 'Snooze over', one: i => cleanTitle(i.title), many: n => `${n} snoozed items are back`, open: i => openChat(i.id) })

    // Auto-settled items: finished cards closed their threads.
    const freshSettled = diffSeen('settledTasks', (q.data.settled || []).map(s => s.task))
    if (freshSettled.length) host.notify({ kind: 'info', icon: 'inbox', message: `Inbox: ${freshSettled.length} item(s) closed because their cards finished` })
  }, [q.dataUpdatedAt])
}

// The rail button's label carries the count ("Inbox · 3"): the nav row has no badge slot, so
// the same id is re-registered with a new label when the number changes.
let navCount = -1
function registerNav(count) {
  if (!pluginCtx || count === navCount) return
  navCount = count
  pluginCtx.register({
    id: 'nav',
    area: SIDEBAR_NAV_AREA,
    data: { path: PAGE_PATH, label: count > 0 ? `Inbox · ${count > 99 ? '99+' : count}` : 'Inbox', codicon: 'inbox' }
  })
}

// Always mounted in the title bar (kept mounted in the redesign): count + redesign notifications.
function InboxWatcher() {
  const a = useAttention()
  useAnnouncements(a, true)
  const count = total(a)
  useEffect(() => {
    if (a.q.isSuccess) registerNav(count)
  }, [count, a.q.isSuccess])
  return null
}

// ── the page (redesign): a triage desk ───────────────────────────────────
//
// Modeled on T3 Code's inbox: a dense queue on the left (one line per row, the current row
// marked by an accent edge), a reading pane on the right with the ask, Hermes's latest words
// and the actions, and the keys that work right now in a footer. Open Tasks is its own card
// above the reading pane. The classic right pane keeps InboxPane.

const FILTERS = [
  { id: 'all', label: 'All' },
  { id: 'needs', label: 'Needs you' },
  { id: 'answer', label: 'Answer' },
  { id: 'decide', label: 'Decide' },
  { id: 'do', label: 'Do' },
  { id: 'read', label: 'Read' }
]

function deskEntries({ waiting, cards, failed, open, snoozed, done, act, setSnoozeFor }) {
  const out = []
  for (const s of waiting) {
    out.push({
      key: `w:${s.id}`, group: 'Needs you', filter: 'needs', icon: 'comment-discussion', tone: 'warn',
      title: s.title || 'Untitled chat', kind: 'Waiting', kindTone: 'warn', age: ago(s.last_active), unread: true,
      ask: 'A chat is waiting for your answer.', latest: s.preview || '', meta: 'Live chat',
      open: () => openChat(s.session_key || s.id)
    })
  }
  for (const c of cards) {
    const kind = c.status === 'triage' ? 'Triage' : 'Blocked'
    out.push({
      key: cardKey(c), group: 'Needs you', filter: 'needs', icon: 'project', tone: 'warn',
      title: c.title, kind, kindTone: 'warn', age: ago(c.since), unread: true,
      ask: c.reason || `${kind} Kanban card.`, meta: `Kanban · ${c.board} · ${c.id}`,
      // The card itself, so the reading pane can answer it and the queue can group by its project.
      card: c, decision: asDecision(c.decision),
      open: () => (c.chat_id ? openChat(c.chat_id) : host.navigate('/kanban')),
      done: () => act.archiveCard(c), doneLabel: 'Archive card'
    })
  }
  for (const j of failed) {
    out.push({
      key: `f:${j.id}`, group: 'Needs you', filter: 'needs', icon: 'warning', tone: 'err',
      title: `${j.name} failed`, kind: 'Failed', kindTone: 'err', age: ago(j.at), unread: true,
      ask: j.error || j.status || 'The cron job failed.', meta: 'Cron job',
      open: async () => {
        const res = await post('/file-failure', { name: j.name })
        if (res?.ok && res.id) openChat(res.id)
      },
      openLabel: 'Open a fix'
    })
  }
  const item = (i, group, extra) => {
    const t = TYPES[i.type] || TYPES.read
    const replies = i.replies ? ` · ${i.replies} ${i.replies === 1 ? 'reply' : 'replies'}` : ''
    return {
      key: i.id, group, filter: i.type, icon: t.icon, title: cleanTitle(i.title), kind: t.label,
      age: ago(i.started_at), unread: i.unread, item: i,
      ask: i.ask, latest: i.latest, meta: `${t.label}${i.source ? ` · from ${i.source}` : ''}${replies}`,
      open: () => openChat(i.id), ...extra
    }
  }
  for (const i of open) out.push(item(i, 'Inbox', { done: () => act.done(i), doneLabel: i.type === 'read' ? 'Mark read' : 'Done', snooze: () => setSnoozeFor(i.id) }))
  for (const i of snoozed) out.push(item(i, 'Snoozed', { muted: true, unread: false, age: wakeShort(i.wake_at), ageTitle: `Back ${at(i.wake_at)}`, done: () => act.wake(i), doneLabel: 'Wake now' }))
  for (const i of done) out.push(item(i, 'Done', { muted: true, unread: false, done: () => act.reopen(i), doneLabel: 'Put back' }))
  return out
}

// A snoozed row's wake time in the narrow age column: "09:00" today, "Fri" this week, "Dec 12" later.
function wakeShort(ts) {
  const d = new Date(ts * 1000)
  const now = new Date()
  if (d.toDateString() === now.toDateString()) return hhmm(d)
  if (d - now < 6 * 86400_000) return d.toLocaleDateString([], { weekday: 'short' })
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' })
}

function DeskRow({ e, current, leaving, onPick }) {
  return jsx('div', {
    className: 'ibx-collapse',
    'data-leaving': leaving || undefined,
    children: jsx('div', {
      children: jsxs('div', {
        role: 'option',
        'aria-selected': current,
        'data-row': e.key,
        'data-current': current || undefined,
        'data-unread': e.unread || undefined,
        'data-muted': e.muted || undefined,
        className: 'ibx-drow',
        onClick: () => onPick(e.key),
        onDoubleClick: () => e.open(),
        children: [
          // The icon says the kind (Answer, Decide, Blocked…); hover it for the word.
          jsx('span', { className: 'ibx-icon', 'data-tone': e.tone, title: e.kind, children: jsx(Codicon, { name: e.icon }) }),
          jsx('span', { className: 'ibx-drow-title', children: e.title }),
          jsx('span', { className: 'ibx-drow-age ibx-mono', title: e.ageTitle, children: e.age })
        ]
      })
    })
  })
}

function Keys({ keys, children }) {
  return jsxs('span', { className: 'ibx-hint', children: [...keys.map(k => jsx(Kbd, { children: k }, k)), jsx('span', { children })] })
}

// Answering from the page. The reading pane is the page's decision surface: one button per option
// and the free-text line, both through the endpoint the popover already uses
// (`POST /card/<board>/<id>/answer`) and therefore through the one server-side guard, so a fast
// second press — here, in the pane, or one in each — is refused with "already answering" instead of
// posting a second ANSWER comment. A success leaves the row on screen until the next fetch stops
// listing it, and holds the controls at "Answered" until then so nothing invites that second press.
function PageAnswer({ card, decision }) {
  const [text, setText] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [sent, setSent] = useState(false)
  const [more, setMore] = useState(false)
  const [fetched, setFetched] = useState(null)
  // A board over core's detail cap sends rows without a body, and a Decision block written in the
  // body is only in that body: read that one card, exactly as the popover does.
  const lazy = !decision && !card.body && !(card.comments || []).length
  useEffect(() => {
    if (!lazy) return
    let live = true
    rest(`/card/${encodeURIComponent(card.board)}/${encodeURIComponent(card.id)}`)
      .then(res => live && res?.ok && setFetched(asDecision(res.decision)))
      .catch(() => {})
    return () => {
      live = false
    }
  }, [])

  const choice = asDecision(decision) || fetched
  const options = choice ? choice.options : []
  const buttons = options.slice(0, DECISION_BUTTONS)
  const extra = options.slice(DECISION_BUTTONS)

  const answer = async value => {
    const body = String(value || '').trim()
    if (!body || busy || sent) return
    setBusy(true)
    setError('')
    const res = await rest(`/card/${encodeURIComponent(card.board)}/${encodeURIComponent(card.id)}/answer`, {
      method: 'POST',
      body: { text: body }
    }).catch(e => ({ ok: false, error: e?.message }))
    if (res?.ok) {
      tap()
      setSent(true) // held until the row itself leaves, so a success cannot be pressed twice
      refresh()
      return
    }
    setBusy(false)
    // A refusal from the guard lands here verbatim: "already answering this card".
    setError(res?.error || 'Could not answer this card')
  }

  const locked = busy || sent
  // No number badges: the page's digits switch filters, so a "1" here would promise a shortcut
  // that answers nothing.
  const option = (value, k) => {
    const { label, hint } = decisionLabel(value)
    return jsx('button', {
      type: 'button',
      className: 'ibx-detail-choice',
      title: hint || undefined,
      disabled: locked,
      onClick: () => answer(value),
      children: jsx('span', { className: 'ibx-detail-choice-text', children: label })
    }, `o${k}`)
  }

  return jsxs('section', {
    className: 'ibx-panswer',
    children: [
      choice &&
        jsxs('div', {
          className: 'ibx-detail-decision',
          children: [
            jsx('div', { className: 'ibx-detail-label', children: 'Decision' }),
            jsx('div', { className: 'ibx-detail-question', children: choice.question }),
            jsx('div', { className: 'ibx-detail-choices', children: buttons.map(option) }),
            extra.length > 0 &&
              jsx('button', {
                type: 'button',
                className: 'ibx-detail-more',
                'aria-expanded': more,
                disabled: locked,
                onClick: () => setMore(v => !v),
                children: more ? 'Fewer options' : `More (${extra.length})`
              }),
            more && jsx('div', { className: 'ibx-detail-choices', children: extra.map((o, k) => option(o, k + DECISION_BUTTONS)) })
          ]
        }),
      error && jsx('div', { className: 'ibx-detail-note', 'data-tone': 'err', children: error }),
      // Always there: a card with no options is answered by typing, and so is one with options.
      jsxs('form', {
        className: 'ibx-detail-answer',
        onSubmit: e => {
          e.preventDefault()
          answer(text)
        },
        children: [
          jsx('input', {
            type: 'text',
            className: 'ibx-detail-input',
            value: text,
            disabled: locked,
            placeholder: choice ? 'Or type an answer…' : 'Answer this card…',
            'aria-label': 'Answer',
            onChange: e => setText(e.target.value)
          }),
          jsx('button', {
            type: 'submit',
            className: 'ibx-detail-send',
            disabled: locked || !text.trim(),
            children: sent ? 'Answered' : busy ? 'Sending…' : 'Answer'
          })
        ]
      })
    ]
  })
}

function DeskPreview({ e, nav, act }) {
  if (!e) return null
  const i = e.item
  return jsxs('article', {
    className: 'ibx-preview',
    children: [
      jsxs('header', {
        className: 'ibx-preview-head',
        children: [
          jsx('span', { className: 'ibx-icon ibx-preview-icon', 'data-tone': e.tone, children: jsx(Codicon, { name: e.icon }) }),
          jsxs('div', {
            className: 'ibx-preview-titles',
            children: [
              jsx('h2', { className: 'ibx-preview-title', children: e.title }),
              jsxs('p', { className: 'ibx-preview-meta', children: [e.meta, e.age && ` · ${e.age}`] })
            ]
          })
        ]
      }),
      jsxs('div', {
        className: 'ibx-preview-actions',
        children: [
          jsxs('button', { type: 'button', className: 'ibx-pbtn', 'data-primary': '', onClick: () => (tap(), e.open()), children: [jsx(Codicon, { name: 'comment' }), e.openLabel || 'Open chat', jsx(Kbd, { children: '↵' })] }),
          e.done && jsxs('button', { type: 'button', className: 'ibx-pbtn', onClick: () => e.done(), children: [jsx(Codicon, { name: 'check' }), e.doneLabel, jsx(Kbd, { children: 'e' })] }),
          i && e.snooze && jsx(SnoozeMenu, { item: i, open: nav.snoozeFor === i.id, onOpenChange: o => nav.setSnoozeFor(o ? i.id : null), onPick: act.snooze, onClosed: () => nav.focus(), label: true })
        ]
      }),
      e.ask && jsx('div', { className: 'ibx-ask', children: e.ask }),
      // A card is answered here, not only in the docked pane's popover.
      e.card && jsx(PageAnswer, { card: e.card, decision: e.decision }),
      e.latest && jsxs('section', {
        className: 'ibx-latest',
        children: [
          jsx('div', { className: 'ibx-latest-label', children: i ? 'Latest in the chat' : 'Preview' }),
          jsx('div', { className: 'ibx-latest-body', children: jsx(MessageTextContent, { text: e.latest, media: false }) })
        ]
      })
    ]
  })
}

function InboxDesk() {
  const [filter, setFilter] = useState('all')
  const [showDone, setShowDone] = useState(false)
  const [sel, setSel] = useState(null)
  const [snoozeFor, setSnoozeFor] = useState(null)
  const [leaving, setLeaving] = useState(() => new Set())
  const [celebrate, setCelebrate] = useState(false)
  const rootRef = useRef(null)
  const listRef = useRef(null)

  const q = useItems(showDone)
  if (q.data?.ui?.types) TYPES = withIcons({ ...BUILTIN_TYPES, ...q.data.ui.types })
  if (Number.isInteger(q.data?.ui?.morning_hour) && Number.isInteger(q.data?.ui?.evening_hour)) {
    HOURS = { morning: q.data.ui.morning_hour, evening: q.data.ui.evening_hour }
  }
  const waiting = useWaiting().data || []
  const all = q.data?.items || []
  const byNew = (a, b) => (b.unread - a.unread) || (b.started_at || 0) - (a.started_at || 0)
  const open = all.filter(i => !i.done && !i.wake_at).sort(byNew)
  const snoozed = all.filter(i => i.wake_at && !i.done).sort((a, b) => a.wake_at - b.wake_at)
  const done = all.filter(i => i.done).sort((a, b) => (b.started_at || 0) - (a.started_at || 0))
  const failed = q.data?.failed_jobs || []
  const cards = (q.data?.cards || []).filter(c => !pendingCards.has(cardKey(c)))

  const actedAt = useRef(0)
  const leave = useCallback((key, apply) => {
    actedAt.current = Date.now()
    setLeaving(s => new Set(s).add(key))
    setTimeout(() => {
      apply()
      setLeaving(s => {
        const n = new Set(s)
        n.delete(key)
        return n
      })
    }, LEAVE_MS)
  }, [])
  const act = useRef(null)
  act.current ??= makeActions(leave)

  const entries = deskEntries({ waiting, cards, failed, open, snoozed, done, act: act.current, setSnoozeFor })
  const counts = Object.fromEntries(FILTERS.map(f => [f.id, entries.filter(e => !e.muted && (f.id === 'all' || e.filter === f.id)).length]))
  const shown = entries.filter(e => filter === 'all' || e.filter === filter)
  const tabs = FILTERS.filter(f => f.id === 'all' || counts[f.id] > 0 || filter === f.id)
  // One order for the list and for the keyboard: project groups stand where the cards stand.
  const listed = groupQueue(shown)
  const order = listed.filter(e => !leaving.has(e.key))
  const live = entries.filter(e => !e.muted).length
  const zero = q.isSuccess && q.data?.ok !== false && live === 0

  const prevLive = useRef(null)
  useEffect(() => {
    if (!q.isSuccess) return
    if (prevLive.current > 0 && live === 0) setCelebrate(true)
    if (live > 0) setCelebrate(false)
    prevLive.current = live
  }, [q.isSuccess, live])

  // Keep a current row: the first one at start, the one that took its place when a row leaves.
  // A selection whose row is gone resolves in THIS render rather than in an effect below: waited
  // for, the reading pane painted one frame of "Pick a row" between an answered card leaving the
  // queue and its neighbour taking over.
  const selIndex = order.findIndex(e => e.key === sel)
  const lastIndex = useRef(0)
  if (selIndex >= 0) lastIndex.current = selIndex
  const curKey = selIndex >= 0 ? sel : order.length ? order[Math.min(lastIndex.current, order.length - 1)].key : null
  useEffect(() => {
    if (curKey !== sel) setSel(curKey)
  })
  const current = order.find(e => e.key === curKey) || null

  const scrollTo = key => requestAnimationFrame(() => listRef.current?.querySelector(`[data-row="${CSS.escape(key)}"]`)?.scrollIntoView({ block: 'nearest' }))
  const focus = () => rootRef.current?.focus({ preventScroll: true })
  const pick = key => {
    setSel(key)
    scrollTo(key)
    focus()
  }
  useEffect(() => {
    focus()
  }, [])

  const undo = () => {
    const key = runUndo()
    if (key) requestAnimationFrame(() => pick(key))
    return key
  }

  const onKeyDown = e => {
    if (e.target.closest?.('input, textarea, [contenteditable=true], [role=menu]')) return
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) {
      if ((e.metaKey || e.ctrlKey) && e.key === 'z' && undo() != null) e.preventDefault()
      return
    }
    const i = order.findIndex(r => r.key === sel)
    const move = d => order.length && pick(order[i < 0 ? 0 : Math.max(0, Math.min(order.length - 1, i + d))].key)
    const k = e.key
    if (k === 'j' || k === 'ArrowDown') move(1)
    else if (k === 'k' || k === 'ArrowUp') move(-1)
    else if ((k === 'Enter' || k === 'o') && current) (tap(), current.open())
    else if (k === 'e' && current?.done) current.done()
    else if (k === 's' && current?.snooze) current.snooze()
    else if (k === 'z') undo()
    else if (/^[1-9]$/.test(k) && tabs[Number(k) - 1]) setFilter(tabs[Number(k) - 1].id)
    else return
    e.preventDefault()
  }

  const nav = { snoozeFor, setSnoozeFor, focus }
  let lastGroup = null

  return jsxs('div', {
    ref: rootRef,
    className: 'ibx-desk',
    tabIndex: -1,
    onKeyDown,
    onFocus: () => rootRef.current?.setAttribute('data-overlay-surface', ''),
    onBlur: e => !rootRef.current?.contains(e.relatedTarget) && rootRef.current?.removeAttribute('data-overlay-surface'),
    children: [
      jsxs('div', {
        className: 'ibx-desk-list',
        children: [
          jsxs('header', {
            className: 'ibx-desk-head',
            children: [
              jsxs('h1', { className: 'ibx-desk-title', children: ['Inbox', live > 0 && jsx('span', { className: 'ibx-desk-count', children: live })] }),
              jsx(IconButton, { label: 'Refresh', icon: 'refresh', 'data-spin': q.isFetching || undefined, onClick: () => (tap(), refresh()) })
            ]
          }),
          jsx('div', {
            className: 'ibx-filters',
            role: 'tablist',
            children: tabs.map(f =>
              jsxs('button', {
                type: 'button',
                role: 'tab',
                'aria-selected': filter === f.id,
                className: 'ibx-filter',
                onClick: () => (tap(), setFilter(f.id), focus()),
                children: [f.label, counts[f.id] > 0 && jsx('span', { className: 'ibx-mono', children: counts[f.id] })]
              }, f.id)
            )
          }),
          jsx(ScrollArea, {
            className: 'min-h-0 flex-1',
            children: jsxs('div', {
              ref: listRef,
              role: 'listbox',
              'aria-label': 'Inbox',
              className: 'ibx-dlist',
              children: [
                q.isPending && jsx('div', { className: 'ibx-skeleton', children: [0, 1, 2, 3, 4].map(k => jsx('div', {}, k)) }),
                q.data?.ok === false && jsx('div', { className: 'ibx-note', children: `Backend error: ${q.data.error}` }),
                q.isError && !q.data && jsx('div', { className: 'ibx-note', children: 'Inbox backend unreachable. Is desktop-inbox enabled?' }),
                ...listed.flatMap(e => {
                  // A project header carries its count, like the pane's; every other group is a
                  // section divider with no number of its own.
                  const head = e.group !== lastGroup &&
                    jsxs('div', {
                      className: 'ibx-dgroup',
                      children: [e.group, e.groupCount > 0 && jsx('span', { className: 'ibx-mono ibx-count', children: e.groupCount })]
                    }, `${e.groupCount ? 'gp' : 'g'}:${e.group}`)
                  lastGroup = e.group
                  return [head, jsx(DeskRow, { e, current: e.key === curKey, leaving: leaving.has(e.key), onPick: pick }, e.key)]
                }),
                q.isSuccess && !shown.some(e => !e.muted) && filter !== 'all' && jsx('div', { className: 'ibx-note', children: 'Nothing of this kind waits on you.' }),
                q.isSuccess && jsxs('button', {
                  type: 'button',
                  className: 'ibx-dgroup ibx-dgroup-toggle',
                  'aria-expanded': showDone,
                  onClick: () => (tap(), setShowDone(v => !v)),
                  children: [jsx(Codicon, { name: 'chevron-right', className: 'ibx-caret' }), `Done, last ${q.data?.ui?.done_days ?? 7} days`]
                })
              ]
            })
          }),
          jsxs('footer', {
            className: 'ibx-legend',
            children: [
              jsx(Keys, { keys: ['j', 'k'], children: 'move' }),
              current && jsx(Keys, { keys: ['↵'], children: 'open' }),
              current?.done && jsx(Keys, { keys: ['e'], children: (current.doneLabel || 'done').toLowerCase() }),
              current?.snooze && jsx(Keys, { keys: ['s'], children: 'snooze' }),
              tabs.length > 1 && jsx(Keys, { keys: [`1–${tabs.length}`], children: 'filter' }),
              jsx(Keys, { keys: ['z'], children: 'undo' })
            ]
          })
        ]
      }),
      jsxs('div', {
        className: 'ibx-desk-side',
        children: [
          jsx('div', { className: 'ibx-card ibx-tasks-card', children: jsx(TasksSection, { emptyState: true }) }),
          jsx('div', {
            className: 'ibx-card ibx-preview-card',
            children: zero
              ? jsx(InboxZero, { celebrate, ui: q.data?.ui })
              : current
                ? jsx(DeskPreview, { e: current, nav, act: act.current }, current.key)
                : q.isSuccess && jsx('div', { className: 'ibx-note', children: 'Pick a row to read it here.' })
          })
        ]
      }),
      jsx(UndoToast, { onUndo: undo })
    ]
  })
}

// The Inbox as a page (redesign rail button).
function InboxPage() {
  return jsx(InboxDesk, {})
}

// Statusbar chip (classic).
function InboxChip() {
  const a = useAttention()
  const { open, cards, waiting, failed } = a
  const count = total(a)
  const pressed = usePanePressed()
  useAnnouncements(a, false)

  const parts = [
    waiting.length && `${waiting.length} chat(s) waiting on you`,
    cards.length && `${cards.length} card(s) need you`,
    failed.length && `${failed.length} failing job(s)`,
    open.length && `${open.length} open item(s)`
  ].filter(Boolean)

  return jsx(Tip, {
    label: parts.length ? parts.join(', ') : 'Inbox zero',
    children: jsxs('button', {
      type: 'button',
      className: 'ibx-chip',
      'data-active': count > 0 || undefined,
      // The chip is the count AND the pane's toggle: pressed means "on screen".
      'aria-pressed': pressed,
      onClick: () => {
        tap()
        toggleInboxPane()
        requestAnimationFrame(() => document.querySelector('.ibx-pane')?.focus())
      },
      children: [jsx(Codicon, { name: 'inbox' }), count > 0 && jsx('span', { className: 'ibx-mono', children: count > 99 ? '99+' : count })]
    })
  })
}

// ── styles ───────────────────────────────────────────────────────────────

const EASE = 'cubic-bezier(.2,.8,.2,1)'
const STYLES = `
.ibx-pane{position:relative;display:flex;height:100%;flex-direction:column;outline:none;font-size:13px;color:var(--ui-text-primary)}
.ibx-page{height:100%;min-height:0;display:flex;justify-content:center;padding:12px 16px 0}
.ibx-page-col{width:100%;max-width:760px;min-height:0;height:100%}
.ibx-mono{font-family:var(--font-mono,ui-monospace,monospace);font-variant-numeric:tabular-nums;font-size:11px}
.ibx-dim{color:var(--ui-text-quaternary)}
.ibx-list{display:flex;flex-direction:column;gap:2px;padding:2px 6px 56px}
.ibx-section-bar{display:flex;align-items:center;margin-top:6px}
.ibx-section-bar>.ibx-section-head{flex:1;margin-top:0}
.ibx-tools{display:flex;margin-right:2px}
.ibx-tools .ibx-btn{width:24px;height:24px;color:var(--ui-text-quaternary)}
.ibx-section{display:flex;flex-direction:column}
.ibx-section-head{display:flex;align-items:center;gap:6px;height:28px;padding:0 8px;margin-top:6px;font-size:11px;font-weight:500;color:var(--ui-text-tertiary);user-select:none}
.ibx-section-toggle{width:100%;border-radius:6px;text-align:left;cursor:pointer;transition:color 150ms ${EASE},background 150ms ${EASE}}
.ibx-section-toggle:hover{color:var(--ui-text-secondary);background:var(--chrome-action-hover)}
.ibx-section-toggle:focus-visible{outline:1px solid var(--ui-accent);outline-offset:-1px}
.ibx-caret{font-size:12px!important;margin-left:-3px;transition:transform 200ms ${EASE}}
.ibx-section-toggle[aria-expanded=true] .ibx-caret{transform:rotate(90deg)}
.ibx-count{color:var(--ui-text-quaternary)}
.ibx-group-head{display:flex;align-items:center;gap:6px;height:26px;padding:0 8px;margin-top:4px;font-size:11px;font-weight:600;color:var(--ui-text-tertiary);user-select:none}
.ibx-group-head[data-selected]{color:var(--ui-text-secondary)}
.ibx-group-name{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ibx-tag{display:inline-block;margin-right:6px;padding:0 4px;border-radius:4px;font-family:var(--font-mono,monospace);font-size:10px;line-height:15px;color:var(--ui-text-secondary);background:var(--chrome-action-hover)}
.ibx-collapse{display:grid;grid-template-rows:1fr;transition:grid-template-rows ${LEAVE_MS}ms ${EASE},opacity ${LEAVE_MS}ms ${EASE},transform ${LEAVE_MS}ms ${EASE}}
.ibx-collapse>div{min-height:0;overflow:hidden}
.ibx-collapse[data-leaving]{grid-template-rows:0fr;opacity:0;transform:translateX(12px);pointer-events:none}
.ibx-row{position:relative;display:flex;align-items:flex-start;gap:10px;padding:7px 8px 8px;border-radius:7px;cursor:pointer;outline:none;transition:background 150ms ${EASE}}
.ibx-row:hover,.ibx-row[data-selected]{background:var(--chrome-action-hover)}
.ibx-row:focus-visible{box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--ui-accent) 32%,transparent)}
.ibx-row[aria-busy]{cursor:progress}
.ibx-icon{display:flex;align-items:center;justify-content:center;width:16px;height:18px;flex-shrink:0;color:var(--ui-text-tertiary);font-size:14px}
.ibx-icon[data-tone=warn]{color:#D0A215}
.ibx-icon[data-tone=err]{color:var(--dt-destructive,#D14D41)}
.ibx-main{min-width:0;flex:1}
.ibx-line{display:flex;align-items:center;gap:8px;height:18px}
.ibx-title{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ui-text-secondary)}
.ibx-row[data-unread] .ibx-title{color:var(--ui-text-primary);font-weight:600}
.ibx-row[data-muted] .ibx-title{color:var(--ui-text-tertiary)}
.ibx-meta{display:flex;align-items:center;gap:6px;flex-shrink:0;color:var(--ui-text-quaternary)}
.ibx-dot{width:6px;height:6px;border-radius:99px;background:var(--ui-accent)}
.ibx-sub{margin-top:2px;font-size:12px;line-height:17px;color:var(--ui-text-tertiary);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.ibx-row[data-muted] .ibx-sub{color:var(--ui-text-quaternary)}
.ibx-actions{display:none;align-items:center;gap:2px;margin:-4px -4px -4px 0}
.ibx-row:hover .ibx-actions,.ibx-row[data-selected] .ibx-actions,.ibx-row:has([data-open]) .ibx-actions{display:flex}
.ibx-row:hover .ibx-meta,.ibx-row[data-selected] .ibx-meta,.ibx-row:has([data-open]) .ibx-meta{display:none}
.ibx-btn{display:inline-flex;align-items:center;justify-content:center;width:26px;height:26px;border-radius:6px;color:var(--ui-text-tertiary);transition:background 150ms ${EASE},color 150ms ${EASE},transform 120ms ${EASE}}
.ibx-btn:hover,.ibx-btn[data-open]{background:var(--ui-control-hover-background,var(--chrome-action-hover));color:var(--ui-text-primary)}
.ibx-btn[data-tone=ok]:hover{color:var(--ui-accent)}
.ibx-btn:active{transform:scale(.94)}
.ibx-btn[data-spin] .codicon{animation:ibx-spin 800ms linear infinite}
.ibx-menu{min-width:220px;padding:4px}
.ibx-menu-label{padding:4px 8px 2px;font-size:11px;color:var(--ui-text-tertiary)}
.ibx-menu-item{display:flex;gap:8px;align-items:center;font-size:12px}
.ibx-menu-key{font-family:var(--font-mono,monospace);font-size:10px;width:10px;color:var(--ui-text-quaternary)}
.ibx-detail-anchor{position:relative;display:block;outline:none}
.ibx-detail-anchor-point{position:absolute;inset:0;pointer-events:none}
/* The card details popover: portaled out of the 300 px dock, so it gets its own width and
   scrolls its body instead of the list. It never scrolls sideways: content wider than the panel
   is wrapped, and a horizontal scrollbar here only ever revealed the popover's own caret arrow
   (see the rule below) sliding in from the clipped edge. */
.ibx-detail.ibx-detail{width:min(420px,calc(100vw - 24px));max-height:min(70vh,560px);overflow-y:auto;overflow-x: hidden;padding:12px 13px 11px;font-size:12.5px;line-height:18px}
/* The caret Radix draws to point at the row is a child of this content, anchored half outside the
   border. With side 'left' that is the right edge, so it added ~8 px of scrollable overflow to a
   panel that must never scroll on X — the ✕-shaped thing the owner saw. An affordance drawn outside
   the visible panel cannot be reached from inside it, so the caret goes, not the border. */
.ibx-detail [data-radix-popper-arrow]{display:none}
.ibx-detail-in{display:flex;flex-direction:column;gap:9px;min-width:0}
.ibx-detail-head{display:flex;flex-direction:column;gap:2px;min-width:0}
.ibx-detail-title{font-size:13px;font-weight:600;line-height:18px;color:var(--ui-text-primary);overflow-wrap:anywhere}
.ibx-detail-body{max-height:220px;overflow-y:auto;overflow-x: hidden;color:var(--ui-text-secondary);overflow-wrap:anywhere}
/* A code block keeps its own horizontal scroll rather than being clipped by the panel's. */
.ibx-detail-body pre{max-width:100%;overflow-x:auto}
.ibx-detail-note{font-size:12px;color:var(--ui-text-quaternary);font-style:italic}
.ibx-detail-note[data-tone=err]{color:var(--dt-destructive,#D14D41);font-style:normal}
.ibx-detail-block{display:flex;flex-direction:column;gap:6px;padding-top:8px;border-top:1px solid var(--ui-stroke-secondary)}
.ibx-detail-label{font-size:10px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:var(--ui-text-quaternary)}
.ibx-detail-comment{display:flex;flex-direction:column;gap:2px}
.ibx-detail-who{display:flex;align-items:baseline;gap:6px;font-weight:600;color:var(--ui-text-secondary)}
.ibx-detail-text{color:var(--ui-text-tertiary);overflow-wrap:anywhere}
.ibx-detail-file{display:flex;align-items:flex-start;gap:6px;color:var(--ui-text-secondary);overflow-wrap:anywhere}
/* The whole filename wraps instead of being cut: it is what the row is about, and a wrapped name
   cannot widen the panel. The icon and the size stay on the first line. */
.ibx-detail-file>.codicon{flex-shrink:0;margin-top:1px}
.ibx-detail-file>.ibx-mono{flex-shrink:0}
.ibx-detail-name{min-width:0;flex:1}
.ibx-detail-actions{display:flex;flex-wrap:wrap;gap:6px;padding-top:9px;border-top:1px solid var(--ui-stroke-secondary);overflow-wrap:anywhere}
.ibx-detail-action{display:inline-flex;align-items:center;gap:5px;min-height:26px;max-width:100%;padding:0 9px;border-radius:6px;font-size:12px;color:var(--ui-text-secondary);background:var(--chrome-action-hover);transition:background 150ms ${EASE},color 150ms ${EASE},transform 120ms ${EASE}}
.ibx-detail-action:hover{color:var(--ui-text-primary);background:var(--ui-control-hover-background,var(--chrome-action-hover))}
.ibx-detail-action:active{transform:scale(.96)}
.ibx-detail-action .codicon{font-size:13px}
/* The answer block: the decision as buttons (never a dropdown — four at most, the rest folded
   under "more") plus the free-text line every card gets. Buttons wrap instead of widening the
   panel, so a long option cannot push the popover into a horizontal scroll. */
.ibx-detail-decision{display:flex;flex-direction:column;gap:6px;min-width:0}
.ibx-detail-question{font-size:12.5px;font-weight:600;line-height:17px;color:var(--ui-text-primary);overflow-wrap:anywhere}
.ibx-detail-choices{display:flex;flex-wrap:wrap;gap:5px;min-width:0}
.ibx-detail-choice{display:inline-flex;align-items:baseline;gap:6px;min-height:26px;max-width:100%;padding:3px 9px;border-radius:6px;text-align:left;font-size:12px;line-height:18px;color:var(--ui-text-secondary);background:var(--chrome-action-hover);transition:background 150ms ${EASE},color 150ms ${EASE},transform 120ms ${EASE}}
.ibx-detail-choice:hover:not(:disabled){color:var(--ui-text-primary);background:var(--ui-control-hover-background,var(--chrome-action-hover))}
.ibx-detail-choice:active:not(:disabled){transform:scale(.96)}
.ibx-detail-choice:disabled{opacity:.55;cursor:default}
.ibx-detail-key{font-family:var(--font-mono,monospace);font-size:10px;color:var(--ui-text-quaternary)}
.ibx-detail-choice-text{min-width:0;overflow-wrap:anywhere}
.ibx-detail-more{align-self:flex-start;padding:2px 0;font-size:11px;color:var(--ui-accent);transition:opacity 150ms ${EASE}}
.ibx-detail-more:hover{opacity:.8}
.ibx-detail-answer{display:flex;align-items:center;gap:6px;min-width:0}
.ibx-detail-input{flex:1;min-width:0;height:26px;padding:0 8px;border-radius:6px;border:1px solid var(--ui-stroke-secondary);background:var(--ui-bg-elevated,transparent);color:var(--ui-text-primary);font:inherit;font-size:12px;outline:none;transition:border-color 150ms ${EASE}}
.ibx-detail-input:focus{border-color:var(--ui-accent)}
.ibx-detail-input::placeholder{color:var(--ui-text-quaternary)}
.ibx-detail-send{flex-shrink:0;height:26px;padding:0 10px;border-radius:6px;font-size:12px;font-weight:600;color:var(--ui-accent);background:var(--chrome-action-hover);transition:background 150ms ${EASE},opacity 150ms ${EASE},transform 120ms ${EASE}}
.ibx-detail-send:hover:not(:disabled){background:var(--ui-control-hover-background,var(--chrome-action-hover))}
.ibx-detail-send:active:not(:disabled){transform:scale(.96)}
.ibx-detail-send:disabled{opacity:.5;cursor:default}
.ibx-note{padding:10px 12px;font-size:12px;color:var(--ui-text-tertiary)}
.ibx-skeleton{display:flex;flex-direction:column;gap:6px;padding:8px}
.ibx-skeleton>div{height:42px;border-radius:7px;background:var(--chrome-action-hover);animation:ibx-pulse 1.4s ease-in-out infinite}
.ibx-enter{animation:ibx-in 360ms ${EASE} both;animation-delay:calc(var(--i,0) * 32ms)}
.ibx-zero{display:flex;flex-direction:column;align-items:center;text-align:center;gap:4px;padding:48px 14px 32px}
.ibx-zero-mark{width:40px;height:40px;margin-bottom:10px;overflow:visible}
.ibx-zero-ring{fill:none;stroke:var(--ui-stroke-secondary);stroke-width:1.5}
.ibx-zero-check{fill:none;stroke:var(--ui-accent);stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
.ibx-zero-title{font-size:14px;font-weight:600}
.ibx-zero-line{font-family:var(--font-mono,monospace);font-style:italic;font-size:12px;color:var(--ui-text-tertiary)}
.ibx-zero[data-celebrate] .ibx-zero-ring{stroke-dasharray:132;--len:132;animation:ibx-draw 520ms ${EASE} both}
.ibx-zero[data-celebrate] .ibx-zero-check{stroke-dasharray:28;--len:28;animation:ibx-draw 380ms ${EASE} 380ms both}
.ibx-zero[data-celebrate] .ibx-zero-mark{animation:ibx-glow 900ms ${EASE} 650ms both}
.ibx-zero[data-celebrate] .ibx-zero-title,.ibx-zero[data-celebrate] .ibx-zero-line{animation:ibx-in 360ms ${EASE} 520ms both}
.ibx-keys{flex-shrink:0;height:24px;line-height:24px;padding:0 12px;color:var(--ui-text-quaternary);font-size:10.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;opacity:0;transition:opacity 200ms ${EASE};pointer-events:none}
.ibx-pane:focus-within .ibx-keys{opacity:1}
.ibx-pane:has(.ibx-toast) .ibx-keys{opacity:0}
.ibx-toast{position:absolute;left:8px;right:8px;bottom:6px;z-index:5;display:flex;align-items:center;gap:8px;padding:8px 8px 8px 12px;overflow:hidden;border-radius:8px;font-size:12px;background:var(--ui-bg-elevated);color:var(--ui-text-primary);border:1px solid var(--ui-stroke-secondary);box-shadow:0 8px 24px rgb(0 0 0 / .28);animation:ibx-up 260ms ${EASE} both}
.ibx-toast-msg{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ibx-toast-undo{display:inline-flex;align-items:baseline;gap:6px;padding:3px 8px;border-radius:6px;font-weight:600;color:var(--ui-accent);transition:background 150ms ${EASE},transform 120ms ${EASE}}
.ibx-toast-undo:hover{background:var(--chrome-action-hover)}
.ibx-toast-undo:active{transform:scale(.94)}
.ibx-toast-bar{position:absolute;left:0;bottom:0;height:2px;width:100%;background:var(--ui-accent);opacity:.7;transform-origin:left;animation:ibx-bar linear both}
.ibx-chip{display:inline-flex;height:100%;align-items:center;gap:4px;padding:0 6px;font-size:11px;color:var(--ui-text-tertiary);transition:color 150ms ${EASE},background 150ms ${EASE}}
.ibx-chip:hover{background:var(--chrome-action-hover);color:var(--ui-text-primary)}
.ibx-chip[data-active]{color:var(--ui-text-secondary)}
.ibx-chip[data-active] .ibx-mono{color:var(--ui-accent)}
.ibx-chip[aria-pressed=true]{background:var(--chrome-action-hover);color:var(--ui-text-primary)}
.ibx-chip[aria-pressed=true] .codicon{color:var(--ui-accent)}
.ibx-chip .codicon{font-size:13px}
.ibx-task{position:relative;display:flex;align-items:flex-start;gap:10px;padding:5px 8px;border-radius:7px;transition:background 150ms ${EASE}}
.ibx-task:hover,.ibx-task:focus-within{background:var(--chrome-action-hover)}
.ibx-check{position:relative;display:inline-flex;align-items:center;justify-content:center;width:15px;height:15px;margin-top:2px;flex-shrink:0;border-radius:4px;border:1.5px solid var(--ui-stroke-secondary,var(--ui-text-quaternary));color:transparent;cursor:pointer;transition:border-color 150ms ${EASE},background 200ms ${EASE},transform 120ms ${EASE}}
.ibx-check:hover:not(:disabled){border-color:var(--ui-accent)}
.ibx-check:active:not(:disabled){transform:scale(.88)}
.ibx-check:disabled{cursor:default}
.ibx-check svg{width:13px;height:13px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round;stroke-dasharray:12;stroke-dashoffset:12}
.ibx-task[data-glitter] .ibx-check{background:var(--ui-accent);border-color:var(--ui-accent);color:var(--ui-bg-elevated,#fff);animation:ibx-pop 320ms ${EASE}}
.ibx-task[data-glitter] .ibx-check svg{animation:ibx-tick 260ms ${EASE} 60ms forwards}
.ibx-task-body{position:relative;min-width:0;flex:1;display:flex}
.ibx-task-text{flex:1;min-width:0;resize:none;border:0;outline:0;padding:0;margin:0;background:none;font:inherit;font-size:13px;line-height:19px;color:var(--ui-text-primary);field-sizing:content;min-height:19px;overflow:hidden;overflow-wrap:anywhere}
.ibx-task-text::placeholder{color:var(--ui-text-quaternary)}
.ibx-task[data-glitter] .ibx-task-text{animation:ibx-dissolve ${GLITTER_MS}ms ${EASE} forwards}
.ibx-glitter{position:absolute;inset:0;pointer-events:none}
.ibx-collapse:not([data-leaving])>div:has(>.ibx-task[data-glitter]){overflow:visible}
.ibx-task[data-glitter]{z-index:2}
.ibx-glitter i{position:absolute;width:4px;height:4px;border-radius:99px;background:var(--c);box-shadow:0 0 6px var(--c);opacity:0;animation:ibx-spark 820ms ${EASE} forwards}
.ibx-glitter i.ibx-star{width:7px;height:7px;border-radius:0;clip-path:polygon(50% 0,62% 38%,100% 50%,62% 62%,50% 100%,38% 62%,0 50%,38% 38%)}
@keyframes ibx-spark{0%{opacity:0;transform:translate(0,0) scale(0)}20%{opacity:1;transform:translate(calc(var(--dx)*.25),calc(var(--dy)*.25)) scale(calc(var(--s)*1.3)) rotate(40deg)}100%{opacity:0;transform:translate(var(--dx),var(--dy)) scale(0) rotate(180deg)}}
@keyframes ibx-dissolve{0%{opacity:1;filter:none}35%{opacity:.85;color:var(--ui-accent);filter:blur(0)}100%{opacity:0;filter:blur(3px);letter-spacing:.12em}}
@keyframes ibx-pop{40%{transform:scale(1.25)}100%{transform:scale(1)}}
@keyframes ibx-tick{to{stroke-dashoffset:0}}
@keyframes ibx-in{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}
@keyframes ibx-up{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
@keyframes ibx-bar{from{transform:scaleX(1)}to{transform:scaleX(0)}}
@keyframes ibx-draw{from{stroke-dashoffset:var(--len)}to{stroke-dashoffset:0}}
@keyframes ibx-glow{0%{filter:none}40%{filter:drop-shadow(0 0 8px color-mix(in srgb,var(--ui-accent) 55%,transparent))}100%{filter:none}}
@keyframes ibx-spin{to{transform:rotate(360deg)}}
@keyframes ibx-pulse{50%{opacity:.45}}
.ibx-desk{position:relative;display:grid;grid-template-columns:clamp(330px,27%,440px) minmax(0,1fr);height:100%;min-height:0;outline:none;font-size:13px;color:var(--ui-text-primary)}
.ibx-desk-list{display:flex;flex-direction:column;min-height:0;border-right:1px solid var(--ui-stroke-tertiary,var(--ui-stroke-secondary))}
.ibx-desk-head{display:flex;align-items:center;gap:8px;height:48px;padding:0 10px 0 16px;flex-shrink:0}
.ibx-desk-title{flex:1;display:flex;align-items:baseline;gap:8px;margin:0;font-size:15px;line-height:1}
.ibx-desk-count{font-family:var(--font-mono,monospace);font-size:12px;font-weight:400;font-style:normal;color:var(--ui-accent)}
.ibx-filters{display:flex;gap:2px;padding:0 10px 8px 12px;flex-shrink:0;overflow-x:auto;scrollbar-width:none;border-bottom:1px solid var(--ui-stroke-tertiary,var(--ui-stroke-secondary))}
.ibx-filter{display:inline-flex;align-items:baseline;gap:5px;height:24px;padding:0 8px;border-radius:6px;font-size:12px;white-space:nowrap;color:var(--ui-text-tertiary);transition:background 150ms ${EASE},color 150ms ${EASE}}
.ibx-filter:hover{color:var(--ui-text-primary);background:var(--chrome-action-hover)}
.ibx-filter[aria-selected=true]{color:var(--ui-text-primary);background:var(--chrome-action-hover);box-shadow:inset 0 -1.5px 0 var(--ui-accent)}
.ibx-filter .ibx-mono{font-size:10.5px;color:var(--ui-text-quaternary)}
.ibx-dlist{display:flex;flex-direction:column;padding:4px 0 56px}
.ibx-dgroup{display:flex;align-items:center;gap:4px;height:28px;padding:8px 16px 0;font-size:11px;color:var(--ui-text-quaternary);user-select:none}
.ibx-dgroup-toggle{width:100%;margin-top:6px;text-align:left;cursor:pointer;padding-left:12px}
.ibx-dgroup-toggle:hover{color:var(--ui-text-secondary)}
.ibx-dgroup-toggle[aria-expanded=true] .ibx-caret{transform:rotate(90deg)}
.ibx-drow{display:flex;align-items:center;gap:10px;height:32px;padding:0 14px 0 12px;border-left:2px solid transparent;cursor:pointer;transition:background 120ms ${EASE}}
.ibx-drow:hover{background:color-mix(in srgb,var(--chrome-action-hover) 60%,transparent)}
.ibx-drow[data-current]{background:var(--chrome-action-hover);border-left-color:var(--ui-accent)}
.ibx-drow .ibx-icon{height:16px}
.ibx-drow-title{min-width:0;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ui-text-secondary)}
.ibx-drow[data-unread] .ibx-drow-title{color:var(--ui-text-primary);font-weight:600}
.ibx-drow[data-muted] .ibx-drow-title{color:var(--ui-text-tertiary)}
.ibx-drow-kind{width:52px;flex-shrink:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:11.5px;color:var(--ui-text-quaternary)}
.ibx-drow-kind[data-tone=accent]{color:var(--ui-accent)}
.ibx-drow-kind[data-tone=warn]{color:#D0A215}
.ibx-drow-kind[data-tone=err]{color:var(--dt-destructive,#D14D41)}
.ibx-drow-age{min-width:34px;flex-shrink:0;white-space:nowrap;text-align:right;color:var(--ui-text-quaternary)}
.ibx-legend{display:flex;flex-wrap:wrap;gap:4px 12px;padding:8px 14px;flex-shrink:0;border-top:1px solid var(--ui-stroke-tertiary,var(--ui-stroke-secondary));font-size:11px;color:var(--ui-text-quaternary)}
.ibx-hint{display:inline-flex;align-items:center;gap:3px}
.ibx-hint>span:last-child{margin-left:2px}
.ibx-desk-side{display:flex;flex-direction:column;gap:12px;min-height:0;padding:12px 16px 16px;overflow:auto}
.ibx-card{border:1px solid var(--ui-stroke-tertiary,var(--ui-stroke-secondary));border-radius:10px;background:color-mix(in srgb,var(--ui-bg-elevated,transparent) 55%,transparent)}
.ibx-tasks-card{display:flex;flex-direction:column;flex-shrink:0;min-height:168px;max-height:40%;overflow:auto;padding:2px 6px 6px}
.ibx-tasks-card>.ibx-section{flex:1}
.ibx-well{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;min-height:110px;border-radius:7px;font-size:12px;color:var(--ui-text-tertiary);cursor:text;transition:background 150ms ${EASE}}
.ibx-well:hover{background:color-mix(in srgb,var(--chrome-action-hover) 50%,transparent)}
.ibx-well-line{font-family:'Victor Mono Title',var(--font-mono,monospace);color:var(--ui-text-quaternary)}
.ibx-tasks-card .ibx-section-bar{margin-top:2px}
.ibx-preview-card{flex:1;min-height:200px;overflow:auto}
.ibx-preview{display:flex;flex-direction:column;gap:14px;padding:16px 20px 24px;max-width:78ch}
.ibx-preview-head{display:flex;align-items:flex-start;gap:10px}
.ibx-preview-icon{margin-top:3px;font-size:16px}
.ibx-preview-titles{min-width:0;flex:1}
.ibx-preview-title{margin:0;font-size:17px;line-height:1.3;overflow-wrap:anywhere}
.ibx-preview-meta{margin:4px 0 0;font-size:12px;color:var(--ui-text-tertiary)}
.ibx-preview-actions{display:flex;flex-wrap:wrap;gap:6px}
.ibx-pbtn{display:inline-flex;align-items:center;gap:6px;height:28px;padding:0 6px 0 9px;border-radius:7px;font-size:12px;color:var(--ui-text-secondary);border:1px solid var(--ui-stroke-secondary);transition:background 150ms ${EASE},color 150ms ${EASE},transform 120ms ${EASE}}
.ibx-pbtn:hover,.ibx-pbtn[data-open]{background:var(--chrome-action-hover);color:var(--ui-text-primary)}
.ibx-pbtn:active{transform:scale(.97)}
.ibx-pbtn[data-primary]{background:var(--ui-accent);border-color:var(--ui-accent);color:var(--ui-bg-elevated,#100F0F)}
.ibx-pbtn[data-primary]:hover{background:color-mix(in srgb,var(--ui-accent) 88%,white)}
.ibx-pbtn [data-slot=kbd],.ibx-pbtn kbd{margin-left:2px;opacity:.75}
.ibx-ask{padding:10px 14px;border-left:2px solid var(--ui-accent);border-radius:0 8px 8px 0;background:color-mix(in srgb,var(--ui-accent) 8%,transparent);font-size:14px;line-height:1.5;overflow-wrap:anywhere}
/* Answering in the reading pane. The controls are the popover's, so an option looks the same on
   both surfaces; only the seam is the page's own (a hairline above, no panel border). */
.ibx-panswer{display:flex;flex-direction:column;gap:9px;padding-top:12px;border-top:1px solid var(--ui-stroke-secondary)}
.ibx-latest{display:flex;flex-direction:column;gap:6px}
.ibx-latest-label{font-size:11px;color:var(--ui-text-quaternary)}
.ibx-latest-body{font-size:13px;line-height:1.6;color:var(--ui-text-secondary)}
@media (max-width:860px){.ibx-desk{grid-template-columns:1fr}.ibx-desk-side{display:none}}
@media (prefers-reduced-motion:reduce){.ibx-desk *,.ibx-pane *,.ibx-chip{animation:none!important;transition:none!important}}
`

export default {
  id: ID,
  name: 'Inbox',
  register(ctx) {
    pluginCtx = ctx
    const style = document.createElement('style')
    style.dataset.plugin = ID
    style.textContent = STYLES
    document.head.append(style)
    ctx.onDispose?.(() => style.remove())
    // The chip is always mounted: it is the count, the notification owner and the
    // pane's toggle. The pane contribution and the two other doors follow in boot().
    ctx.register({ id: 'chip', area: 'statusBar.right', order: 120, render: () => jsx(InboxChip, {}) })
    ctx.register({ id: 'watcher', area: 'titleBar.right', order: 999, render: () => jsx(InboxWatcher, {}) })
    ctx.register({ id: 'page', area: ROUTES_AREA, title: 'Inbox', data: { path: PAGE_PATH }, render: () => jsx(InboxPage, {}) })
    registerNav(0)
    boot(ctx)
  }
}
