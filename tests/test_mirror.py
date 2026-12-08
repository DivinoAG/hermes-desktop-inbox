"""F6 mirror loop: posts, resolves, and routes actions through a surface — no Discord involved.

The surface is a fake, so these tests pin the *contract* the Discord (and any later) surface must
satisfy, and the loop's own behaviour: post once, reuse, delete on resolve, edit when deletion is
refused or the owner wants a log.
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop_inbox.mirror import Mirror  # noqa: E402


class FakeSurface:
    name = "fake"

    def __init__(self, can_delete=True, fail_post=False):
        self.calls = []
        self.can_delete = can_delete
        self.fail_post = fail_post

    def post(self, item):
        if self.fail_post:
            raise RuntimeError("surface down")
        self.calls.append(("post", item.board, item.task_id))
        return f"m::{item.board}:{item.task_id}"

    def update(self, ref, item, resolved=False):
        self.calls.append(("update", ref.message_id, resolved))

    def delete(self, ref):
        self.calls.append(("delete", ref.message_id))
        return self.can_delete

    def open_thread(self, ref, item):
        self.calls.append(("thread", ref.message_id))
        return "th::" + ref.message_id


def card(task_id="t1", project="Alacrine", status="blocked", decision=None):
    return {"id": task_id, "board": "default", "title": f"Card {task_id}", "status": status,
            "project": project, "reason": "needs a call", "chat_id": None,
            "since": 10, "decision": decision}


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "mirror.db"
        self.cards = [card()]
        self.archived = []
        self.answered = []

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, keep=False):
        return Mirror(self.db,
                      cards=lambda: list(self.cards),
                      archive=lambda board, task_id: self.archived.append((board, task_id)) or {"ok": True},
                      answer=lambda board, task_id, text, author="": self.answered.append(
                          (board, task_id, text, author)) or {"ok": True},
                      keep_resolved=lambda: keep)

    def rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT surface, board, task_id, message_id, state FROM mirror").fetchall()
        finally:
            conn.close()

    def test_posts_a_new_card_once_and_reuses_it(self):
        surface = FakeSurface()
        mirror = self.build()
        mirror.sync([surface])
        mirror.sync([surface])
        self.assertEqual([c for c in surface.calls if c[0] == "post"], [("post", "default", "t1")])
        self.assertEqual(len(self.rows()), 1)

    def test_delete_on_resolve(self):
        surface = FakeSurface()
        mirror = self.build()
        mirror.sync([surface])
        self.cards = []                      # the card left attention (answered/archived elsewhere)
        mirror.sync([surface])
        self.assertIn(("delete", "m::default:t1"), surface.calls)
        self.assertEqual(self.rows(), [])

    def test_keep_resolved_edits_instead_of_deleting(self):
        surface = FakeSurface()
        mirror = self.build(keep=True)
        mirror.sync([surface])
        self.cards = []
        mirror.sync([surface])
        self.assertNotIn(("delete", "m::default:t1"), surface.calls)
        self.assertIn(("update", "m::default:t1", True), surface.calls)
        self.assertEqual(self.rows()[0][4], "kept")

    def test_refused_delete_falls_back_to_an_edit(self):
        surface = FakeSurface(can_delete=False)
        mirror = self.build()
        mirror.sync([surface])
        self.cards = []
        mirror.sync([surface])
        self.assertIn(("delete", "m::default:t1"), surface.calls)
        self.assertIn(("update", "m::default:t1", True), surface.calls)

    def test_action_archive_calls_the_backend(self):
        surface = FakeSurface()
        mirror = self.build()
        mirror.sync([surface])
        got = mirror.handle_action("fake", "default", "t1", "archive", who="kemwer")
        self.assertTrue(got["ok"])
        self.assertEqual(self.archived, [("default", "t1")])

    def test_action_answer_passes_the_author(self):
        surface = FakeSurface()
        mirror = self.build()
        mirror.sync([surface])
        got = mirror.handle_action("fake", "default", "t1", "answer", text="ship it", who="kemwer")
        self.assertTrue(got["ok"])
        self.assertEqual(self.answered, [("default", "t1", "ship it", "kemwer")])

    def test_action_on_an_unknown_card_is_refused(self):
        mirror = self.build()
        self.assertFalse(mirror.handle_action("fake", "default", "nope", "archive")["ok"])

    def test_two_surfaces_keep_their_own_posts(self):
        a, b = FakeSurface(), FakeSurface()
        b.name = "second"
        mirror = self.build()
        mirror.sync([a, b])
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(len({r[0] for r in self.rows()}), 2)

    def test_one_surface_failing_does_not_stop_the_other(self):
        bad = FakeSurface(fail_post=True)
        bad.name = "bad"
        good = FakeSurface()
        mirror = self.build()
        result = mirror.sync([bad, good])
        self.assertEqual([c for c in good.calls if c[0] == "post"], [("post", "default", "t1")])
        self.assertEqual(result["errors"], 1)


if __name__ == "__main__":
    unittest.main()


class ReplyAndConcurrencyTests(unittest.TestCase):
    """A thread reply is context, not a decision; and one press at a time per card."""

    def setUp(self):
        import threading
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "mirror.db"
        self.cards = [card(decision={"question": "does it work?", "options": ["Yes, ship it", "No"]})]
        self.archived, self.answered, self.commented = [], [], []
        self.started = threading.Event()
        self.release = threading.Event()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, hold_answer=False):
        def answer(board, task_id, text, author=""):
            if hold_answer:
                self.started.set()
                self.release.wait(5)
            self.answered.append((board, task_id, text, author))
            return {"ok": True}

        return Mirror(self.db, cards=lambda: list(self.cards),
                      archive=lambda b, t: self.archived.append((b, t)) or {"ok": True},
                      answer=answer,
                      comment=lambda b, t, text, author="": self.commented.append((b, t, text, author)) or {"ok": True},
                      keep_resolved=lambda: False)

    def test_a_thread_reply_comments_without_settling(self):
        surface = FakeSurface()
        mirror = self.build()
        mirror.sync([surface])
        got = mirror.handle_action("fake", "default", "t1", "comment",
                                   who="kemwer", text="what does X mean?")
        self.assertTrue(got["ok"])
        self.assertEqual(self.commented, [("default", "t1", "what does X mean?", "kemwer")])
        self.assertEqual(self.answered, [])

    def test_a_second_press_while_one_is_running_is_refused(self):
        import threading
        surface = FakeSurface()
        mirror = self.build(hold_answer=True)
        mirror.sync([surface])
        first = threading.Thread(target=lambda: mirror.handle_action(
            "fake", "default", "t1", "answer", who="kemwer", text="Yes, ship it"), daemon=True)
        first.start()
        self.assertTrue(self.started.wait(5), "the first answer never started")
        second = mirror.handle_action("fake", "default", "t1", "answer", who="kemwer", text="No")
        self.release.set()
        first.join(5)
        self.assertFalse(second["ok"])
        self.assertIn("already", second["error"].lower())
        self.assertEqual(len(self.answered), 1)

    def test_the_thread_seed_says_each_thing_once(self):
        from desktop_inbox.surfaces import MirrorItem, render_seed
        item = MirrorItem(board="default", task_id="t1", title="Card t1", project="Alacrine",
                          status="blocked", reason="needs a call", chat_id=None,
                          decision={"question": "does it work?", "options": ["Yes, ship it", "No"]})
        text = render_seed(item)
        self.assertEqual(text.count("does it work?"), 1)
        self.assertEqual(text.count("Yes, ship it"), 1)
        self.assertIn("1. Yes, ship it", text)
        self.assertNotIn("Alacrine", text)      # the project belongs on the post, not repeated in the thread
        self.assertNotIn("Decision:", text)


if __name__ == "__main__":
    unittest.main()
