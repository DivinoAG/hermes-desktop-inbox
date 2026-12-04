"""Unit tests for the parts that need no running Hermes. Run with:

    python -m unittest discover -s tests      (from the repo root, with the Python that runs Hermes)
"""
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop_inbox import core, settings, webhook  # noqa: E402


def with_settings(**values):
    """Patch the user settings the plugin reads from config.yaml."""
    return mock.patch.object(settings, "_user_settings", return_value=values)


class SettingsTests(unittest.TestCase):
    def test_defaults_come_from_the_manifest(self):
        with with_settings():
            s = settings.load()
        self.assertEqual(s["done_days"], 7)
        self.assertEqual(s["empty_title"], "Inbox zero")
        self.assertNotIn("webhook_token", s)  # secrets never come from config

    def test_user_name_falls_back(self):
        with with_settings(user_name=""):
            self.assertEqual(settings.user_name(), "the user")
        with with_settings(user_name="Ada"):
            self.assertEqual(settings.user_name(), "Ada")

    def test_types_extend_and_override(self):
        extra = {"pay": {"emoji": "💳", "label": "Pay", "icon": "credit-card", "how": "{user} pays it."},
                 "read": {"icon": "eye"}, "bad": "not a dict"}
        with with_settings(types=extra):
            types = settings.types()
        self.assertEqual(list(types)[:4], ["read", "answer", "decide", "do"])
        self.assertEqual(types["pay"]["label"], "Pay")
        self.assertEqual(types["read"]["icon"], "eye")
        self.assertEqual(types["read"]["emoji"], "📖")  # untouched fields stay
        self.assertNotIn("bad", types)

    def test_type_without_fields_gets_a_default(self):
        with with_settings(types={"call": {}}):
            spec = settings.types()["call"]
        self.assertEqual(spec["label"], "Call")
        self.assertTrue(spec["emoji"])

    def test_watched_jobs_empty_means_all(self):
        with with_settings(watched_jobs=[]):
            self.assertIsNone(settings.watched_jobs())
        with with_settings(watched_jobs=["a", " ", "b"]):
            self.assertEqual(settings.watched_jobs(), ["a", "b"])


class ParseWhenTests(unittest.TestCase):
    NOW = datetime(2026, 11, 10, 15, 30)  # a Tuesday

    def at(self, s):
        with with_settings():
            return datetime.fromtimestamp(core.parse_when(s, self.NOW))

    def test_relative(self):
        self.assertEqual(self.at("30m"), datetime(2026, 11, 10, 16, 0))
        self.assertEqual(self.at("2h"), datetime(2026, 11, 10, 17, 30))
        self.assertEqual(self.at("1d"), datetime(2026, 11, 11, 15, 30))

    def test_named(self):
        self.assertEqual(self.at("tomorrow"), datetime(2026, 11, 11, 9, 0))
        self.assertEqual(self.at("evening"), datetime(2026, 11, 10, 20, 0))
        self.assertEqual(self.at("next-week"), datetime(2026, 11, 16, 9, 0))

    def test_weekday_is_strictly_next(self):
        self.assertEqual(self.at("fri"), datetime(2026, 11, 13, 9, 0))
        self.assertEqual(self.at("tue"), datetime(2026, 11, 17, 9, 0))
        self.assertEqual(self.at("Monday"), datetime(2026, 11, 16, 9, 0))

    def test_hours_follow_settings(self):
        with with_settings(morning_hour=7):
            got = datetime.fromtimestamp(core.parse_when("tomorrow", self.NOW))
        self.assertEqual(got, datetime(2026, 11, 11, 7, 0))

    def test_iso_and_errors(self):
        self.assertEqual(self.at("2026-12-01T08:15"), datetime(2026, 12, 1, 8, 15))
        with self.assertRaises(SystemExit):
            self.at("someday")
        with self.assertRaises(SystemExit):
            self.at("mo")  # too short to be a weekday


class BriefTests(unittest.TestCase):
    def test_source_and_ask(self):
        text = "_📥 From `morning-brief` · 📖 Read_\n\nBody here.\n\n---\n**Read the brief, then say \"read\".**"
        b = core.parse_brief(text)
        self.assertEqual(b["source"], "morning-brief")
        self.assertEqual(b["ask"], "Read the brief, then say \"read\".")

    def test_closing_sentence_is_trimmed(self):
        text = "x\n---\n**Three PRs wait for your review. Say \"done\" when you have looked.**"
        self.assertEqual(core.parse_brief(text)["ask"], "Three PRs wait for your review.")

    def test_no_ask(self):
        self.assertEqual(core.parse_brief("plain text"), {"source": "", "ask": ""})

    def test_parse_type_uses_custom_types(self):
        with with_settings(types={"pay": {"emoji": "💳"}}):
            self.assertEqual(core.parse_type("💳 Rent · Nov 1"), "pay")
            self.assertEqual(core.parse_type("✅ Taxes · Nov 1"), "do")
            self.assertEqual(core.parse_type("Untitled"), "read")


class SeedTests(unittest.TestCase):
    def test_seed_uses_name_style_and_notes(self):
        with with_settings(user_name="Ada", reply_style="short, plain words"):
            seed = core.seed_text("do", "✅ Taxes · Nov 10", "tax-job", "File the form.", "- keep it brief\nask first")
        self.assertIn("Ada's Hermes Inbox", seed)
        self.assertIn("Ada does the task", seed)
        self.assertIn("- Style: short, plain words", seed)
        self.assertIn("\n- keep it brief", seed)
        self.assertIn("\n- ask first", seed)
        self.assertIn("run `hermes desktop-inbox done` (no argument", seed)
        self.assertNotIn('done "', seed)

    def test_title_character_set(self):
        for ok in ("Backup", "Review acme/app #7", "Sökkva: notes (Nov)", "50% done - check it"):
            self.assertEqual(core.check_name(ok), ok)
        for bad in ('x"; rm -rf ~', "$(whoami)", "`id`", "a\\b", "a|b", "a<b>", "", "x" * 121):
            with self.assertRaises(SystemExit):
                core.check_name(bad)

    def test_seed_without_style(self):
        with with_settings():
            seed = core.seed_text("read", "t", "s", "b", "")
        self.assertNotIn("Style:", seed)
        self.assertIn("the user's Hermes Inbox", seed)


class FailedJobsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "cron").mkdir()
        jobs = [
            {"id": "a1", "name": "brief", "last_status": "error", "last_error": "boom", "last_run_at": 1},
            {"id": "b2", "name": "digest", "last_status": "delivery_queued"},
            {"id": "c3", "name": "off", "enabled": False, "last_status": "error"},
            {"id": "d4", "name": "silent", "last_status": "ok"},
        ]
        (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
        out = self.home / "cron" / "output" / "d4"
        out.mkdir(parents=True)
        (out / "2026-11-10.md").write_text("# run\n## Response\nINBOX FAILED: hermes not found")
        self.patch = mock.patch.object(settings, "hermes_home", return_value=self.home)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_all_enabled_jobs_by_default(self):
        with with_settings():
            got = {j["name"]: j["status"] for j in core.failed_jobs()}
        self.assertEqual(got, {"brief": "error", "silent": "inbox_failed"})

    def test_watched_list_filters(self):
        with with_settings(watched_jobs=["silent"]):
            got = [j["name"] for j in core.failed_jobs()]
        self.assertEqual(got, ["silent"])


class FreshHomeTests(unittest.TestCase):
    """A new Hermes home has no state.db yet: listing must create it and return nothing."""

    def test_list_on_a_fresh_home(self):
        try:
            import persistence_assembly  # noqa: F401
        except ImportError:
            self.skipTest("persistence_assembly not importable (set PYTHONPATH to the hermes-agent checkout)")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"HERMES_HOME": tmp}), \
                mock.patch.object(settings, "hermes_home", return_value=Path(tmp)), with_settings():
            self.assertFalse((Path(tmp) / "state.db").exists())
            self.assertEqual(core.list_items(), [])
            self.assertTrue((Path(tmp) / "state.db").exists())


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(settings, "inbox_dir", return_value=Path(self.tmp.name)),
            mock.patch.object(core, "list_items", return_value=[]),
            mock.patch.object(core, "create_item", side_effect=lambda kind, name, body, source="", reply_notes="":
                              {"id": "s1", "title": f"{kind}:{name}", "notes": reply_notes}),
        ]
        for p in self.patches:
            p.start()
        webhook._login_cache = None

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def review_event(self, reviewer="ada"):
        return json.dumps({
            "action": "review_requested", "requested_reviewer": {"login": reviewer},
            "repository": {"full_name": "acme/app"}, "sender": {"login": "bob"},
            "pull_request": {"number": 7, "title": "Fix it", "html_url": "https://x/7",
                             "base": {"ref": "main"}, "head": {"ref": "fix"}},
        }).encode()

    @staticmethod
    def sign(body, secret=b"s3cret"):
        return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()

    def test_review_request_files_a_do_item(self):
        body = self.review_event()
        with with_settings(github_login="ada", user_name="Ada"), mock.patch.object(settings, "secret", return_value="s3cret"):
            code, data = webhook.handle_github(body, self.sign(body), "pull_request")
        self.assertEqual(code, 200)
        self.assertEqual(data["title"], "do:Review acme/app #7")
        core.create_item.assert_called_once()
        self.assertIn("Ada was asked to review", core.create_item.call_args.kwargs["reply_notes"])

    def test_review_for_someone_else_is_ignored(self):
        body = self.review_event("carol")
        with with_settings(github_login="ada"), mock.patch.object(settings, "secret", return_value="s3cret"):
            code, data = webhook.handle_github(body, self.sign(body), "pull_request")
        self.assertEqual(code, 200)
        self.assertIn("ignored", data)
        core.create_item.assert_not_called()

    def test_signature_is_checked(self):
        body = self.review_event()
        good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        with with_settings(github_login="ada"), mock.patch.object(settings, "secret", return_value="s3cret"):
            self.assertEqual(webhook.handle_github(body, "sha256=bad", "pull_request")[0], 403)
            self.assertEqual(webhook.handle_github(body, good, "pull_request")[0], 200)

    def test_github_without_secret_is_refused(self):
        body = self.review_event()
        with with_settings(github_login="ada"), mock.patch.object(settings, "secret", return_value=""):
            self.assertEqual(webhook.handle_github(body, self.sign(body), "pull_request")[0], 403)
        core.create_item.assert_not_called()

    def test_ping(self):
        body = b'{"zen": "hi"}'
        with with_settings(), mock.patch.object(settings, "secret", return_value="s3cret"):
            self.assertEqual(webhook.handle_github(body, self.sign(body), "ping"), (200, {"ok": True, "ignored": "ping"}))

    def test_generic_item_token_type_and_dedup(self):
        with with_settings(), mock.patch.object(settings, "secret", return_value="tok"):
            self.assertEqual(webhook.handle_item({"title": "x"}, b"hello", "nope")[0], 403)
            self.assertEqual(webhook.handle_item({"title": "x", "type": "zzz"}, b"hello", "tok")[0], 400)
            self.assertEqual(webhook.handle_item({}, b"hello", "tok")[0], 400)
            self.assertEqual(webhook.handle_item({"title": "x"}, b"   ", "tok")[0], 400)
            code, first = webhook.handle_item({"title": "x"}, b"hello", "tok")
            self.assertEqual((code, first["title"]), (200, "do:x"))
            self.assertEqual(webhook.handle_item({"title": "x"}, b"hello", "tok")[1], {"ok": True, "duplicate": True})

    def test_item_without_token_is_refused(self):
        with with_settings(), mock.patch.object(settings, "secret", return_value=""):
            self.assertEqual(webhook.handle_item({"title": "x"}, b"hello", "")[0], 403)
        core.create_item.assert_not_called()

    def test_listener_needs_a_credential(self):
        with with_settings(webhook_enabled=True), mock.patch.object(settings, "secret", return_value=""):
            got = webhook.status()
        self.assertEqual((got["ok"], got["running"]), (False, False))

    def test_browser_posts_are_refused(self):
        import threading
        import urllib.error
        import urllib.request
        with with_settings(), mock.patch.object(settings, "secret", return_value="tok"):
            srv = webhook.ThreadingHTTPServer(("127.0.0.1", 0), webhook.Handler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{srv.server_address[1]}/item?title=x"
                req = urllib.request.Request(url, data=b"hello", method="POST",
                                             headers={"Authorization": "Bearer tok", "Origin": "https://evil.example"})
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(err.exception.code, 403)
                req = urllib.request.Request(url, data=b"hello", method="POST", headers={"Authorization": "Bearer tok"})
                with urllib.request.urlopen(req, timeout=5) as res:
                    self.assertEqual(res.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_disabled_webhook_does_not_start(self):
        with with_settings(webhook_enabled=False):
            self.assertEqual(webhook.status(), {"ok": True, "enabled": False, "running": False})



class ChildEnvTests(unittest.TestCase):
    def test_child_never_inherits_yolo_or_session(self):
        bad = {"HERMES_YOLO_MODE": "1", "HERMES_YOLO": "1", "HERMES_ACP_AUTO_APPROVE": "1",
               "HERMES_SESSION_ID": "x", "HERMES_CRON_JOB": "y"}
        with mock.patch.dict(os.environ, bad):
            env = core._clean_env()
        for key in bad:
            self.assertNotIn(key, env)
        self.assertEqual(env["HERMES_INBOX_ITEM"], "1")

class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(settings, "inbox_dir", return_value=Path(self.tmp.name))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def texts(self, **kw):
        return [t["text"] for t in core.list_tasks(**kw)]

    def test_add_keeps_order_and_inserts_after(self):
        a = core.add_task("Send the invoice")
        core.add_task("Call the bank")
        core.add_task("  Book   a  table ", after=a["id"])
        self.assertEqual(self.texts(), ["Send the invoice", "Book a table", "Call the bank"])

    def test_pane_chosen_id_and_refusals(self):
        self.assertEqual(core.add_task("x", task_id="abc12345")["id"], "abc12345")
        with self.assertRaises(SystemExit):
            core.add_task("y", task_id="abc12345")
        self.assertNotEqual(core.add_task("z", task_id="../../etc")["id"], "../../etc")

    def test_done_by_id_text_or_unique_part(self):
        a = core.add_task("Send Dana the invoice")
        core.add_task("Ship SOLD-3478 fix")
        core.add_task("Ship the demo video")
        core.task_done("invoice")
        self.assertTrue(next(t for t in core.list_tasks(include_done=True) if t["id"] == a["id"])["done"])
        with self.assertRaises(SystemExit) as many:
            core.task_done("ship")
        self.assertIn("more than one", str(many.exception))
        core.task_done("sold-3478")
        self.assertEqual(self.texts(), ["Ship the demo video"])
        with self.assertRaises(SystemExit):
            core.task_done("nothing like this")

    def test_reopen_edit_delete(self):
        a = core.add_task("Renew passport")
        core.task_done(a["id"])
        self.assertEqual(self.texts(), [])
        core.task_reopen("passport")
        core.edit_task(a["id"], "Renew passport and ID")
        self.assertEqual(self.texts(), ["Renew passport and ID"])
        core.delete_task(a["id"])
        self.assertEqual(self.texts(include_done=True), [])

    def test_old_done_tasks_are_pruned(self):
        a = core.add_task("Old one")
        core.task_done(a["id"])
        self.assertEqual(len(core.list_tasks(include_done=True, done_days=7)), 1)
        self.assertEqual(core.list_tasks(include_done=True, done_days=-1), [])
        self.assertEqual(core.list_tasks(include_done=True, done_days=7), [])

    def test_tasks_call_routes_ops(self):
        t = core.tasks_call({"op": "add", "text": "From the pane"})["task"]
        core.tasks_call({"op": "done", "id": t["id"]})
        self.assertEqual(core.tasks_call({"op": "list"})["tasks"], [])
        with self.assertRaises(SystemExit):
            core.tasks_call({"op": "drop-table"})


class ProjectGroupingTests(unittest.TestCase):
    """F1: every attention row carries its project name, resolved read-only from projects.db."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.patch = mock.patch.object(settings, "hermes_home", return_value=self.home)
        self.patch.start()
        self._kanban_db()
        self._projects_db({"p_one": "alacrine"})

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _kanban_db(self):
        import sqlite3
        conn = sqlite3.connect(self.home / "kanban.db")
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, project_id TEXT, assignee TEXT, block_kind TEXT);"
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,"
            " run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);"
            "CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, chat_id TEXT,"
            " thread_id TEXT DEFAULT '', created_at INTEGER);"
        )
        conn.executemany(
            "INSERT INTO tasks (id, title, status, created_at, project_id) VALUES (?, ?, ?, ?, ?)",
            [("a", "Known project", "blocked", 10, "p_one"),
             ("b", "Gone project", "blocked", 20, "p_missing"),
             ("c", "No project", "triage", 30, None)])
        conn.commit()
        conn.close()

    def _projects_db(self, mapping):
        import sqlite3
        conn = sqlite3.connect(self.home / "projects.db")
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT, name TEXT,"
                     " board_slug TEXT, archived INTEGER DEFAULT 0)")
        conn.executemany("INSERT INTO projects (id, name) VALUES (?, ?)", mapping.items())
        conn.commit()
        conn.close()

    def test_project_names_reads_projects_db(self):
        self.assertEqual(core.project_names(), {"p_one": "alacrine"})

    def test_missing_projects_db_is_empty(self):
        (self.home / "projects.db").unlink()
        self.assertEqual(core.project_names(), {})

    def test_cards_carry_their_project_name(self):
        rows = {r["id"]: r for r in core.attention_cards()}
        self.assertEqual(rows["a"]["project"], "alacrine")
        self.assertEqual(rows["b"]["project"], "")  # unknown id: not invented
        self.assertEqual(rows["c"]["project"], "")

    def test_group_by_project_setting_is_on_by_default(self):
        with with_settings():
            self.assertTrue(settings.load()["group_by_project"])


class CardDetailTests(unittest.TestCase):
    """F2: the pane's popover needs the card body, comments, attachments and workspace path."""

    def setUp(self):
        import sqlite3
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.patch = mock.patch.object(settings, "hermes_home", return_value=self.home)
        self.patch.start()
        conn = sqlite3.connect(self.home / "kanban.db")
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, project_id TEXT, assignee TEXT, block_kind TEXT,"
            " body TEXT, workspace_path TEXT);"
            "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,"
            " run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);"
            "CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,"
            " author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);"
            "CREATE TABLE task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,"
            " filename TEXT NOT NULL, stored_path TEXT NOT NULL, content_type TEXT,"
            " size INTEGER NOT NULL DEFAULT 0, uploaded_by TEXT, created_at INTEGER NOT NULL);"
            "CREATE TABLE kanban_notify_subs (task_id TEXT, platform TEXT, chat_id TEXT,"
            " thread_id TEXT DEFAULT '', created_at INTEGER);"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, created_at, body, workspace_path)"
            " VALUES ('t1', 'Needs a decision', 'blocked', 10, 'Body text', '/tmp/does-not-exist')")
        for i in range(5):
            conn.execute("INSERT INTO task_comments (task_id, author, body, created_at)"
                         " VALUES ('t1', ?, ?, ?)", (f"who{i}", f"comment {i}", 100 + i))
        conn.execute("INSERT INTO task_attachments (task_id, filename, stored_path, size, created_at)"
                     " VALUES ('t1', 'shot.png', '/tmp/shot.png', 2048, 200)")
        conn.commit()
        conn.close()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_attention_card_carries_detail_fields(self):
        card = core.attention_cards()[0]
        self.assertEqual(card["body"], "Body text")
        self.assertEqual(card["workspace_path"], "/tmp/does-not-exist")
        self.assertEqual(card["attachments"][0]["filename"], "shot.png")
        self.assertEqual(card["attachments"][0]["size"], 2048)

    def test_comments_are_the_newest_three_newest_first(self):
        card = core.attention_cards()[0]
        self.assertEqual([c["body"] for c in card["comments"]], ["comment 4", "comment 3", "comment 2"])
        self.assertEqual(card["comments"][0]["author"], "who4")

    def test_card_detail_reads_one_card(self):
        got = core.card_detail("default", "t1")
        self.assertTrue(got["ok"])
        self.assertEqual(got["body"], "Body text")
        self.assertEqual(len(got["comments"]), 3)

    def test_card_detail_refuses_bad_ids(self):
        for board, task in (("default", "../x"), ("", "t1"), ("a/b", "t1")):
            self.assertFalse(core.card_detail(board, task)["ok"])


class DecisionParsingTests(unittest.TestCase):
    """F3: the pane only answers what it can read as a decision."""

    def test_two_options(self):
        got = core.parse_decision("Decision: ship it?\n- now\n- later")
        self.assertEqual(got, {"question": "ship it?", "options": ["now", "later"]})

    def test_three_options_with_prose_around(self):
        text = ("Some context first.\n\nDecision: which branch?\n"
                "- `feat/access`\n- main\n- a new one\n\nAnd a trailing note.")
        got = core.parse_decision(text)
        self.assertEqual(got["question"], "which branch?")
        self.assertEqual(got["options"], ["`feat/access`", "main", "a new one"])

    def test_one_option_is_not_a_decision(self):
        self.assertIsNone(core.parse_decision("Decision: only one?\n- just this"))

    def test_no_header_is_not_a_decision(self):
        self.assertIsNone(core.parse_decision("- a\n- b"))


class AnswerCardTests(unittest.TestCase):
    """F3: answering posts the ANSWER comment, unblocks, and believes only the read-back."""

    def setUp(self):
        import sqlite3
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.argv_log = self.home / "argv.log"
        conn = sqlite3.connect(self.home / "kanban.db")
        conn.executescript(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,"
            " created_at INTEGER NOT NULL);"
            "CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,"
            " author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);"
        )
        conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t1', 'Decide', 'blocked', 10)")
        conn.commit()
        conn.close()
        fake = self.home / "hermes"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sqlite3, sys\n"
            "argv = sys.argv[1:]\n"
            "open(os.environ['FAKE_ARGV_LOG'], 'a').write(json.dumps(argv) + '\\n')\n"
            "db = os.environ['FAKE_KANBAN_DB']\n"
            "if 'comment' in argv:\n"
            "    i = argv.index('comment')\n"
            "    rest = argv[i + 1:]\n"
            "    if '--body' in rest:\n"
            "        sys.stderr.write('hermes: error: unrecognized arguments: --body\\n')\n"
            "        sys.exit(2)\n"
            "    author = 'user'\n"
            "    if '--author' in rest:\n"
            "        j = rest.index('--author')\n"
            "        author = rest[j + 1]\n"
            "        rest = rest[:j] + rest[j + 2:]\n"
            "    body = ' '.join(rest[1:]) if len(rest) > 1 else ''\n"
            "    c = sqlite3.connect(db)\n"
            "    c.execute('INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)',\n"
            "              (rest[0], author, body, 1))\n"
            "    c.commit(); c.close()\n"
            "if 'unblock' in argv and os.environ.get('FAKE_UNBLOCK_NOOP') != '1':\n"
            "    c = sqlite3.connect(db)\n"
            "    c.execute(\"UPDATE tasks SET status = 'ready' WHERE id = ?\", (argv[argv.index('unblock') + 1],))\n"
            "    c.commit(); c.close()\n")
        fake.chmod(0o755)
        self.patches = [
            mock.patch.object(settings, "hermes_home", return_value=self.home),
            mock.patch.dict(os.environ, {"PATH": f"{self.home}:{os.environ.get('PATH', '')}",
                                         "FAKE_ARGV_LOG": str(self.argv_log),
                                         "FAKE_KANBAN_DB": str(self.home / "kanban.db")}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _argv(self):
        return [json.loads(line) for line in self.argv_log.read_text().splitlines()] if self.argv_log.exists() else []

    def test_refuses_bad_ids_without_calling_hermes(self):
        for board, task in (("../x", "t1"), ("", "t1"), ("a/b", "t1"), ("default", "a/b")):
            self.assertFalse(core.answer_card(board, task, "yes")["ok"])
        self.assertEqual(self._argv(), [])

    def test_posts_the_answer_comment_and_unblocks(self):
        got = core.answer_card("default", "t1", "now")
        self.assertTrue(got["ok"], got)
        import sqlite3
        conn = sqlite3.connect(self.home / "kanban.db")
        body, status = conn.execute(
            "SELECT body, (SELECT status FROM tasks WHERE id = 't1') FROM task_comments WHERE task_id = 't1'"
        ).fetchone()
        conn.close()
        self.assertEqual(body, "ANSWER: now")
        self.assertEqual(status, "ready")

    def test_ok_only_when_the_read_back_left_blocked(self):
        with mock.patch.dict(os.environ, {"FAKE_UNBLOCK_NOOP": "1"}):
            got = core.answer_card("default", "t1", "now")
        self.assertFalse(got["ok"])
        self.assertIn("blocked", got["error"])

    def _comment_author(self):
        import sqlite3
        conn = sqlite3.connect(self.home / "kanban.db")
        row = conn.execute("SELECT author FROM task_comments WHERE task_id = 't1'").fetchone()
        conn.close()
        return row[0] if row else None

    def test_answer_is_attributed_to_the_configured_user(self):
        with with_settings(user_name="Andre"):
            self.assertTrue(core.answer_card("default", "t1", "now")["ok"])
        self.assertEqual(self._comment_author(), "Andre")
        self.assertIn("--author", self._argv()[0])

    def test_answer_without_a_name_leaves_the_cli_default(self):
        with with_settings(user_name=""):
            self.assertTrue(core.answer_card("default", "t1", "now")["ok"])
        self.assertNotIn("--author", self._argv()[0])
        self.assertEqual(self._comment_author(), "user")


if __name__ == "__main__":
    unittest.main()
