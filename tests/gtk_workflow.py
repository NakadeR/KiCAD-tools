"""Display-required integration test. Uses synthetic geometry and local stub answers."""

from collections import Counter
from pathlib import Path
import os
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase, main
from unittest.mock import patch

from review import (
    codex,
    comparison,
    drawing,
    live_board,
    notifications,
    project,
    speech,
)
from review.connection import Connection, Probe
from review.history import History
from review.__main__ import Review
from review.gtk import Gtk
from review.items import Item
from review.jobs import State


class PanelTest(TestCase):
    def setUp(self):
        self.probe = self.enterContext(
            patch.object(Probe, "check", return_value=Connection.SAVED)
        )
        self.notices = self.enterContext(patch.object(notifications, "send"))

    def wait(self, condition):
        deadline = monotonic() + 8
        while not condition():
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            sleep(0.01)
            self.assertLess(monotonic(), deadline)

    def open_stub(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=root))
        pages = {"基板": drawing.Drawing((0, 0, 20, 20), {}, {}, {}, True)}
        self.enterContext(patch.object(drawing, "load", return_value=pages))
        self.checks = self.enterContext(
            patch.object(project, "check", return_value=Counter())
        )
        path = Path(root) / "demo.kicad_pcb"
        path.write_text("original")
        self.ask = self.enterContext(patch.object(codex, "ask"))
        self.ask.return_value = dict(
            summary="proposal",
            edits=[dict(file=path.name, before="original", after="updated")],
        )
        window = Review(path)
        self.addCleanup(window.destroy)
        self.wait(lambda: not window.busy and window.canvas.get_allocated_width() > 1)
        return window, path

    def check_lock_release(self, automatic):
        window, path = self.open_stub()
        lock = path.with_name(f"~{path.name}.lck")
        lock.write_text("busy")
        window.mode.set_active(int(automatic))
        window.prompt.set_text("update")
        window.send.clicked()
        job = window.current
        self.wait(lambda: job.locks and not window.queue.working)
        self.assertEqual(job.status, "確認待ち")
        self.assertFalse(job.error)
        self.assertTrue(window.lock_notice.get_visible())
        self.assertIn(path.name, window.lock_notice.get_text())
        self.assertFalse(window.apply.get_sensitive())
        self.assertEqual(window.requests.rows["0"][1], "確認待ち")
        self.assertTrue(window.apply_in_editor.get_visible())
        self.assertTrue(window.apply_in_editor.get_sensitive())
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(lock.read_text(), "busy")
        lock.unlink()
        self.wait(lambda: window.apply.get_sensitive())
        self.assertFalse(window.apply_in_editor.get_visible())
        self.assertFalse(window.lock_notice.get_visible())
        self.assertEqual(job.state, State.REVIEW)
        self.assertEqual(path.read_text(), "original")
        window.apply.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(job.state, State.APPLIED)
        self.assertEqual(path.read_text(), "updated")
        self.ask.assert_called_once()

    def test_manual_lock_release(self):
        self.check_lock_release(False)

    def test_offline_save_and_confirm_with_project_manager_lock(self):
        self.probe.return_value = Connection.OFFLINE
        window, path = self.open_stub()
        project_file = path.with_suffix(".kicad_pro")
        project_file.write_text("{}")
        lock = path.with_name(f"~{project_file.name}.lck")
        lock.write_text("manager")
        window.reload.clicked()
        self.wait(lambda: not window.busy and window.connection is Connection.OFFLINE)
        window.prompt.set_text("update offline")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        job = window.current
        self.assertEqual(job.locks, (Path(project_file.name),))
        self.assertTrue(window.save_target.get_visible())
        self.assertIn(path.name, window.save_target.get_text())
        self.assertIn(str(path), window.apply.get_tooltip_text())
        self.assertEqual(window.apply.get_label(), "保存して確定")
        self.assertTrue(window.apply.get_sensitive())
        self.assertFalse(window.apply_in_editor.get_visible())
        self.assertEqual(path.read_text(), "original")
        with patch.object(live_board, "publish", side_effect=AssertionError) as live:
            window.apply.clicked()
            self.wait(lambda: not window.queue.working)
            live.assert_not_called()
        self.assertEqual(job.state, State.APPLIED)
        self.assertEqual(path.read_text(), "updated")
        self.assertEqual(lock.read_text(), "manager")
        self.assertFalse(window.save_target.get_visible())
        self.assertIn(path.name, job.summary)
        backup = Path(job.summary.split("\nバックアップ\n")[-1])
        self.assertEqual((backup / path.name).read_text(), "original")
        window.reload.clicked()
        self.wait(lambda: not window.busy)
        self.assertEqual(window.current.status, "保存済み")
        self.assertEqual(window.source.files[Path(path.name)], b"updated")
        self.ask.assert_called_once()

    def test_connection_indicator_explains_manager_and_endpoint(self):
        self.probe.return_value = Connection.NO_EDITOR
        window, _ = self.open_stub()
        self.wait(lambda: window.connection is Connection.NO_EDITOR)
        self.assertIn("基板待ち", window.indicator.get_label())
        self.assertIn("プロジェクトマネージャー", window.indicator.get_tooltip_text())
        self.probe.return_value = Connection.SAVED
        window.watch.probe.detail = "ipc:///mock/api-42.sock"
        window.indicator.clicked()
        self.wait(lambda: window.connection is Connection.SAVED)
        self.assertIn("api-42.sock", window.indicator.get_tooltip_text())
        self.assertNotIn(
            "プロジェクトマネージャー", window.indicator.get_tooltip_text()
        )

    def saved_offline(self, automatic=False):
        self.probe.return_value = Connection.OFFLINE
        window, path = self.open_stub()
        window.mode.set_active(int(automatic))
        window.prompt.set_text("save for undo")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        if not automatic:
            window.apply.clicked()
            self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.APPLIED)
        self.assertEqual(path.read_text(), "updated")
        self.assertTrue(window.revert.get_visible())
        return window, path

    def test_revert_from_history_preview_cancel_save_and_reopen(self):
        window, path = self.saved_offline(automatic=True)
        window.destroy()
        restored = Review(path)
        self.addCleanup(restored.destroy)
        self.wait(lambda: not restored.busy and restored.current is not None)
        job = restored.current
        self.assertTrue(restored.revert.get_visible())
        restored.mode.set_active(1)
        restored.prompt.set_text("keep my draft")
        restored.canvas.view.strokes = [[(1, 2), (3, 4)]]
        with patch.object(live_board, "publish", side_effect=AssertionError) as live:
            restored.revert.clicked()
            self.wait(lambda: restored.confirm_revert.get_sensitive())
            self.assertEqual(restored.compare.get_active(), 2)
            self.assertFalse(restored.apply.get_visible())
            self.assertTrue(restored.cancel_revert.get_visible())
            self.assertEqual(path.read_text(), "updated")
            restored.cancel_revert.clicked()
            self.assertEqual(restored.compare.get_active(), 0)
            self.assertEqual(path.read_text(), "updated")
            self.assertIsNone(restored.option)
            restored.revert.clicked()
            self.wait(lambda: restored.confirm_revert.get_sensitive())
            restored.confirm_revert.clicked()
            self.wait(lambda: not restored.queue.working)
            live.assert_not_called()
        self.assertEqual(job.state, State.REVERTED)
        self.assertTrue(restored.revert.get_visible())
        self.assertEqual(restored.revert.get_label(), "再反映…")
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(restored.source.files[Path(path.name)], b"original")
        backup = Path(job.summary.split("取り消し前のバックアップ\n")[-1])
        self.assertEqual((backup / path.name).read_text(), "updated")
        self.assertEqual(restored.canvas.view.strokes, [[(1, 2), (3, 4)]])
        self.assertEqual(restored.prompt.get_char_count(), len("keep my draft"))
        restored.reload.clicked()
        self.wait(lambda: not restored.busy)
        self.assertEqual(restored.current.state, State.REVERTED)
        self.assertTrue(restored.revert.get_visible())
        self.assertEqual(restored.reply.get_label(), "返信")
        self.assertNotIn(str(backup), restored.current.reply_context()["answer"])
        restored.mode.set_active(1)
        restored.revert.clicked()
        self.wait(lambda: restored.confirm_revert.get_sensitive())
        self.assertEqual(restored.compare.get_active(), 2)
        self.assertEqual(restored.confirm_revert.get_label(), "再反映して保存")
        self.assertEqual(path.read_text(), "original")
        restored.cancel_revert.clicked()
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(restored.current.state, State.REVERTED)
        restored.revert.clicked()
        self.wait(lambda: restored.confirm_revert.get_sensitive())
        with patch.object(live_board, "publish", side_effect=AssertionError) as live:
            restored.confirm_revert.clicked()
            self.wait(lambda: not restored.queue.working)
            live.assert_not_called()
        self.assertEqual(path.read_text(), "updated")
        self.assertEqual(restored.current.state, State.APPLIED)
        self.assertEqual(restored.revert.get_label(), "元に戻す…")
        self.assertEqual(len(restored.queue.jobs), 1)
        new_backup = Path(
            restored.current.summary.split("再反映前のバックアップ\n")[-1]
        )
        self.assertEqual((new_backup / path.name).read_text(), "original")
        self.assertEqual((backup / path.name).read_text(), "updated")
        self.ask.assert_called_once()

    def test_redo_blocks_locked_file_and_late_external_save(self):
        window, path = self.saved_offline()
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        window.confirm_revert.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.REVERTED)
        lock = path.with_name(f"~{path.name}.lck")
        lock.touch()
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_visible())
        self.assertFalse(window.confirm_revert.get_sensitive())
        self.assertFalse(window.apply_in_editor.get_visible())
        lock.unlink()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        path.write_text("external")
        window.confirm_revert.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.REVERTED)
        self.assertEqual(window.revert.get_label(), "再反映…")
        self.assertIn("再反映できません", window.current.error)
        self.assertEqual(path.read_text(), "external")
        self.ask.assert_called_once()

    def test_reapply_reply_after_restoring_its_thread_and_rechecking(self):
        window, path = self.saved_offline()
        parent = window.current
        self.ask.return_value = dict(
            summary="reply",
            edits=[dict(file=path.name, before="updated", after="second")],
        )
        window.reply.clicked()
        window.prompt.set_text("follow up")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        window.apply.clicked()
        self.wait(lambda: not window.queue.working)
        reply = window.current
        self.assertEqual(reply.root_number, parent.number)
        self.assertEqual(path.read_text(), "second")
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        window.confirm_revert.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(path.read_text(), "updated")
        window.archive.clicked()
        window.archives.clicked()
        window.requests.select_number(reply.number)
        self.assertFalse(window.actions.get_visible())
        window.restore.clicked()
        self.assertIs(window.current, reply)
        self.assertEqual(window.revert.get_label(), "再反映…")
        self.checks.side_effect = [Counter(), Counter({("DRC", "error"): 1})]
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_visible())
        self.assertFalse(window.confirm_revert.get_sensitive())
        self.assertEqual(path.read_text(), "updated")
        window.cancel_revert.clicked()
        self.checks.side_effect = None
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        window.confirm_revert.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(path.read_text(), "second")
        self.assertEqual(reply.state, State.APPLIED)
        self.assertEqual(reply.undo_record["generation"], 2)
        self.assertNotIn("generation", parent.undo_record)
        self.assertEqual(self.ask.call_count, 2)

    def test_revert_respects_locks_and_detects_a_save_after_preview(self):
        window, path = self.saved_offline()
        lock = path.with_name(f"~{path.name}.lck")
        lock.touch()
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_visible())
        self.assertFalse(window.confirm_revert.get_sensitive())
        self.assertFalse(window.apply_in_editor.get_visible())
        self.assertTrue(window.lock_notice.get_visible())
        self.assertEqual(path.read_text(), "updated")
        lock.unlink()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        path.write_text("external")
        window.confirm_revert.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.APPLIED)
        self.assertEqual(path.read_text(), "external")
        self.assertIn("取り消せません", window.current.error)
        self.assertTrue(window.revert.get_visible())

    def test_revert_blocked_by_failed_checks_and_archive_in_another_window(self):
        window, path = self.saved_offline()
        self.checks.side_effect = [Counter(), Counter({("DRC", "error"): 1})]
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_visible())
        self.assertFalse(window.confirm_revert.get_sensitive())
        self.assertEqual(path.read_text(), "updated")
        window.cancel_revert.clicked()
        self.checks.side_effect = None
        window.revert.clicked()
        self.wait(lambda: window.confirm_revert.get_sensitive())
        other = History(window.source)
        jobs = other.load(window.source_id)[0].jobs
        other.set_archived(jobs, True)
        window.confirm_revert.clicked()
        self.assertEqual(window.current.state, State.APPLIED)
        self.assertEqual(path.read_text(), "updated")
        self.assertTrue(window.warning.get_visible())

    def test_status_and_automatic_sync_keep_working_view(self):
        window, path = self.open_stub()
        self.wait(lambda: window.connection is Connection.SAVED)
        self.probe.return_value = Connection.UNSAVED
        window.indicator.clicked()
        self.wait(lambda: "要保存" in window.indicator.get_label())
        view = window.canvas.view
        view.framed = None
        view.scale = 15
        view.region = ((1, 2), (6, 7))
        view.strokes = [[(3, 4), (5, 6)]]
        view.hidden.add("F.Mask")
        window.prompt.set_text("new draft")
        self.probe.return_value = Connection.SAVED
        path.write_text("saved by KiCad")
        self.wait(lambda: window.refreshing)
        self.assertTrue(window.canvas.get_sensitive())
        self.assertFalse(window.send.get_sensitive())
        self.wait(lambda: window.source.files[Path(path.name)] == b"saved by KiCad")
        self.wait(lambda: window.connection is Connection.SAVED)
        self.assertIs(view, window.canvas.view)
        self.assertEqual(view.scale, 15)
        self.assertEqual(view.region, ((1, 2), (6, 7)))
        self.assertEqual(view.strokes, [[(3, 4), (5, 6)]])
        self.assertIn("F.Mask", view.hidden)
        self.assertEqual(
            window.prompt.get_text(*window.prompt.get_bounds(), False), "new draft"
        )
        self.assertTrue(window.send.get_sensitive())
        self.assertFalse(window.busy)
        self.ask.assert_not_called()

    def test_proposal_jump_and_overflow_reveal_hidden_layer(self):
        window, _ = self.open_stub()
        visible = drawing.Drawing(
            (0, 0, 30, 30),
            {},
            {},
            {},
            True,
            [
                Item(str(i), "track", [i, i, i + 1, i], ["F.Cu"], net="GND")
                for i in range(5)
            ],
            layers={"F.Cu": "F.Cu", "B.Cu": "B.Cu"},
            copper=["F.Cu", "B.Cu"],
        )
        with patch.object(drawing, "load", return_value={"基板": visible}):
            window.prompt.set_text("new tracks")
            window.send.clicked()
            self.wait(lambda: not window.queue.working)
        view = window.canvas.view
        view.hidden.add("F.Cu")
        view.focus_layer = "B.Cu"
        view.strokes = [[(3, 4), (5, 6)]]
        (box,) = window.links.view.get_children()
        first, _, _, more = box.get_children()
        self.wait(lambda: first.get_allocated_width() > 200)
        self.assertIn("GND", first.get_accessible().get_name())
        first.clicked()
        self.assertEqual(window.compare.get_active(), 2)
        self.assertNotIn("F.Cu", view.hidden)
        self.assertIsNone(view.focus_layer)
        self.assertEqual(view.framed, (-4, -4, 9, 8))
        more.set_active(True)
        index = more.get_popover().get_child()
        self.assertEqual(len(index.rows), 5)
        index.activate(None, Gtk.TreePath.new_from_string("4"), None)
        self.assertEqual(view.framed, (0, 0, 9, 8))
        self.assertEqual(view.strokes, [[(3, 4), (5, 6)]])
        window.discard()
        self.assertFalse(window.links.view.get_children())

    def test_external_save_rechecks_then_conflicts_without_resending(self):
        window, path = self.open_stub()
        window.prompt.set_text("update")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        job = window.current
        window.choose_option(0)
        window.reply.clicked()
        window.prompt.set_text("keep this draft")
        path.write_text("original second")
        self.wait(lambda: job.rebased and job.state == State.REVIEW)
        self.assertEqual(window.reply_to["revision"], window.queue.revision)
        self.assertIn("updated second", window.reply_to["proposed_diff"])
        self.assertEqual(window.prompt.get_char_count(), len("keep this draft"))
        self.assertEqual(
            job.option.candidate.result.files[Path(path.name)], b"updated second"
        )
        self.assertIs(window.canvas.page, window.pages["基板"])
        self.assertTrue(window.apply.get_sensitive())
        self.assertEqual(path.read_text(), "original second")
        path.write_text("conflict")
        self.wait(lambda: job.state == State.STALE)
        self.assertFalse(window.apply.get_sensitive())
        self.assertEqual(path.read_text(), "conflict")
        self.ask.assert_called_once()

    def test_concurrent_result_rechecked_against_applied_change_and_notified(self):
        window, path = self.open_stub()
        release = Event()
        self.addCleanup(release.set)

        def generate(source, request, *args, **kwargs):
            if request["instruction"] == "first":
                before, after = "ori", "ORI"
            else:
                self.assertTrue(release.wait(6))
                before, after = "nal", "NAL"
            return dict(
                summary="result",
                edits=[dict(file=path.name, before=before, after=after)],
            )

        self.ask.side_effect = generate
        window.prompt.set_text("first")
        window.send.clicked()
        self.wait(lambda: window.current.state == State.REVIEW)
        first = window.current
        window.mode.set_active(1)
        window.prompt.set_text("second")
        window.send.clicked()
        second = window.current
        window.requests.select_number(first.number)
        window.apply.clicked()
        self.wait(lambda: first.state == State.APPLIED)
        release.set()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(second.state, State.REVIEW)
        self.assertTrue(second.rebased)
        self.assertEqual(path.read_text(), "ORIginal")
        self.assertEqual(self.ask.call_count, 2)
        self.wait(lambda: self.notices.call_count == 3)
        self.assertEqual([c.args[0] for c in self.notices.call_args_list], [1, 1, 2])
        window.requests.select_number(second.number)
        self.assertNotIn("自動", window.requests.rows["1"][0])
        window.apply.clicked()
        self.wait(lambda: second.state == State.APPLIED)
        self.assertEqual(path.read_text(), "ORIgiNAL")

    def test_muted_notifications_persist_without_blocking_review(self):
        window, _ = self.open_stub()
        window.bell.set_active(False)
        window.prompt.set_text("quiet")
        window.send.clicked()
        self.wait(lambda: window.current.state == State.REVIEW)
        window.reload.clicked()
        self.wait(lambda: not window.busy and not window.queue.working)
        self.assertFalse(window.bell.get_active())
        self.notices.assert_not_called()
        window.bell.clicked()
        window.apply.clicked()
        self.wait(lambda: self.notices.called)
        self.assertEqual(window.current.state, State.APPLIED)

    def test_automatic_lock_release_requires_manual_retry(self):
        self.check_lock_release(True)

    def test_reopen_locked_proposal_after_connection_failure(self):
        window, path = self.open_stub()
        path.with_name(f"~{path.name}.lck").write_text("busy")
        window.prompt.set_text("update")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        with patch.object(live_board, "publish", side_effect=RuntimeError("offline")):
            window.apply_in_editor.clicked()
            self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.error, "offline")
        window.destroy()

        restored = Review(path)
        self.addCleanup(restored.destroy)
        self.wait(lambda: not restored.busy and not restored.queue.working)
        self.assertEqual(restored.current.state, State.REVIEW)
        self.assertFalse(restored.current.error)
        self.assertTrue(restored.apply_in_editor.get_sensitive())
        self.assertFalse(restored.apply.get_visible())
        self.assertEqual(path.read_text(), "original")
        self.ask.assert_called_once()

    def test_editor_button_uses_saved_board_for_next_request(self):
        window, path = self.open_stub()
        lock = path.with_name(f"~{path.name}.lck")
        lock.write_text("busy")
        window.prompt.set_text("update")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertTrue(window.apply_in_editor.get_visible())
        self.assertFalse(window.apply.get_visible())
        self.assertTrue(window.apply_in_editor.get_sensitive())
        candidate = window.current.option.candidate
        saved = project.edited(
            candidate.source,
            [dict(file=path.name, before="original", after="saved by editor")],
        )
        with (
            patch.object(
                live_board, "publish", return_value=(path.parent / "backup", saved)
            ) as publish,
            patch.object(project.Candidate, "publish", side_effect=AssertionError),
        ):
            window.apply_in_editor.clicked()
            self.wait(lambda: not window.queue.working)
        publish.assert_called_once_with(candidate, approved=True)
        self.assertIs(window.source, saved)
        self.assertEqual(window.current.state, State.APPLIED)
        self.assertEqual(lock.read_text(), "busy")
        self.assertEqual(path.read_text(), "original")

    def test_uncertain_save_requires_reload_before_sending(self):
        window, path = self.open_stub()
        path.with_name(f"~{path.name}.lck").write_text("busy")
        window.prompt.set_text("update")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        with patch.object(
            live_board, "publish", side_effect=live_board.SyncRequired("check")
        ):
            window.apply_in_editor.clicked()
            self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.INTERRUPTED)
        self.assertFalse(window.send.get_sensitive())
        self.assertTrue(window.reload.get_sensitive())
        window.reload.clicked()
        self.wait(lambda: not window.busy)
        self.assertTrue(window.send.get_sensitive())
        self.ask.assert_called_once()

    def test_another_window_archived_proposal_cannot_publish(self):
        window, path = self.open_stub()
        window.prompt.set_text("update")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        history = History(window.source)
        queue, _ = history.load(window.source_id)
        history.set_archived(queue.jobs, True)
        window.apply.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(path.read_text(), "original")
        self.assertEqual(window.current.state, State.REVIEW)
        self.assertTrue(window.warning.get_visible())

    def test_archive_restore_and_delete_thread(self):
        window, path = self.open_stub()
        window.prompt.set_text("original thread")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.state, State.REVIEW)
        gate = Event()

        def answer(*args, **kwargs):
            gate.wait(5)
            return dict(summary="answer", edits=[])

        self.ask.side_effect = answer
        window.reply.clicked()
        window.prompt.set_text("reply")
        window.send.clicked()
        window.requests.select_number(1)
        self.assertFalse(window.archive.get_sensitive())
        gate.set()
        self.wait(lambda: not window.queue.working)
        window.prompt.set_text("independent")
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        window.requests.select_number(2)
        window.reply.clicked()
        window.prompt.set_text("keep my draft")
        self.assertTrue(window.archive.get_sensitive())
        window.archive.clicked()
        self.assertEqual(set(window.requests.by_number), {3})
        self.assertIsNone(window.reply_to)
        self.assertFalse(window.queue.pending)
        window.reload.clicked()
        self.wait(lambda: not window.busy)
        self.assertEqual(window.current.number, 3)
        self.assertEqual(
            window.prompt.get_text(*window.prompt.get_bounds(), False), "keep my draft"
        )
        self.assertIsNone(window.reply_to)
        self.assertTrue(window.archives.get_visible())
        window.archives.clicked()
        window.requests.select_number(1)
        self.assertFalse(window.actions.get_visible())
        self.assertTrue(window.archive_actions.get_visible())
        self.assertEqual(window.requests.rows["0:0"][3].number, 2)
        self.assertFalse(window.queue.working)
        self.assertEqual(self.checks.call_count, 2)
        window.restore.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.number, 1)
        self.assertEqual(window.current.state, State.REVIEW)
        self.assertEqual(self.checks.call_count, 4)
        self.assertEqual(self.ask.call_count, 3)
        self.assertEqual(path.read_text(), "original")
        window.archive.clicked()
        window.archives.clicked()
        window.requests.select_number(2)
        with patch.object(
            Gtk.MessageDialog, "run", return_value=Gtk.ResponseType.CANCEL
        ):
            window.delete.clicked()
        self.assertEqual(len(window.queue.jobs), 3)
        with patch.object(
            Gtk.MessageDialog, "run", return_value=Gtk.ResponseType.ACCEPT
        ):
            window.delete.clicked()
        self.assertEqual([j.number for j in window.queue.jobs], [3])
        self.assertFalse(window.archives.get_visible())
        with self.assertRaises(sqlite3.IntegrityError):
            window.history.image(1)
        window.archive.clicked()
        self.assertIsNone(window.current)
        self.assertFalse(window.requests.get_visible())
        window.archives.clicked()
        window.send.clicked()
        self.wait(lambda: not window.queue.working)
        self.assertEqual(window.current.number, 4)
        self.assertEqual(set(window.requests.by_number), {4})
        self.assertFalse(window.browsing_archive)
        self.assertEqual(path.read_text(), "original")

    def test_resume_review_and_publish_selected_option(self):
        pages = {
            "基板": drawing.Drawing((0, 0, 20, 20), {}, {}, {}, True),
            "回路図  /": drawing.Drawing((0, 0, 20, 20), {}, {}, {}),
        }
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, XDG_STATE_HOME=tmp),
            patch.object(drawing, "load", return_value=pages),
            patch.object(project, "check", return_value=Counter()) as checks,
            patch.object(codex, "ask") as ask,
        ):
            path = Path(tmp) / "test.kicad_pcb"
            path.write_text("original")
            ask.return_value = dict(
                summary="comparison",
                options=[
                    dict(
                        title=name,
                        summary=name,
                        edits=[dict(file=path.name, before="original", after=name)],
                    )
                    for name in ("first", "second")
                ],
            )
            window = Review(path)
            self.addCleanup(window.destroy)
            self.wait(
                lambda: not window.busy and window.canvas.get_allocated_width() > 1
            )
            for page in ("回路図  /", "基板"):
                window.open_page(page)
                window.canvas.view.strokes.append([(1, 2), (3, 4)])
            window.count.set_active(1)
            window.prompt.set_text("compare")
            window.send.clicked()
            self.assertFalse(window.strokes())
            self.wait(lambda: not window.queue.working)
            self.assertEqual(set(window.current.request["strokes_mm"]), set(pages))
            self.assertEqual(window.current.state, State.REVIEW)
            window.choose_option(1)
            window.reply.clicked()
            window.prompt.set_text("draft for B")
            window.destroy()

            checks.side_effect = RuntimeError("temporary failure")
            other = Review(path)
            self.addCleanup(other.destroy)
            self.wait(lambda: not other.busy and not other.queue.working)
            self.assertEqual(other.current.state, State.SAVED)
            self.assertFalse(other.apply.get_sensitive())
            self.assertEqual(other.reply.get_label(), "再検査")
            checks.side_effect = None
            other.reply.clicked()
            self.wait(lambda: not other.queue.working)
            self.assertEqual(other.current.state, State.REVIEW)
            self.assertFalse(other.current.error)
            self.assertEqual(other.option.title, "B　second")
            self.assertEqual(other.reply_to["choice"], other.option.title)
            self.assertEqual(checks.call_count, 7)
            self.assertEqual(path.read_text(), "original")
            self.assertFalse(other.strokes())
            other.snapshot.clicked()
            snapshot = next(
                w
                for w in Gtk.Window.list_toplevels()
                if w.get_transient_for() is other
                and (w.get_title() or "").startswith("#1")
            )
            snapshot.destroy()
            other.apply.clicked()
            self.wait(lambda: not other.queue.working)
            self.assertEqual(path.read_text(), "second")
            self.assertEqual(other.current.state, State.APPLIED)
            other.reload.clicked()
            self.wait(lambda: not other.busy)
            self.assertIsNone(other.reply_to)
            self.assertEqual(
                other.prompt.get_text(*other.prompt.get_bounds(), False), "draft for B"
            )
            self.assertEqual(other.current.state, State.APPLIED)
            self.assertEqual(ask.call_count, 1)
            with (
                patch.object(
                    History, "save", side_effect=sqlite3.OperationalError("full")
                ),
                patch.object(
                    Gtk.MessageDialog, "run", return_value=Gtk.ResponseType.CANCEL
                ),
            ):
                self.assertTrue(other.closing())
                self.assertTrue(other.warning.get_visible())
            self.assertFalse(other.closing())
            other.destroy()

    def test_background_work_and_reply(self):
        gates = [Event(), Event()]

        def prepare(source, pages, request, image, multiple, **kwargs):
            if "reply_to" not in request:
                gates[int(request["instruction"])].wait(6)
            return "answer", []

        page = drawing.Drawing(
            (0, 0, 20, 20),
            {},
            {},
            {},
            True,
            [Item("a", "footprint", [0, 0, 1, 1], ref="R2")],
        )
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ, XDG_STATE_HOME=tmp),
            patch.object(drawing, "load", return_value={"基板": page}),
            patch.object(comparison, "prepare", prepare),
            patch.object(speech, "Recording") as capture,
        ):
            path = Path(tmp) / "test.kicad_pcb"
            path.write_text("(kicad_pcb)")
            window = Review(path)
            self.addCleanup(window.destroy)
            self.wait(
                lambda: not window.busy and window.canvas.get_allocated_width() > 1
            )
            self.assertEqual(window.tabs.get_n_pages(), 2)
            first_line = [(0, 0), (1, 2)]
            window.canvas.view.strokes.append(first_line)
            window.prompt.set_text("0")
            with patch.object(
                History, "accept", side_effect=sqlite3.OperationalError("full")
            ):
                window.send.clicked()
            self.assertEqual(window.canvas.view.strokes, [first_line])
            self.assertFalse(window.queue.jobs)
            self.assertEqual(window.prompt.get_char_count(), 1)
            for n in range(2):
                if n:
                    window.canvas.view.strokes.append([(3, 4), (4, 5)])
                window.prompt.set_text(str(n))
                window.send.clicked()
                self.assertFalse(window.canvas.view.strokes)
                self.assertFalse(window.undo.get_sensitive())
            self.assertTrue(window.canvas.get_sensitive())
            self.assertTrue(window.navigator.get_sensitive())
            self.assertTrue(window.send.get_sensitive())
            first, second = window.queue.jobs
            self.assertEqual(first.request["strokes_mm"], {"基板": [first_line]})
            self.assertEqual(second.request["strokes_mm"], {"基板": [[(3, 4), (4, 5)]]})
            self.assertEqual(len(window.queue.estimates()), 2)
            window.prompt.set_text("draft")
            gates[0].set()
            self.wait(lambda: first.state == State.ANSWER)
            self.assertIs(window.current, second)
            window.requests.selection.select_path(0)
            window.reply.clicked()
            self.assertEqual(window.reply_to["number"], first.number)
            window.requests.selection.select_path(1)
            window.canvas.view.strokes.append([(10, 12), (13, 14)])
            window.send.clicked()
            reply = window.current
            gates[1].set()
            self.wait(lambda: not window.queue.working)
            self.assertEqual(reply.request["instruction"], "draft")
            self.assertEqual(reply.request["reply_to"]["number"], first.number)
            self.assertIn("差分なし", window.status.get_text())
            self.assertNotIn("strokes_mm", reply.request["reply_to"]["target"])
            self.assertIs(window.requests.rows["0:0"][3], reply)
            self.assertIsNone(window.reply_to)
            capture.return_value.finish.return_value = "アールツー"
            window.voice.mic.clicked()
            self.assertFalse(window.send.get_sensitive())
            self.wait(lambda: window.voice.recording is None)
            self.assertTrue(window.voice.correct.get_visible())
            self.assertEqual(len(window.queue.jobs), 3)
            window.reply.clicked()
            window.canvas.view.strokes.append([(5, 6), (7, 8)])
            different = path.parent / "another" / path.name
            different.parent.mkdir()
            different.write_bytes(path.read_bytes())
            window.read(different)
            self.assertFalse(window.prompt_view.get_sensitive())
            self.wait(lambda: not window.busy)
            self.assertFalse(window.queue.jobs)
            self.assertFalse(window.prompt.get_char_count())
            self.assertIsNone(window.reply_to)
            self.assertFalse(window.strokes())
            window.read(path)
            self.wait(lambda: not window.busy)
            self.assertEqual(len(window.queue.jobs), 3)
            self.assertEqual(window.current.number, 3)
            self.assertEqual(window.requests.rows["0:0"][3].number, 3)
            self.assertEqual(len(window.requests.rows), 2)
            self.assertEqual(window.reply_to["number"], 3)
            self.assertEqual(
                window.prompt.get_text(*window.prompt.get_bounds(), False), "アールツー"
            )
            self.assertEqual(window.canvas.view.strokes, [[[5, 6], [7, 8]]])
            window.destroy()
            other = Review(path)
            self.addCleanup(other.destroy)
            self.wait(lambda: not other.busy)
            self.assertEqual(other.current.number, 3)
            self.assertEqual(other.reply_to["number"], 3)
            self.assertTrue(other.history.image(1).startswith(b"\x89PNG"))
            other.send.clicked()
            self.wait(lambda: not other.queue.working)
            self.assertEqual(other.requests.rows["0:0:0"][3].number, 4)
            self.assertFalse(other.canvas.view.strokes)
            other.requests.table.collapse_row(Gtk.TreePath.new_from_string("0"))
            other.requests.select_number(4)
            self.assertEqual(other.current.number, 4)
            other.destroy()


if __name__ == "__main__":
    main()
