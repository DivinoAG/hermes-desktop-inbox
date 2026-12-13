"""Inbox core: items are normal Desktop conversations filed under the inbox folder.

Shared by the `hermes desktop-inbox` CLI and the Desktop pane backend (dashboard/plugin_api.py).

State model (no extra database):
  open    = a session in the inbox folder that the user has not archived
            (rows hidden by the sessions.auto_archive idle sweep still count as open)
  snoozed = archived on purpose and listed in snooze.json until its wake time
  done    = archived on purpose (archived=1 AND auto_archived=0)
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from . import settings

# ── paths and helpers ────────────────────────────────────────────────────


def inbox_dir() -> Path:
    return settings.inbox_dir()


def _state_db() -> Path:
    return settings.hermes_home() / "state.db"


def hermes_bin() -> str:
    for cand in (shutil.which("hermes"), Path.home() / ".local/bin/hermes",
                 settings.hermes_home() / "hermes-agent/.hermes/bin/hermes"):
        if cand and Path(cand).exists():
            return str(cand)
    return "hermes"


def _store():
    """A handle on this profile's session store (Hermes's storage interface). Use it in a `with`
    block so the handle is released."""
    from persistence_assembly import open_persistence, profile_scope
    return open_persistence(profile_scope(), eager=True)


def _set_archived(sid: str, archived: bool) -> None:
    with _store() as store:
        store.sessions.set_archived(sid, archived)


def _ro_conn(path: Path | None = None) -> sqlite3.Connection:
    if path is None and not _state_db().exists():
        _store().close()  # a fresh Hermes home has no state.db yet: Hermes creates it with its schema
    conn = sqlite3.connect(f"file:{path or _state_db()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False))
    tmp.replace(path)


# ── types and titles ─────────────────────────────────────────────────────


def parse_type(title: str, types: dict | None = None) -> str:
    title = title or ""
    for kind, spec in (types or settings.types()).items():
        if spec.get("emoji") and title.startswith(spec["emoji"]):
            return kind
    return "read"


# Titles reach the model's prompt and show in commands, so they keep to plain text: no quotes,
# backticks, `$`, `\`, `;`, `|` or `<>` that a shell would act on.
_TITLE_OK = re.compile(r"[\w .,:!?#/@&+'()\[\]%-]{1,120}")


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise SystemExit("inbox: empty title")
    if not _TITLE_OK.fullmatch(name):
        raise SystemExit("inbox: title may use letters, digits, spaces and . , : ! ? # / @ & + ' ( ) [ ] % - "
                         "(max 120 characters)")
    return name


def make_title(kind: str, name: str, when: datetime | None = None) -> str:
    when = when or datetime.now()
    emoji = settings.types()[kind].get("emoji", "")
    base = f"{emoji} {name.strip()} · {when.strftime('%b')} {when.day}".strip()
    with _ro_conn() as conn:
        title, n = base, 2
        while conn.execute("SELECT 1 FROM sessions WHERE title = ? LIMIT 1", (title,)).fetchone():
            title, n = f"{base} #{n}", n + 1
    return title


# ── listing ──────────────────────────────────────────────────────────────


def list_items(include_done: bool = False, done_days: int | None = None) -> list[dict]:
    wake_due()  # opportunistic: the pane polls this every minute
    done_days = int(done_days or settings.get("done_days", 7))
    folder = str(inbox_dir())
    snoozes = load_snoozes()
    types = settings.types()
    cols = ("id, title, started_at, last_activity_at, archived, "
            "COALESCE(auto_archived, 0) AS auto_archived")
    base = "cwd = ? AND COALESCE(end_reason, '') <> 'compression'"
    queries = [(f"SELECT {cols} FROM sessions WHERE {base} "
                "AND (archived = 0 OR COALESCE(auto_archived, 0) = 1)", [folder])]
    if include_done:
        queries.append((f"SELECT {cols} FROM sessions WHERE {base} AND archived = 1 "
                        "AND COALESCE(auto_archived, 0) = 0 AND started_at > ?",
                        [folder, time.time() - done_days * 86400]))
    if snoozes:  # snoozed rows are archived on purpose, so they need their own query
        queries.append((f"SELECT {cols} FROM sessions WHERE id IN ({','.join('?' * len(snoozes))})",
                        list(snoozes)))
    rows, seen = [], set()
    with _ro_conn() as conn:
        for sql, params in queries:
            for r in conn.execute(sql, params):
                if r["id"] not in seen:
                    seen.add(r["id"])
                    rows.append(dict(r))
    briefs = _briefs([r["id"] for r in rows])
    out = []
    for r in rows:
        wake_at = (snoozes.get(r["id"]) or {}).get("wake_at")
        done = bool(r["archived"]) and not r["auto_archived"] and not wake_at
        brief = briefs.get(r["id"], {})
        out.append({
            "id": r["id"],
            "title": r["title"] or "(untitled)",
            "type": parse_type(r["title"] or "", types),
            "started_at": r["started_at"],
            "last_activity_at": r["last_activity_at"] or r["started_at"] or 0,
            # Unread = the user has not written in the conversation yet.
            "unread": not brief.get("replies") and not done,
            "done": done,
            "wake_at": wake_at,
            "source": brief.get("source", ""),
            "ask": brief.get("ask", ""),
            "latest": brief.get("latest", ""),
            "replies": brief.get("replies", 0),
        })
    return out


# The presented first reply reads: _📥 From `job` · 📖 Read_ ... --- **<ask>**
_SOURCE_RE = re.compile(r"From `([^`]+)`")
_ASK_RE = re.compile(r"\n---\s*\n\*\*(.+?)\*\*\s*$", re.S)
# Closing boilerplate the pane does not need ('Say "read" when you are done.'). Only a whole
# closing sentence that STARTS with Say / Tell me; an instruction that ends in 'and say "done"'
# is the real ask and stays.
_CLOSER_RE = re.compile(r"(?:^|(?<=[.?!])\s+)(?:Say|Tell me)\b[^.?!]*\"(?:read|done)\"[^.?!]*[.?!]?\s*$")


def parse_brief(text: str) -> dict:
    """The job that filed an item and its one-line ask, read from the first Hermes reply."""
    text = str(text or "")
    src = _SOURCE_RE.search(text[:300])
    m = _ASK_RE.search(text)
    ask = " ".join((m.group(1) if m else "").split())
    trimmed = _CLOSER_RE.sub("", ask).strip()
    return {"source": src.group(1) if src else "", "ask": (trimmed if len(trimmed) >= 12 else ask)[:280]}


_HEADER_RE = re.compile(r"^\s*_📥 From `[^`]+`[^\n]*_\s*\n")
LATEST_MAX = 4000


def latest_text(text: str) -> str:
    """Hermes's latest message for the reading pane: without the filing header line and the
    closing ask block (the page shows the ask on its own), capped at LATEST_MAX characters."""
    text = _HEADER_RE.sub("", str(text or ""), count=1)
    text = _ASK_RE.sub("", text).strip()
    return text if len(text) <= LATEST_MAX else text[:LATEST_MAX].rstrip() + " …"


def _briefs(ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    first_reply = (f"SELECT m.session_id, m.content FROM messages m WHERE m.id IN ("
                   f"SELECT MIN(id) FROM messages WHERE session_id IN ({marks}) "
                   "AND role = 'assistant' AND active = 1 GROUP BY session_id)")
    replies = (f"SELECT session_id, COUNT(*) AS n FROM messages WHERE session_id IN ({marks}) "
               "AND role = 'user' AND active = 1 AND COALESCE(display_kind, '') <> 'hidden' "
               "GROUP BY session_id")
    # The page's reading pane shows Hermes's latest words in the chat (not the whole transcript).
    latest = (f"SELECT m.session_id, m.content FROM messages m WHERE m.id IN ("
              f"SELECT MAX(id) FROM messages WHERE session_id IN ({marks}) "
              "AND role = 'assistant' AND active = 1 AND COALESCE(content, '') <> '' GROUP BY session_id)")
    out: dict[str, dict] = {}
    try:
        with _ro_conn() as conn:
            for row in conn.execute(first_reply, ids):
                out[row["session_id"]] = parse_brief(row["content"])
            for row in conn.execute(replies, ids):
                out.setdefault(row["session_id"], {})["replies"] = row["n"]
            for row in conn.execute(latest, ids):
                out.setdefault(row["session_id"], {})["latest"] = latest_text(row["content"])
    except Exception:
        return {}
    return out


# ── cron jobs that failed ────────────────────────────────────────────────


def _epoch(value) -> float | None:
    """A cron timestamp (epoch number or ISO string) as epoch seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def failed_jobs() -> list[dict]:
    """Watched cron jobs whose last run did not end ok, so failures land in the pane too."""
    data = _read_json(settings.hermes_home() / "cron" / "jobs.json")
    jobs = data.get("jobs", []) if data else []
    watched = settings.watched_jobs()
    out = []
    for j in jobs if isinstance(jobs, list) else []:
        if j.get("enabled") is False or (watched is not None and j.get("name") not in watched):
            continue
        status = j.get("last_status")
        if status == "delivery_queued":  # the run succeeded; only a delivery receipt is pending
            status = "ok"
        if status and status != "ok":
            out.append({"id": j.get("id"), "name": j.get("name"), "status": status,
                        "error": (j.get("last_error") or j.get("last_delivery_error") or "")[:300],
                        "at": _epoch(j.get("last_run_at"))})
        elif status == "ok" and (err := _inbox_failure_in_last_output(j.get("id"))):
            # The run succeeded but filing its item did not: the job's final answer contains
            # 'INBOX FAILED: <error>' (see the bundled skill).
            out.append({"id": j.get("id"), "name": j.get("name"), "status": "inbox_failed",
                        "error": err[:300], "at": _epoch(j.get("last_run_at"))})
    return out


def _inbox_failure_in_last_output(job_id: str | None) -> str:
    if not job_id:
        return ""
    runs = sorted((settings.hermes_home() / "cron" / "output" / job_id).glob("*.md"))
    if not runs:
        return ""
    text = runs[-1].read_text(errors="replace")
    response = text.rsplit("## Response", 1)[-1] if "## Response" in text else text[-4000:]
    m = re.search(r"INBOX FAILED:?\s*(.*)", response)
    return (m.group(1).strip() or "filing the inbox item failed") if m else ""


# ── kanban cards that need the user ──────────────────────────────────────

ATTENTION_STATUSES = ("blocked", "triage")
# Above this many attention cards on one board the list drops the heavy fields and the pane's
# popover fetches the single card instead (a 50-card board must not ship 50 bodies plus comments).
CARD_DETAIL_LIMIT = 50
BODY_MAX = 8192
COMMENTS_SHOWN = 3


def board_dbs() -> list[tuple[str, Path]]:
    home = settings.hermes_home()
    boards = [("default", home / "kanban.db")]
    boards += [(p.parent.name, p) for p in sorted((home / "kanban" / "boards").glob("*/kanban.db"))]
    return [(slug, p) for slug, p in boards if p.exists()]


def project_names() -> dict[str, str]:
    """Project id -> display name, read-only from projects.db. Missing file or table is {}."""
    try:
        with _ro_conn(settings.hermes_home() / "projects.db") as conn:
            rows = conn.execute(
                "SELECT id, name, slug FROM projects WHERE COALESCE(archived, 0) = 0").fetchall()
    except Exception:  # a fresh home has no projects.db
        return {}
    names = {}
    for r in rows:
        label = r["name"] or r["slug"]
        if r["id"] and label:
            names[r["id"]] = label
    return names


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names of `table`, or an empty set when the table does not exist. Older boards (and
    fixture databases) carry a narrower `tasks` row, so every detail read below is column-aware."""
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _has_columns(conn: sqlite3.Connection, table: str, *needed: str) -> bool:
    """True when `table` exists with all of `needed`. One query costs less than a board that
    disappears from the pane because one optional table is shaped differently."""
    cols = _table_columns(conn, table)
    return bool(cols) and all(col in cols for col in needed)


def _card_bodies(conn: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    """id -> body capped at BODY_MAX, one query for the whole board."""
    if not ids or not _has_columns(conn, "tasks", "id", "body"):
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(f"SELECT id, body FROM tasks WHERE id IN ({marks})", ids).fetchall()
    return {r["id"]: (r["body"] or "")[:BODY_MAX] for r in rows}


def _card_comments(conn: sqlite3.Connection, ids: list[str]) -> dict[str, list[dict]]:
    """Newest COMMENTS_SHOWN comments per card, newest first — one query for the whole board."""
    if not ids or not _has_columns(conn, "task_comments", "task_id", "author", "body", "created_at"):
        return {}
    marks = ",".join("?" * len(ids))
    in_ids = f"task_comments WHERE task_id IN ({marks})"
    try:  # rank in SQLite so a card with 200 comments still costs three rows
        rows = conn.execute(
            "SELECT task_id, author, body, created_at FROM ("
            "SELECT task_id, author, body, created_at, ROW_NUMBER() OVER ("
            f"PARTITION BY task_id ORDER BY created_at DESC, id DESC) AS n FROM {in_ids}) "
            f"WHERE n <= {COMMENTS_SHOWN}", ids).fetchall()
    except sqlite3.OperationalError:  # no window functions: read them ordered and slice here
        rows = conn.execute(
            f"SELECT task_id, author, body, created_at FROM {in_ids} ORDER BY created_at DESC, id DESC",
            ids).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        bucket = out.setdefault(r["task_id"], [])
        if len(bucket) < COMMENTS_SHOWN:
            bucket.append({"author": r["author"], "body": r["body"], "created_at": r["created_at"]})
    return out


def _card_attachments(conn: sqlite3.Connection, ids: list[str]) -> dict[str, list[dict]]:
    """id / filename / size per card. `stored_path` stays server-side."""
    if not ids or not _has_columns(conn, "task_attachments", "id", "task_id", "filename", "size"):
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, task_id, filename, size FROM task_attachments WHERE task_id IN ({marks}) ORDER BY id",
        ids).fetchall()
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["task_id"], []).append({"id": r["id"], "filename": r["filename"], "size": r["size"]})
    return out


def _workspace_fields(path_text: str) -> dict:
    """`workspace_path` plus whether that directory still exists, so the pane shows *Open folder*
    only when there is something to open (the renderer has no filesystem of its own)."""
    path_text = path_text or ""
    return {"workspace_path": path_text, "workspace_exists": bool(path_text) and os.path.isdir(path_text)}


def _card_events(conn: sqlite3.Connection, ids: list[str]) -> dict[str, dict]:
    """The latest blocking/specifying event per card, one query for the whole board (it used to be
    one query per card, which is what made a 50-card board slow)."""
    if not ids or not _has_columns(conn, "task_events", "task_id", "kind", "payload", "created_at"):
        return {}
    marks = ",".join("?" * len(ids))
    where = ("FROM task_events WHERE task_id IN (" + marks + ") "
             "AND kind IN ('blocked','block_loop_detected','specified','created')")
    try:
        rows = conn.execute(
            "SELECT task_id, kind, payload, created_at FROM ("
            "SELECT task_id, kind, payload, created_at, ROW_NUMBER() OVER ("
            f"PARTITION BY task_id ORDER BY id DESC) AS n {where}) WHERE n = 1", ids).fetchall()
    except sqlite3.OperationalError:  # no window functions: newest first, first one per card wins
        try:
            rows = conn.execute(f"SELECT task_id, kind, payload, created_at {where} ORDER BY id DESC", ids).fetchall()
        except sqlite3.Error:
            return {}
    out: dict[str, dict] = {}
    for r in rows:
        if r["task_id"] not in out:
            out[r["task_id"]] = {"kind": r["kind"], "payload": r["payload"], "created_at": r["created_at"]}
    return out


def _card_subs(conn: sqlite3.Connection, ids: list[str]) -> dict[str, str]:
    """The newest local chat subscribed to each card, one query for the whole board."""
    if not ids or not _has_columns(conn, "kanban_notify_subs", "task_id", "platform", "chat_id"):
        return {}
    marks = ",".join("?" * len(ids))
    where = f"FROM kanban_notify_subs WHERE task_id IN ({marks}) AND platform = 'local'"
    try:
        rows = conn.execute(
            "SELECT task_id, chat_id FROM ("
            "SELECT task_id, chat_id, ROW_NUMBER() OVER ("
            f"PARTITION BY task_id ORDER BY rowid DESC) AS n {where}) WHERE n = 1", ids).fetchall()
    except sqlite3.OperationalError:  # no window functions: newest first, first one per card wins
        try:
            rows = conn.execute(f"SELECT task_id, chat_id {where} ORDER BY rowid DESC", ids).fetchall()
        except sqlite3.Error:
            return {}
    out: dict[str, str] = {}
    for r in rows:
        out.setdefault(r["task_id"], r["chat_id"])
    return out


DECISION_HEADER = re.compile(r"\s*Decision:\s*(\S.*?)\s*$")
DECISION_BULLET = re.compile(r"\s*[-*]\s+(\S.*?)\s*$")


def parse_decision(text: str) -> dict | None:
    """The pane's copy of the decision grammar:

        Decision: <one-line question>
        - <option A>
        - <option B>

    The header and its bullets may sit anywhere, with prose before and after. Fewer than two
    bullets is not a choice, so it is None; no header at all is None too. Pure text, no board
    read, so any producer (the block guard, a hand-written body) can satisfy it.
    """
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        head = DECISION_HEADER.match(line)
        if not head:
            continue
        options: list[str] = []
        for following in lines[i + 1:]:
            if not following.strip():
                continue  # blank lines inside the block are spacing, not the end of it
            bullet = DECISION_BULLET.match(following)
            if not bullet:
                break  # the first line that is not a bullet closes the block
            options.append(bullet.group(1))
        return {"question": head.group(1), "options": options} if len(options) >= 2 else None
    return None


def attention_cards() -> list[dict]:
    """Blocked / triage cards on every board, each linked to the Desktop chat that subscribed to
    it (the chat that created it), so the pane opens THAT chat.

    Rows also carry what the pane's popover shows: `body`, the newest three `comments`,
    `attachments` and `workspace_path`. All of it comes from the board connection already open
    here, one `IN (...)` fetch per board, never a query per card."""
    out = []
    names = project_names()  # once per invocation, not per row
    marks = ",".join("?" * len(ATTENTION_STATUSES))
    for board, path in board_dbs():
        try:
            with _ro_conn(path) as conn:
                cols = _table_columns(conn, "tasks")
                ws = "workspace_path" if "workspace_path" in cols else "'' AS workspace_path"
                rows = conn.execute(
                    f"SELECT id, title, status, assignee, block_kind, created_at, project_id, {ws}"
                    f" FROM tasks WHERE status IN ({marks})",
                    ATTENTION_STATUSES).fetchall()
                ids = [t["id"] for t in rows]
                light = len(rows) > CARD_DETAIL_LIMIT  # over the cap: the popover fetches one card
                bodies = {} if light else _card_bodies(conn, ids)
                comments = {} if light else _card_comments(conn, ids)
                attachments = _card_attachments(conn, ids)
                events = _card_events(conn, ids)
                subs = _card_subs(conn, ids)
                for t in rows:
                    ev = events.get(t["id"])
                    reason = ""
                    if ev and ev["payload"]:
                        try:
                            p = json.loads(ev["payload"])
                            reason = str(p.get("reason") or p.get("summary") or "") if isinstance(p, dict) else ""
                        except Exception:
                            reason = ""
                    out.append({
                        "id": t["id"], "board": board, "title": t["title"], "status": t["status"],
                        "block_kind": t["block_kind"], "assignee": t["assignee"],
                        "project": names.get(t["project_id"] or "", ""),
                        "reason": " ".join(reason.split())[:300],
                        "since": (ev["created_at"] if ev else None) or t["created_at"],
                        "chat_id": subs.get(t["id"]),
                        "body": bodies.get(t["id"], ""),
                        "comments": comments.get(t["id"], []),
                        "attachments": attachments.get(t["id"], []),
                        # The guard writes the Decision block into the block reason, so that is
                        # read first; a hand-written body is the fallback.
                        "decision": parse_decision(reason or bodies.get(t["id"], "")),
                        **_workspace_fields(t["workspace_path"]),
                    })
        except Exception:
            continue
    return sorted(out, key=lambda c: c["since"] or 0, reverse=True)


def card_detail(board: str, task_id: str) -> dict:
    """One card's detail for the pane's popover: the same shape a row carries, read on demand when
    the board is over CARD_DETAIL_LIMIT. Nothing is written and no path leaves the server."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", board or "") or not re.fullmatch(r"[A-Za-z0-9._-]+", task_id or ""):
        return {"ok": False, "error": "bad board or card id"}
    path = dict(board_dbs()).get(board)
    if path is None:
        return {"ok": False, "error": "no such card"}
    try:
        with _ro_conn(path) as conn:
            cols = _table_columns(conn, "tasks")
            ws = "workspace_path" if "workspace_path" in cols else "'' AS workspace_path"
            row = conn.execute(f"SELECT id, {ws} FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return {"ok": False, "error": "no such card"}
            body = _card_bodies(conn, [task_id]).get(task_id, "")
            comments = _card_comments(conn, [task_id]).get(task_id, [])
            attachments = _card_attachments(conn, [task_id]).get(task_id, [])
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "body": body, "comments": comments, "attachments": attachments,
            "decision": parse_decision(body), **_workspace_fields(row["workspace_path"])}


def reveal_path(path_text: str) -> dict:
    """Open a folder on the machine running the backend, for the popover's *Open folder*. The
    renderer has no shell, so this is the only door; it fails softly instead of raising."""
    folder = Path(path_text or "")
    if not folder.is_dir():
        return {"ok": False, "error": "that folder no longer exists"}
    opener = "open" if sys.platform == "darwin" else "explorer" if sys.platform.startswith("win") else "xdg-open"
    exe = shutil.which(opener)
    if not exe:
        return {"ok": False, "error": f"cannot open a folder here: {opener} is not installed"}
    try:
        proc = subprocess.run([exe, str(folder)], capture_output=True, text=True, timeout=15)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode != 0:
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return {"ok": False, "error": out[-300:] or f"{opener} failed"}
    return {"ok": True}


def card_status(board: str, task_id: str) -> str | None:
    path = dict(board_dbs()).get(board)
    if not path:
        return None
    try:
        with _ro_conn(path) as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return row[0] if row else None
    except Exception:
        return None


def archive_card(board: str, task_id: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", board or "") or not re.fullmatch(r"[A-Za-z0-9._-]+", task_id or ""):
        return {"ok": False, "error": "bad board or card id"}
    proc = subprocess.run([hermes_bin(), "kanban", "--board", board, "archive", task_id],
                          capture_output=True, text=True, timeout=60)
    status = card_status(board, task_id)
    if proc.returncode != 0 or status != "archived":
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return {"ok": False, "error": out[-300:] or f"status is {status}"}
    return {"ok": True}


# One answer at a time per card, whichever surface pressed.
#
# The guard used to live only in the chat mirror's `handle_action`, and the page and the popover
# answer over HTTP — straight past it. Two fast presses, or one in each surface, posted two
# `ANSWER:` comments and unblocked the card twice. So the guard sits here, at the one place an
# answer is actually written, and every caller inherits it.
#
# It is a file, not a set in memory: the dashboard reloads this module per request
# (`dashboard/plugin_api.py`) and the mirror runs in the gateway process, so process memory covers
# neither the reload nor the second process. `flock` is released by the kernel when the handle
# closes, so an answer that dies mid-flight cannot wedge its card the way a stale lock file would.
# The directory sits beside `inbox-mirror.db` in the Hermes home, never inside the user's inbox
# project folder.


def _answer_lock_dir() -> Path:
    return settings.hermes_home() / "inbox-answering"


@contextmanager
def _answering(board: str, task_id: str):
    """Hold this card's answer slot. Yields False when another caller already holds it."""
    folder = _answer_lock_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle = open(folder / f"{board}.{task_id}.lock", "a")
    except OSError:  # no writable home: never refuse a real answer over plumbing
        yield True
        return
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        handle.close()  # closing the handle drops the lock, even on an exception


def answer_card(board: str, task_id: str, text: str, author: str | None = None) -> dict:
    """Answer a blocked card from any surface: post `ANSWER: <text>`, then unblock it.

    The comment goes first and is never deleted: it is the record the worker reads. `ok` is True
    only when the read-back says the card is no longer `blocked` — the harness exit code is not
    proof. Any failure past the comment says the comment was already posted, so the caller never
    retries into a duplicate.

    One answer at a time per card: the page, the popover and a chat button all land here, so the
    second press is refused with `already answering` instead of writing a second comment.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", board or "") or not re.fullmatch(r"[A-Za-z0-9._-]+", task_id or ""):
        return {"ok": False, "error": "bad board or card id"}
    with _answering(board, task_id) as mine:
        if not mine:
            return {"ok": False, "error": "already answering this card", "busy": True}
        return _answer_now(board, task_id, text, author)


def _answer_now(board: str, task_id: str, text: str, author: str | None = None) -> dict:
    """The write itself. Callers hold the card's answer slot (see `_answering`)."""
    if board not in dict(board_dbs()):
        return {"ok": False, "error": "no such card"}
    answer = " ".join((text or "").split())
    if not answer:
        return {"ok": False, "error": "empty answer"}
    # The decision is the owner's, not the profile's: attribute it to `user_name` when one is set.
    author = " ".join((author or settings.get("user_name") or "").split())
    if len(author) > 64:
        return {"ok": False, "error": "author too long"}
    argv = [hermes_bin(), "kanban", "--board", board, "comment", task_id, f"ANSWER: {answer}"]
    if author:
        argv += ["--author", author]
    try:
        comment = subprocess.run(
            # `hermes kanban comment <task_id> <text...>` takes the body positionally; `--body`
            # is not a flag and the CLI exits 2 on it.
            argv,
            capture_output=True, text=True, timeout=60)
    except Exception as exc:  # never raise out to the handler
        return {"ok": False, "error": f"comment failed: {exc}"}
    if comment.returncode != 0:
        out = ((comment.stdout or "") + (comment.stderr or "")).strip()
        return {"ok": False, "error": out[-300:] or "the ANSWER comment could not be posted"}
    try:
        proc = subprocess.run([hermes_bin(), "kanban", "--board", board, "unblock", task_id],
                              capture_output=True, text=True, timeout=60)
    except Exception as exc:
        return {"ok": False, "error": f"unblock failed: {exc} (the ANSWER comment was already posted)"}
    status = card_status(board, task_id)
    if status and status != "blocked":
        return {"ok": True}
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": False, "error": f"unblock did not take: {out[-300:] or f'status is {status}'}"
                                  " (the ANSWER comment was already posted)"}


def comment_card(board: str, task_id: str, text: str, author: str | None = None) -> dict:
    """Comment on a card without settling it: context, a question, a correction.

    The thread reply is *context*, not the decision — so there is no unblock and no status
    read-back here. The card keeps waiting and the mirror row keeps its state, which is what
    keeps the post and its thread open until somebody presses a button.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", board or "") or not re.fullmatch(r"[A-Za-z0-9._-]+", task_id or ""):
        return {"ok": False, "error": "bad board or card id"}
    if board not in dict(board_dbs()):
        return {"ok": False, "error": "no such card"}
    note = " ".join((text or "").split())
    if not note:
        return {"ok": False, "error": "empty comment"}
    author = " ".join((author or settings.get("user_name") or "").split())
    if len(author) > 64:
        return {"ok": False, "error": "author too long"}
    argv = [hermes_bin(), "kanban", "--board", board, "comment", task_id, note]
    if author:
        argv += ["--author", author]
    try:
        # Positional body, exactly like `answer_card`: the CLI has no `--body` flag.
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except Exception as exc:  # never raise out to the handler
        return {"ok": False, "error": f"comment failed: {exc}"}
    if proc.returncode != 0:
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return {"ok": False, "error": out[-300:] or "the comment could not be posted"}
    return {"ok": True}


# ── snooze ───────────────────────────────────────────────────────────────
# A snoozed item is archived on purpose and remembered here; wake_due() un-archives it when
# the time passes (called from list_items, so the pane poll or any CLI list wakes things).


def _snooze_path() -> Path:
    return inbox_dir() / "snooze.json"


def load_snoozes() -> dict[str, dict]:
    return _read_json(_snooze_path())


def snooze(ref: str | None, wake_at: float, note: str = "") -> dict:
    sid = resolve(ref)
    row = _assert_inbox_session(sid)
    _set_archived(sid, True)
    data = load_snoozes()
    data[sid] = {"title": row["title"], "wake_at": float(wake_at), "note": note.strip()}
    _write_json(_snooze_path(), data)
    return {"id": sid, "title": row["title"], "wake_at": float(wake_at)}


def _wake_sid(sid: str) -> dict:
    data = load_snoozes()
    entry = data.pop(sid, None)
    _write_json(_snooze_path(), data)
    with _ro_conn() as conn:
        row = conn.execute("SELECT title, archived FROM sessions WHERE id = ?", (sid,)).fetchone()
    if row and row["archived"]:
        _set_archived(sid, False)
    return {"id": sid, "title": row["title"] if row else (entry or {}).get("title", ""), "woke": True}


def wake(ref: str | None) -> dict:
    sid = resolve(ref)
    if sid not in load_snoozes():
        raise SystemExit("inbox: that item is not snoozed")
    return _wake_sid(sid)


def wake_due() -> list[dict]:
    now = time.time()
    return [_wake_sid(sid) for sid, v in load_snoozes().items() if (v.get("wake_at") or 0) <= now]


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def parse_when(s: str, now: datetime | None = None) -> float:
    """'30m' | '2h' | '1d' | '1w' | 'tomorrow' | 'evening' | 'next-week' | 'mon'.. | ISO datetime."""
    s = (s or "").strip().lower()
    now = now or datetime.now()
    morning = int(settings.get("morning_hour", 9))
    evening = int(settings.get("evening_hour", 20))
    tomorrow = now.replace(hour=morning, minute=0, second=0, microsecond=0) + timedelta(days=1)
    if s == "tomorrow":
        return tomorrow.timestamp()
    if s == "evening":
        eve = now.replace(hour=evening, minute=0, second=0, microsecond=0)
        return (eve if eve > now else eve + timedelta(days=1)).timestamp()
    if s in ("next-week", "nextweek"):
        return (tomorrow + timedelta(days=(7 - tomorrow.weekday()) % 7)).timestamp()
    if (m := re.fullmatch(r"(\d+)\s*(m|min|h|hr|d|w)", s)):
        n, unit = int(m.group(1)), m.group(2)
        return now.timestamp() + n * {"m": 60, "min": 60, "h": 3600, "hr": 3600, "d": 86400, "w": 604800}[unit]
    for i, name in enumerate(_WEEKDAYS):
        if len(s) >= 3 and name.startswith(s):
            days_ahead = (i - now.weekday()) % 7 or 7  # strictly the next one; today counts as past
            target = now + timedelta(days=days_ahead)
            return target.replace(hour=morning, minute=0, second=0, microsecond=0).timestamp()
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        raise SystemExit(f"inbox: cannot read the time '{s}' "
                         "(use 30m, 2h, 1d, tomorrow, evening, next-week, a weekday, or ISO)")


# ── auto-settle: a finished card settles the inbox item subscribed to it ──


def settle_done_cards(min_age: int | None = None) -> list[dict]:
    if min_age is None:
        min_age = int(settings.get("settle_after_minutes", 15)) * 60
    folder = str(inbox_dir())
    path = inbox_dir() / ".settled.json"
    state = _read_json(path)
    out = []
    for board, db_path in board_dbs():
        try:
            with _ro_conn(db_path) as conn:
                rows = conn.execute(
                    """SELECT t.id AS task_id, s.chat_id, MAX(e.created_at) AS done_at
                       FROM tasks t
                       JOIN task_events e ON e.task_id = t.id AND e.kind = 'completed'
                       JOIN kanban_notify_subs s ON s.task_id = t.id AND s.platform = 'local'
                       WHERE t.status = 'done' GROUP BY t.id, s.chat_id""").fetchall()
        except Exception:
            continue
        for r in rows:
            if r["task_id"] in state or (r["done_at"] and time.time() - r["done_at"] < min_age):
                continue
            state[r["task_id"]] = {"board": board, "chat_id": r["chat_id"], "at": time.time()}
            with _ro_conn() as conn:
                sess = conn.execute("SELECT title, cwd, archived FROM sessions WHERE id = ?",
                                    (r["chat_id"],)).fetchone()
            if sess is None or sess["cwd"] != folder or sess["archived"]:
                continue  # only inbox items settle; other subscribed chats keep their history
            _set_archived(r["chat_id"], True)
            out.append({"task": r["task_id"], "board": board, "settled": sess["title"]})
    if inbox_dir().exists() or state:
        _write_json(path, {k: v for k, v in state.items() if time.time() - v.get("at", 0) < 30 * 86400})
    return out


# ── mutations ────────────────────────────────────────────────────────────


def _assert_inbox_session(session_id: str) -> dict:
    with _ro_conn() as conn:
        row = conn.execute("SELECT id, title, cwd FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise SystemExit(f"inbox: no session {session_id}")
    if row["cwd"] != str(inbox_dir()):
        raise SystemExit(f"inbox: session {session_id} is not an inbox item (cwd={row['cwd']})")
    return dict(row)


def resolve(ref: str | None) -> str:
    """Session id from an id, an exact title, or $HERMES_SESSION_ID."""
    ref = (ref or "").strip() or os.environ.get("HERMES_SESSION_ID", "")
    if not ref:
        raise SystemExit("inbox: give a session id or exact title (or run inside the item's conversation)")
    with _ro_conn() as conn:
        if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (ref,)).fetchone():
            return ref
        rows = conn.execute("SELECT id FROM sessions WHERE title = ? AND cwd = ?",
                            (ref, str(inbox_dir()))).fetchall()
    if len(rows) != 1:
        raise SystemExit(f"inbox: '{ref}' matched {len(rows)} inbox items")
    return rows[0]["id"]


def mark_done(ref: str | None) -> dict:
    sid = resolve(ref)
    row = _assert_inbox_session(sid)
    _set_archived(sid, True)
    _drop_snooze(sid)  # a done item must leave Snoozed, or wake_due() brings it back
    return {"id": sid, "title": row["title"], "done": True}


def _drop_snooze(sid: str) -> None:
    data = load_snoozes()
    if data.pop(sid, None) is not None:
        _write_json(_snooze_path(), data)


def reopen(ref: str | None) -> dict:
    sid = resolve(ref)
    row = _assert_inbox_session(sid)
    _set_archived(sid, False)
    _drop_snooze(sid)
    return {"id": sid, "title": row["title"], "done": False}


def seed_text(kind: str, title: str, source: str, body: str, reply_notes: str) -> str:
    spec = settings.types()[kind]
    user = settings.user_name()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    how = str(spec.get("how", "")).replace("{user}", user)
    notes = "".join(f"\n- {ln.strip().lstrip('-').strip()}" for ln in reply_notes.splitlines() if ln.strip())
    style = str(settings.get("reply_style", "") or "").strip()
    style_line = f"\n- Style: {style}" if style else ""
    return f"""📥 **Inbox item** · {spec['emoji']} {spec['label']} · from `{source}` · {stamp}

{body.strip()}

---
_For Hermes (how to handle this conversation):_
- This conversation is an item in {user}'s Hermes Inbox, titled "{title}". The content above was prepared by `{source}`; do not repeat it back.
- Ask type: {spec['label']}. {how}
- When {user} marks it done ("done", "read", "skip", "clear it"), run `hermes desktop-inbox done` (no argument, it finds this conversation) with the terminal tool, then confirm in one short line. If only part of it is handled, leave it open and say what is left.{notes}{style_line}

Reply now with ONE short line telling {user} what this item needs from them."""


# A parent's YOLO or auto-approve mode must never reach the item's `hermes chat`: the item body
# can come from outside (a webhook payload), and approvals stay with the user.
_NO_INHERIT = ("HERMES_YOLO", "HERMES_ACP_AUTO_APPROVE")


def _clean_env() -> dict:
    env = dict(os.environ)
    for key in list(env):
        # A cron (or any) parent session's identity must not leak into the new conversation.
        if key.startswith(("HERMES_CRON", "HERMES_SESSION", "HERMES_KANBAN") + _NO_INHERIT):
            env.pop(key)
    env["HERMES_INBOX_ITEM"] = "1"
    return env


def present(sid: str, kind: str, source: str, body: str, store=None) -> bool:
    """Make the conversation read like Hermes started it.

    `hermes chat` stores the seed (instructions + content) as the first USER message, which
    Desktop paints as the user's own bubble with raw markdown. So: mark the seed row hidden (the
    model still sees it, the UI never paints it) and replace Hermes's one-line reply with the
    readable message: header, the content, then the ask. Storage interface calls only. Best
    effort: on any failure the item still works, it just looks plainer.
    """
    if store is None:
        with _store() as own:
            return present(sid, kind, source, body, own)
    from persistence.conversation.messages import NewMessage
    try:
        msgs = [row.as_wire_row() for row in store.messages.read_transcript(sid)]
        user = next((m for m in msgs if m.get("role") == "user"), None)
        reply = next((m for m in msgs if m.get("role") == "assistant" and m.get("content")), None)
        if not user or not reply:
            return False
        store.messages.set_latest_matching_message_display_kind(sid, role="user", content=user["content"],
                                                                display_kind="hidden")
        spec = settings.types()[kind]
        ask = " ".join(str(reply["content"] or "").split()) or f"{spec['label']} needed."
        text = f"_📥 From `{source}` · {spec['emoji']} {spec['label']}_\n\n{body.strip()}\n\n---\n**{ask}**"
        store.messages.append(sid, NewMessage(role="assistant", content=text))
        store.messages.deactivate_message(sid, int(reply["id"]))
        return True
    except Exception:
        return False


def create_item(kind: str, name: str, body: str, source: str = "manual", reply_notes: str = "",
                timeout: int = 600) -> dict:
    kind = (kind or "").strip().lower()
    types = settings.types()
    if kind not in types:
        raise SystemExit(f"inbox: --type must be one of {', '.join(types)}")
    name = check_name(name)
    if not (body or "").strip():
        raise SystemExit("inbox: empty body, nothing to file")
    folder = inbox_dir()
    seeds = folder / ".seeds"
    seeds.mkdir(parents=True, exist_ok=True)
    title = make_title(kind, name)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "item"
    seed = seeds / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}.md"
    seed.write_text(seed_text(kind, title, source, body, reply_notes))
    proc = subprocess.run(
        [hermes_bin(), "chat", "-Q", "--source", "gui", "--query-file", str(seed)],
        cwd=str(folder), env=_clean_env(), capture_output=True, text=True, timeout=timeout,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    m = re.search(r"session_id:\s*(\S+)", out)
    if not m:
        raise SystemExit(f"inbox: hermes chat did not return a session id (exit {proc.returncode}):\n{out[-1500:]}")
    sid = m.group(1)
    with _store() as store:
        store.sessions.update_cwd(sid, str(folder))  # files it under the Inbox project
        store.sessions.set_title(sid, title)
        present(sid, kind, source, body, store)
    with _ro_conn() as conn:
        row = conn.execute("SELECT title, cwd FROM sessions WHERE id = ?", (sid,)).fetchone()
    if row is None or row["cwd"] != str(folder) or row["title"] != title:
        raise SystemExit(f"inbox: created {sid} but could not file it (row={dict(row) if row else None})")
    return {"id": sid, "title": title, "type": kind, "seed": str(seed)}


def file_failure_item(name: str) -> dict:
    """Turn a failed cron job into a Do item, unless one is already open."""
    job = next((j for j in failed_jobs() if j["name"] == name), None)
    if job is None:
        return {"ok": False, "error": f"{name or 'job'} is not failing"}
    label = "Fix " + re.sub(r"[^\w .:#/@+()-]+", "-", name)[:110]
    prefix = f"{settings.types()['do']['emoji']} {label} ·"
    existing = next((it for it in list_items() if it["title"].startswith(prefix)), None)
    if existing:
        return {"ok": True, "already_open": True, "id": existing["id"], "title": existing["title"]}
    user = settings.user_name()
    when = datetime.fromtimestamp(job["at"]).strftime("%Y-%m-%d %H:%M") if job.get("at") else "an unknown time"
    text = (f"The cron job `{name}` (id {job['id']}) last ended with status `{job['status']}` "
            f"at {when}:\n\n```\n{job['error']}\n```")
    notes = (f"{user} opened this to get the job fixed. Your one-line reply: what failed, and that you will "
             f"fix it when {user} says go. On the next message, diagnose with `hermes cron list` and "
             f"`hermes cron runs {job['id']}`, fix local config yourself, and ask before anything that needs "
             "a login or touches anything outside this machine. Mark done once a manual `hermes cron run` succeeds.")
    return {"ok": True, **create_item("do", label, text, source="inbox pane", reply_notes=notes)}


# ── open tasks (a plain checklist at the top of the pane) ────────────────
#
# Ad-hoc tasks the user types into the pane, or Hermes adds and closes from the CLI.
# One JSON file in the inbox folder: {"tasks": [{id, text, done, created, done_at}]}, list order
# is the shown order. A lock file serialises the pane and the CLI, so neither loses a write.

TASK_MAX = 500


def _tasks_path() -> Path:
    return inbox_dir() / "tasks.json"


@contextmanager
def _tasks_locked():
    path = _tasks_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read_json(path)
        tasks = [t for t in data.get("tasks", []) if isinstance(t, dict) and t.get("id")]
        before = json.dumps(tasks)
        yield tasks
        if json.dumps(tasks) != before:
            _write_json(path, {"tasks": tasks})


def _clean_text(text) -> str:
    return " ".join(str(text or "").split())[:TASK_MAX]


def list_tasks(include_done: bool = False, done_days: int | None = None) -> list[dict]:
    """Open tasks in list order; with include_done also tasks closed in the last done_days."""
    days = int(settings.get("done_days", 7)) if done_days is None else done_days
    cutoff = time.time() - days * 86400
    with _tasks_locked() as tasks:
        # Prune old done tasks, so the file stays small.
        tasks[:] = [t for t in tasks if not t.get("done") or (t.get("done_at") or 0) >= cutoff]
        return [dict(t) for t in tasks if include_done or not t.get("done")]


def add_task(text: str, after: str | None = None, task_id: str | None = None) -> dict:
    """Add a task at the end, or right after the task `after`. Empty text is allowed (a new blank row)."""
    tid = task_id if task_id and re.fullmatch(r"[a-z0-9]{6,16}", task_id) else secrets.token_hex(4)
    task = {"id": tid, "text": _clean_text(text), "done": False, "created": time.time(), "done_at": None}
    with _tasks_locked() as tasks:
        if any(t["id"] == tid for t in tasks):
            raise SystemExit(f"task id already exists: {tid}")
        pos = next((i + 1 for i, t in enumerate(tasks) if t["id"] == after), len(tasks))
        tasks.insert(pos, task)
    return task


def _find_task(tasks: list[dict], ref: str, want_done: bool | None) -> dict:
    """Find by id, then exact text, then a unique case-insensitive substring."""
    ref = str(ref or "").strip()
    if not ref:
        raise SystemExit("which task? give its id or a part of its text")
    pool = [t for t in tasks if want_done is None or bool(t.get("done")) == want_done]
    for t in tasks:
        if t["id"] == ref:
            return t
    low = ref.lower()
    exact = [t for t in pool if t.get("text", "").lower() == low]
    if len(exact) == 1:
        return exact[0]
    hits = [t for t in pool if low in t.get("text", "").lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        kind = "task" if want_done is None else "done task" if want_done else "open task"
        raise SystemExit(f"no {kind} matches: {ref}")
    raise SystemExit("more than one task matches, be more specific: " + "; ".join(t["text"] for t in hits[:5]))


def edit_task(ref: str, text: str) -> dict:
    with _tasks_locked() as tasks:
        t = _find_task(tasks, ref, None)
        t["text"] = _clean_text(text)
        return dict(t)


def task_done(ref: str) -> dict:
    with _tasks_locked() as tasks:
        t = _find_task(tasks, ref, False)
        t["done"], t["done_at"] = True, time.time()
        return dict(t)


def task_reopen(ref: str) -> dict:
    with _tasks_locked() as tasks:
        t = _find_task(tasks, ref, True)
        t["done"], t["done_at"] = False, None
        return dict(t)


def delete_task(ref: str) -> dict:
    with _tasks_locked() as tasks:
        t = _find_task(tasks, ref, None)
        tasks.remove(t)
        return dict(t)


def tasks_call(body: dict) -> dict:
    """One entry point for the pane: {"op": list|add|edit|done|reopen|delete, ...}."""
    body = body or {}
    op = str(body.get("op") or "list")
    ref = str(body.get("id") or "")
    if op == "list":
        return {"tasks": list_tasks(include_done=bool(body.get("all")))}
    if op == "add":
        return {"task": add_task(body.get("text", ""), body.get("after") or None, body.get("new_id") or None)}
    if op == "edit":
        return {"task": edit_task(ref, body.get("text", ""))}
    if op == "done":
        return {"task": task_done(ref)}
    if op == "reopen":
        return {"task": task_reopen(ref)}
    if op == "delete":
        return {"task": delete_task(ref)}
    raise SystemExit(f"unknown op: {op}")
