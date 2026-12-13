"""One answer at a time per card, whoever asks: page, popover or chat button.

Regression guard for the live bug of 2026-12-07, where four presses produced four `ANSWER:`
comments because `hermes kanban` takes 20–40 s and the "is this card still live" check was the only
gate. The slot must be held for the whole write, and released even when the write fails.
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop_inbox import core  # noqa: E402


class AnswerGuardTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.release = threading.Event()
        self.started = threading.Event()

    def slow_answer(self, board, task_id, text, author=None):
        self.calls.append(text)
        self.started.set()
        self.release.wait(5)          # stand in for the 20–40 s CLI call
        return {"ok": True}

    def test_the_second_press_is_refused_while_the_first_is_running(self):
        with mock.patch.object(core, "_answer_now", self.slow_answer):
            first = threading.Thread(target=core.answer_card,
                                     args=("default", "t_guard", "yes"), daemon=True)
            first.start()
            self.assertTrue(self.started.wait(5), "the first answer never started")
            second = core.answer_card("default", "t_guard", "no")
            self.release.set()
            first.join(5)
        self.assertFalse(second["ok"])
        self.assertTrue(second.get("busy"))
        self.assertIn("already answering", second["error"])
        self.assertEqual(self.calls, ["yes"])   # one write, not two

    def test_the_slot_is_free_again_afterwards(self):
        with mock.patch.object(core, "_answer_now", lambda b, t, x, author=None: {"ok": True}):
            self.assertTrue(core.answer_card("default", "t_free", "one")["ok"])
            self.assertTrue(core.answer_card("default", "t_free", "two")["ok"])

    def test_a_failed_write_releases_the_slot(self):
        state = {"n": 0}

        def boom(board, task_id, text, author=None):
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("cli exploded")
            return {"ok": True}

        with mock.patch.object(core, "_answer_now", boom):
            with self.assertRaises(RuntimeError):
                core.answer_card("default", "t_boom", "one")
            self.assertTrue(core.answer_card("default", "t_boom", "two")["ok"])

    def test_two_cards_do_not_block_each_other(self):
        with mock.patch.object(core, "_answer_now", self.slow_answer):
            first = threading.Thread(target=core.answer_card,
                                     args=("default", "t_a", "one"), daemon=True)
            first.start()
            self.assertTrue(self.started.wait(5))
            other = core.answer_card("default", "t_b", "two")
            self.release.set()
            first.join(5)
        self.assertTrue(other["ok"])            # the guard is per card, not global


if __name__ == "__main__":
    unittest.main()
