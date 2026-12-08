"""F7: a chat prompt becomes a notice in the channel — posted when it opens, withdrawn when it settles.

Answering is impossible for a plugin (spike t_8d886182), so this is a notice and the tests say so:
the text has to make clear the answer happens on the desktop.
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop_inbox.mirror import PromptPing  # noqa: E402


class FakeNotice:
    name = "fake"

    def __init__(self, can_delete=True):
        self.calls = []
        self.can_delete = can_delete

    def post_notice(self, text):
        self.calls.append(("post_notice", text))
        return "n1"

    def update(self, ref, text):
        self.calls.append(("update", ref.message_id, text))

    def delete(self, ref):
        self.calls.append(("delete", ref.message_id))
        return self.can_delete


def opened(session="s-1", prompt="p-1", question="Which layout?", choices=("Sidebar", "Tabs")):
    return {"session_id": session, "prompt_id": prompt, "kind": "clarify",
            "question": question, "choices": list(choices)}


def settled(session="s-1", prompt="p-1"):
    return {"session_id": session, "prompt_id": prompt, "reason": "answered"}


class PromptPingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "mirror.db"

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, keep=False):
        return PromptPing(self.db, keep_resolved=lambda: keep)

    def rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT session_id, prompt_id, message_id FROM prompt").fetchall()
        finally:
            conn.close()

    def test_the_notice_says_what_is_asked_and_where_to_answer(self):
        surface = FakeNotice()
        self.build().opened([surface], opened())
        text = surface.calls[0][1]
        self.assertIn("Which layout?", text)
        self.assertIn("Sidebar", text)
        self.assertIn("Tabs", text)
        self.assertIn("desktop", text.lower())      # the answer does NOT happen here
        self.assertEqual(text.count("Which layout?"), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_a_redelivered_open_does_not_post_twice(self):
        surface = FakeNotice()
        ping = self.build()
        ping.opened([surface], opened())
        ping.opened([surface], opened())
        self.assertEqual([c[0] for c in surface.calls], ["post_notice"])

    def test_settling_withdraws_the_notice(self):
        surface = FakeNotice()
        ping = self.build()
        ping.opened([surface], opened())
        ping.settled([surface], settled())
        self.assertIn(("delete", "n1"), surface.calls)
        self.assertEqual(self.rows(), [])

    def test_keep_resolved_edits_the_notice_instead(self):
        surface = FakeNotice()
        ping = self.build(keep=True)
        ping.opened([surface], opened())
        ping.settled([surface], settled())
        self.assertNotIn(("delete", "n1"), surface.calls)
        self.assertIn("update", [c[0] for c in surface.calls])

    def test_a_settle_without_an_open_is_ignored(self):
        surface = FakeNotice()
        self.build().settled([surface], settled())
        self.assertEqual(surface.calls, [])

    def test_a_second_prompt_in_the_same_session_is_its_own_notice(self):
        surface = FakeNotice()
        ping = self.build()
        ping.opened([surface], opened(prompt="p-1"))
        ping.opened([surface], opened(prompt="p-2"))
        self.assertEqual(len([c for c in surface.calls if c[0] == "post_notice"]), 2)
        self.assertEqual(len(self.rows()), 2)


if __name__ == "__main__":
    unittest.main()
