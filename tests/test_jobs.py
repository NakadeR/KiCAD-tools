from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from review.__main__ import Review
from review.gtk import Gdk
from review import comparison, drawing, project
from review.jobs import JobQueue, State, revalidate
from review.live_board import SyncRequired
from review.project import DesignLocked, Project, edited
from review.revalidation import Conflict


def proposal(blocked=False):
    candidate = SimpleNamespace(
        blocked=blocked,
        findings=[],
        board_only=False,
        changed=[Path("board.kicad_pcb"), Path("board.kicad_sch")],
    )
    option = SimpleNamespace(
        title="A", summary="detail", text="diff", edits=[], candidate=candidate
    )
    return "summary", [option]


class QueueTest(TestCase):
    def setUp(self):
        self.queue = JobQueue()
        self.request = {
            "instruction": "test",
            "page": "pcb",
            "strokes_mm": {"pcb": [[(1, 2)]]},
        }

    def submit(self, automatic=False, multiple=False):
        return self.queue.submit(self.request, b"image", automatic, multiple)

    def test_reply_pins_selected_option_and_survives_clarification(self):
        job = self.submit(multiple=True)
        list(self.queue.startable())
        summary, options = proposal()
        second = proposal()[1][0]
        second.title, second.text = "B", "B diff"
        self.queue.finish(job, (summary, [*options, second]), None)
        job.index = 1
        context = job.reply_context()
        job.index = 0
        self.assertEqual(context["choice"], "B")
        self.assertEqual(context["proposed_diff"], "B diff")
        self.assertEqual(context["target"]["strokes_mm"], self.request["strokes_mm"])
        self.request.update(reply_to=context, instruction="why?")
        child = self.submit()
        list(self.queue.startable())
        self.queue.finish(child, ("explanation", []), None)
        reply = child.reply_context()
        self.assertEqual(reply["history"][0]["choice"], "B")
        self.assertEqual(reply["answer"], "explanation")
        self.assertEqual(reply["proposed_diff"], "B diff")
        self.assertEqual(job.state, State.REVIEW)

    def test_clarification_keeps_target_only_on_same_page_and_revision(self):
        first = self.submit()
        self.request.update(reply_to=first.reply_context(), strokes_mm={})
        child = self.submit()
        self.assertEqual(
            child.reply_context()["target"], first.reply_context()["target"]
        )
        self.assertEqual(child.reply_context(1)["target"], {})
        self.request.update(page="other")
        self.assertFalse(self.submit().reply_context()["target"]["strokes_mm"])
        self.request.update(page="pcb", strokes_mm={"pcb": [[(3, 4)]]})
        target = self.submit().reply_context()["target"]
        self.assertEqual(target["strokes_mm"], {"pcb": [[(3, 4)]]})

    def test_independent_snapshots_and_out_of_order_completion(self):
        first = self.submit()
        self.request["strokes_mm"]["pcb"].clear()
        self.request["instruction"] = "next"
        second = self.submit(multiple=True)
        third = self.submit()
        fourth = self.submit()
        self.assertEqual(list(self.queue.startable()), [first, second])
        self.assertEqual(first.request["strokes_mm"]["pcb"], [[(1, 2)]])
        self.assertEqual(first.request["instruction"], "test")
        self.assertEqual(second.request["strokes_mm"]["pcb"], [])
        self.assertEqual(third.state, State.QUEUED)
        third.retire(State.DISCARDED)
        self.queue.finish(second, ("answer", []), None)
        self.assertEqual(list(self.queue.startable()), [fourth])
        self.queue.finish(fourth, None, ValueError("failed"))
        self.queue.finish(first, proposal(), None)
        self.assertEqual(first.state, State.REVIEW)
        self.assertEqual(first.image, b"")
        self.assertEqual(second.summary, "answer")
        self.assertEqual(second.state, State.ANSWER)
        self.assertEqual(third.image, b"")
        self.assertEqual(fourth.error, "failed")
        self.assertFalse(self.queue.working)
        self.assertTrue(self.queue.pending)
        first.retire(State.DISCARDED)
        self.assertFalse(self.queue.pending)

    @patch("review.jobs.monotonic")
    def test_estimates_include_wait_validation_and_mode_history(self, clock):
        clock.return_value = 100
        first, second, third, fourth = (
            self.submit(),
            self.submit(multiple=True),
            self.submit(),
            self.submit(),
        )
        list(self.queue.startable())
        clock.return_value = 110
        self.assertEqual(
            self.queue.estimates(), {first: 80, second: 140, third: 170, fourth: 230}
        )
        self.queue.checking(first)
        self.assertEqual(self.queue.estimates()[first], 20)
        clock.return_value = 119
        self.queue.finish(first, proposal(), None)
        self.assertEqual(list(self.queue.startable()), [third])
        self.assertEqual(self.queue.estimates(), {second: 131, third: 19, fourth: 38})
        clock.return_value = 139
        self.assertLess(self.queue.estimates()[third], 0)
        self.queue.checking(third)
        self.assertEqual(self.queue.estimates()[third], 9)

    def test_one_writer_and_no_stale_auto_apply(self):
        first, second, running, waiting = [
            self.submit(automatic=True) for _ in range(4)
        ]
        list(self.queue.startable())
        self.queue.finish(first, proposal(), None)
        self.assertEqual(list(self.queue.startable()), [running])
        self.queue.finish(second, proposal(), None)
        self.assertTrue(self.queue.begin_publish(second, True))
        self.assertFalse(self.queue.begin_publish(first, True))
        self.queue.published(second, "backup", None)
        self.assertEqual(second.state, State.APPLIED)
        self.assertIn("backup", second.summary)
        self.assertEqual(first.state, State.STALE)
        self.assertEqual(waiting.state, State.STALE)
        self.assertEqual(list(self.queue.startable()), [])
        self.queue.finish(running, proposal(), None)
        self.assertEqual(running.state, State.STALE)
        self.assertIsNone(running.option)
        self.assertFalse(self.queue.begin_publish(running, True))
        self.assertFalse(self.queue.pending)
        self.assertEqual(self.submit().revision, 1)

    def test_approval_and_failure_do_not_invalidate_other_results(self):
        with self.assertRaises(ValueError):
            self.submit(automatic=True, multiple=True)
        manual = self.submit()
        blocked = self.submit(automatic=True)
        list(self.queue.startable())
        self.queue.finish(blocked, proposal(blocked=True), None)
        self.assertFalse(self.queue.begin_publish(blocked, True))
        self.assertFalse(self.queue.begin_publish(blocked, False))
        self.queue.finish(manual, proposal(), None)
        self.assertFalse(self.queue.begin_publish(manual, True))
        self.assertTrue(self.queue.begin_publish(manual, False))
        self.queue.published(manual, None, ValueError("locked"))
        self.assertEqual(manual.error, "locked")
        self.assertEqual(self.queue.revision, 0)
        self.assertTrue(self.queue.begin_publish(manual, False))
        self.queue.published(manual, "backup", None)
        self.assertEqual(blocked.state, State.STALE)

    def test_auto_failure_requires_explicit_retry(self):
        job = self.submit(automatic=True)
        list(self.queue.startable())
        self.queue.finish(job, proposal(), None)
        self.assertTrue(self.queue.begin_publish(job, True))
        self.queue.published(job, None, ValueError("conflict"))
        self.assertEqual(job.state, State.REVIEW)
        self.assertFalse(self.queue.begin_publish(job, True))
        self.assertTrue(self.queue.begin_publish(job, False))

    def test_locks_follow_the_chosen_alternative(self):
        job = self.submit(multiple=True)
        next(self.queue.startable())
        first = proposal()[1][0]
        first.candidate.changed = [Path("demo.kicad_sch")]
        second = proposal()[1][0]
        second.title = "B"
        second.candidate.changed = [Path("demo.kicad_pcb")]
        second.candidate.board_only = True
        locks = (Path("demo.kicad_pro"), Path("demo.kicad_sch"))
        self.queue.finish(job, ("choose", [first, second]), None, locks=locks)
        self.assertEqual(job.status, "ロック中")
        self.assertEqual(job.target_locks, (Path("demo.kicad_sch"),))
        self.assertFalse(self.queue.begin_publish(job, False))
        job.index = 1
        self.assertEqual(job.target_locks, ())
        self.assertFalse(job.editor_target)
        self.assertFalse(self.queue.begin_publish(job, False, editor=True))
        self.assertTrue(self.queue.begin_publish(job, False))

    def test_auto_publish_with_project_manager_lock_only(self):
        job = self.submit(automatic=True)
        next(self.queue.startable())
        self.queue.finish(job, proposal(), None, locks=(Path("board.kicad_pro"),))
        self.assertEqual(job.state, State.READY)
        self.assertTrue(self.queue.begin_publish(job, True))

    def test_lock_acquired_during_publish_preserves_candidate_and_stops_auto_retry(
        self,
    ):
        job = self.submit(automatic=True)
        next(self.queue.startable())
        self.queue.finish(job, proposal(), None)
        candidate = job.option
        self.assertTrue(self.queue.begin_publish(job, True))
        self.queue.published(job, None, DesignLocked(["board.kicad_pcb"]))
        self.assertEqual(job.status, "ロック中")
        self.assertIs(job.option, candidate)
        self.assertFalse(job.error)
        self.assertFalse(self.queue.begin_publish(job, False))
        job.locks = ()
        self.assertFalse(self.queue.begin_publish(job, True))
        self.assertTrue(self.queue.begin_publish(job, False))

    def test_archived_request_has_no_active_actions(self):
        job = self.submit()
        next(self.queue.startable())
        self.queue.finish(job, proposal(), None)
        job.archived = True
        self.assertFalse(self.queue.begin_publish(job, False))
        job.suspend_preview()
        self.assertEqual(job.state, State.SAVED)
        self.assertIsNone(job.option)
        self.assertFalse(self.queue.pending)
        self.request["reply_to"] = job.reply_context()
        with self.assertRaises(ValueError):
            self.submit()


class RecheckTest(TestCase):
    def setUp(self):
        self.queue = JobQueue()
        self.path = Path("demo.kicad_pcb")
        self.original = Project(
            Path("."),
            "demo",
            {
                self.path: b'(kicad_pcb (footprint "R1" (at 1 2)) (footprint "R2" (at 5 6)))'
            },
        )
        self.latest = edited(self.original, [self.edit("(at 1 2)", "(at 2 2)")])
        self.pages = {"pcb": drawing.Drawing((0, 0, 10, 10), {}, {}, {}, True)}
        self.check = self.enterContext(
            patch.object(project, "check", return_value=Counter())
        )
        self.enterContext(patch.object(drawing, "load", return_value=self.pages))
        self.enterContext(
            patch.object(comparison.codex, "ask", side_effect=AssertionError)
        )

    def edit(self, before, after):
        return dict(file=str(self.path), before=before, after=after)

    def submit(self, multiple=False):
        request = dict(page="pcb", instruction="test", selected=["R2"])
        job = self.queue.submit(request, b"image", not multiple, multiple)
        job.origin = self.original, self.pages
        return job

    def result(self, *edits):
        return comparison.validate_options(
            self.original,
            self.pages,
            "summary",
            [
                dict(title=title, summary="", edits=[edit])
                for title, edit in zip("AB", edits)
            ],
        )

    def check_again(self, job, source=None):
        return revalidate(
            job, source or self.latest, self.pages, comparison.validate_options
        )

    def test_ready_running_and_waiting_recheck_without_automatic_publish(self):
        writer, ready, running, waiting = [self.submit() for _ in range(4)]
        self.assertEqual(list(self.queue.startable()), [writer, ready])
        self.queue.finish(writer, self.result(self.edit("(at 1 2)", "(at 2 2)")), None)
        self.assertEqual(list(self.queue.startable()), [running])
        result = self.result(self.edit("(at 5 6)", "(at 7 6)"))
        self.queue.finish(ready, result, None)
        self.assertTrue(self.queue.begin_publish(writer, True))
        self.queue.published(writer, "backup", None, source_id="new")
        self.assertEqual(ready.state, State.QUEUED)
        self.assertTrue(ready.rechecking)
        self.assertIsNone(ready.option)
        self.assertEqual(running.state, State.RUNNING)
        self.assertEqual(waiting.origin, (self.original, self.pages))
        self.assertEqual(waiting.image, b"image")
        self.queue.finish(running, result, None)
        self.assertEqual(list(self.queue.startable()), [ready, running])
        for job in (ready, running):
            self.queue.finish(job, self.check_again(job), None)
        self.assertEqual(list(self.queue.startable()), [waiting])
        self.queue.finish(waiting, result, None)
        self.assertEqual(list(self.queue.startable()), [waiting])
        self.queue.finish(waiting, self.check_again(waiting), None)
        for job in (ready, running, waiting):
            self.assertEqual(job.state, State.REVIEW)
            self.assertFalse(self.queue.begin_publish(job, True))
            self.assertEqual(job.reviewed_source, "new")
            self.assertEqual(job.revision, self.queue.revision)
            self.assertIs(job.option.candidate.source, self.latest)
            self.assertIn(b"(at 2 2)", job.option.candidate.result.files[self.path])
            self.assertIn(b"(at 7 6)", job.option.candidate.result.files[self.path])
            self.assertEqual(job.request["selected"], ["R2"])
            reply = job.reply_context(self.queue.revision)
            self.assertEqual(reply["target"], {})
            self.assertIn("(at 7 6)", reply["proposed_diff"])
        self.assertTrue(self.queue.begin_publish(ready, False))

    def test_conflicting_alternative_removed_and_transient_failure_retryable(self):
        job = self.submit(multiple=True)
        next(self.queue.startable())
        result = self.result(
            self.edit("(at 1 2)", "(at 3 2)"), self.edit("(at 5 6)", "(at 9 6)")
        )
        self.queue.finish(job, result, None)
        job.index = 1
        self.queue.invalidate_previous(source_id="new")
        next(self.queue.startable())
        self.queue.finish(job, None, RuntimeError("temporary"))
        self.assertEqual(job.state, State.SAVED)
        self.assertTrue(job.rechecking)
        self.assertIsNone(job.reviewed_source)
        job.state = State.QUEUED
        next(self.queue.startable())
        self.queue.finish(job, self.check_again(job), None)
        self.assertEqual(job.state, State.REVIEW)
        self.assertEqual(job.option.title, "B")
        self.assertEqual(len(job.options), 1)
        self.assertIn("A を除外", job.summary)

    def test_same_item_ambiguous_anchor_and_duplicate_insertion_are_conflicts(self):
        anchor = '(footprint "R2"'
        insert = self.edit(anchor, '(gr_text "added") ' + anchor)
        change = self.edit("(at 5 6)", "(at 8 6)")
        for proposed, external in (
            (change, self.edit('"R2"', '"R3"')),
            (change, self.edit("(at 1 2)", "(at 5 6)")),
            (insert, insert),
            (
                self.edit(anchor, '(gr_text "one" (uuid "duplicate")) ' + anchor),
                self.edit(anchor, '(gr_text "two" (uuid "duplicate")) ' + anchor),
            ),
            (
                self.edit(
                    anchor, '(footprint "P" (property "Reference" "TP1")) ' + anchor
                ),
                self.edit(
                    anchor, '(footprint "T" (property "Reference" "TP1")) ' + anchor
                ),
            ),
        ):
            with self.subTest(proposed=proposed):
                job = self.submit()
                next(self.queue.startable())
                self.queue.finish(job, self.result(proposed), None)
                self.queue.invalidate_previous(source_id="changed")
                next(self.queue.startable())
                latest = edited(self.original, [external])
                with self.assertRaises(Conflict) as failure:
                    self.check_again(job, latest)
                self.queue.finish(job, None, failure.exception)
                self.assertEqual(job.state, State.STALE)
                self.assertFalse(self.queue.begin_publish(job, False))

    def test_new_drc_error_after_recheck_prohibits_both_publish_modes(self):
        job = self.submit()
        next(self.queue.startable())
        self.queue.finish(job, self.result(self.edit("(at 5 6)", "(at 8 6)")), None)
        self.queue.invalidate_previous(source_id="new")
        next(self.queue.startable())
        self.check.side_effect = (Counter(), Counter({("clearance", "error"): 1}))
        self.queue.finish(job, self.check_again(job), None)
        self.assertEqual(job.status, "反映不可")
        self.assertFalse(self.queue.begin_publish(job, True))
        self.assertFalse(self.queue.begin_publish(job, False))

    def test_another_save_during_recheck_discards_intermediate_preview(self):
        job = self.submit()
        next(self.queue.startable())
        self.queue.finish(job, self.result(self.edit("(at 5 6)", "(at 8 6)")), None)
        self.queue.invalidate_previous(source_id="one")
        next(self.queue.startable())
        interim = self.check_again(job)
        self.queue.invalidate_previous(source_id="two")
        self.queue.finish(job, interim, None)
        self.assertEqual(job.state, State.QUEUED)
        self.assertIsNone(job.option)
        next(self.queue.startable())
        latest = edited(self.latest, [self.edit("(at 2 2)", "(at 3 2)")])
        self.queue.finish(job, self.check_again(job, latest), None)
        self.assertEqual(job.reviewed_source, "two")
        self.assertIs(job.option.candidate.source, latest)

    def test_uncertain_write_invalidates_even_late_and_queued_work(self):
        writer, running, waiting = [self.submit() for _ in range(3)]
        list(self.queue.startable())
        result = self.result(self.edit("(at 5 6)", "(at 4 6)"))
        self.queue.finish(writer, result, None)
        self.assertTrue(self.queue.begin_publish(writer, True))
        self.queue.published(writer, None, SyncRequired("uncertain"), source_id="new")
        self.queue.finish(running, result, None)
        self.assertTrue(self.queue.requires_reload)
        self.assertEqual(waiting.state, State.STALE)
        self.assertEqual(running.state, State.STALE)
        self.assertFalse(list(self.queue.startable()))


class PromptTest(TestCase):
    def test_enter_newline_and_ime(self):
        view = Mock()
        window = Mock()
        for key in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            event = SimpleNamespace(keyval=key, state=0)
            view.im_context_filter_keypress.return_value = True
            self.assertTrue(Review.prompt_key(window, view, event))
            window.submit.assert_not_called()
            view.im_context_filter_keypress.return_value = False
            event.state = Gdk.ModifierType.CONTROL_MASK
            self.assertTrue(Review.prompt_key(window, view, event))
            window.prompt.insert_at_cursor.assert_called_once_with("\n")
            window.submit.assert_not_called()
            event.state = 0
            self.assertTrue(Review.prompt_key(window, view, event))
            window.submit.assert_called_once_with()
            window.reset_mock()
