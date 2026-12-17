from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os
import sqlite3

from review import comparison, drawing, project, restoration
from review.history import History, fingerprint
from review.jobs import JobQueue, State, revalidate


class HistoryTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(
            patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state"))
        )
        self.board = self.root / "test.kicad_pcb"
        self.board.write_text("(kicad_pcb)")
        self.source = project.Project.read(self.board)
        self.digest = fingerprint(self.source)
        self.store = History(self.source)
        self.queue = JobQueue()
        self.pages = {"基板": drawing.Drawing((0, 0, 10, 10), {}, {}, {}, True)}
        self.specs = [
            dict(
                title=title,
                summary="notes",
                edits=[
                    dict(
                        file=self.board.name,
                        before="(kicad_pcb)",
                        after=f"(kicad_pcb {title})",
                    )
                ],
            )
            for title in ("A", "B")
        ]

    def submit(self, automatic=False, **request):
        job = self.queue.submit(
            {"instruction": "確認", "page": "基板", **request},
            b"data",
            automatic,
            not automatic,
        )
        self.store.accept(job, self.digest)
        return job

    def reopen(self):
        return History(self.source).load(self.digest)

    def answer(self, parent=None):
        job = self.submit(**({"reply_to": parent.reply_context()} if parent else {}))
        next(self.queue.startable())
        self.queue.finish(job, ("answer", []), None)
        self.store.save(self.queue.jobs)
        return job

    def test_archive_and_restore_whole_thread_preserve_proposal_and_draft(self):
        root = self.prepare(False)
        other = self.answer()
        child = self.answer(root)
        leaf = self.answer(child)
        draft = dict(
            source=self.digest,
            text="draft",
            selected=leaf.number,
            reply_to=child.reply_context(),
        )
        self.store.save(self.queue.jobs, draft)
        self.store.set_archived([child, root, leaf], True)
        restored, again = self.reopen()
        self.assertEqual([j.archived for j in restored.jobs], [True, False, True, True])
        self.assertEqual(again, {**draft, "selected": None, "reply_to": None})
        self.assertIsNone(restored.jobs[0].option)
        self.assertEqual(restored.jobs[0].specs, root.specs)
        self.assertEqual(self.store.image(leaf.number), b"data")
        thread = [job for job in restored.jobs if job.root_number == root.number]
        self.assertEqual(
            [j.number for j in thread], [root.number, child.number, leaf.number]
        )
        self.store.set_archived(thread, False)
        self.assertFalse(any(j.archived for j in self.reopen()[0].jobs))
        self.assertFalse(other.archived)

    def test_migrate_and_delete_without_reusing_numbers(self):
        root = self.answer()
        child = self.answer(root)
        self.answer(child)
        # Old project databases have only the jobs and session tables.
        with self.store.connect() as db:
            db.execute("DROP TABLE members")
        migrated = History(self.source)
        jobs = migrated.load(self.digest)[0].jobs
        self.assertEqual([j.root_number for j in jobs], [root.number] * 3)
        self.assertEqual(migrated.image(child.number), b"data")
        with self.assertRaises(sqlite3.IntegrityError):
            migrated.delete_thread(jobs)
        migrated.set_archived(jobs, True)
        migrated.delete_thread(jobs)
        self.assertFalse(self.reopen()[0].jobs)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.image(root.number)
        new = self.submit()
        self.assertGreater(new.number, jobs[-1].number)
        self.assertEqual(new.root_number, new.number)

    def test_stale_windows_cannot_split_erase_or_reply_to_hidden_threads(self):
        root = self.answer()
        other = History(self.source)
        stale = other.load(self.digest)[0].jobs
        child = self.answer(root)
        with self.assertRaises(sqlite3.IntegrityError):
            other.set_archived(stale, True)
        jobs = self.queue.jobs
        window, _ = other.load(self.digest)
        self.store.set_archived(jobs, True)
        reply = child.reply_context()
        other.save([], dict(text="draft", source=self.digest, reply_to=reply))
        with self.assertRaises(sqlite3.IntegrityError):
            other.accept(
                window.submit(dict(reply_to=reply), b"", False, False), self.digest
            )
        self.assertEqual(
            self.reopen()[1], dict(text="draft", source=self.digest, reply_to=None)
        )
        stale = other.load(self.digest)[0].jobs
        self.store.set_archived(jobs, False)
        with self.assertRaises(sqlite3.IntegrityError):
            other.delete_thread(stale)
        self.assertEqual(len(self.reopen()[0].jobs), 2)

    def test_busy_and_failed_archives_keep_whole_thread_and_session(self):
        root = self.answer()
        self.submit(reply_to=root.reply_context())
        jobs = self.queue.jobs
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.set_archived(jobs, True)
        # Reopening while another instance is running may look like a crash.
        other = History(self.source)
        with self.assertRaises(sqlite3.IntegrityError):
            other.set_archived(other.load(self.digest)[0].jobs, True)
        jobs[-1].retire(State.DISCARDED)
        draft = dict(
            source=self.digest, selected=root.number, reply_to=root.reply_context()
        )
        self.store.save(jobs, draft)
        with self.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_draft BEFORE INSERT ON session
                          BEGIN SELECT RAISE(ABORT, 'full'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.set_archived(jobs, True)
        self.assertFalse(any(j.archived for j in jobs))
        restored, again = self.reopen()
        self.assertFalse(any(j.archived for j in restored.jobs))
        self.assertEqual(again, draft)

    def test_identity_and_independent_numbers(self):
        job = self.submit()
        other = self.root / "copy"
        other.mkdir()
        board = other / self.board.name
        board.write_bytes(self.board.read_bytes())
        isolated = History(project.Project.read(board))
        self.assertNotEqual(self.store.path, isolated.path)
        self.assertFalse(isolated.load(self.digest)[0].jobs)
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.path.parent.stat().st_mode & 0o777, 0o700)
        scheme = self.board.with_suffix(".kicad_sch")
        scheme.write_text("(kicad_sch)")
        self.assertEqual(History(project.Project.read(scheme)).path, self.store.path)
        self.assertNotEqual(fingerprint(project.Project.read(scheme)), self.digest)
        another = JobQueue().submit(job.request, b"data", False, False)
        History(self.source).accept(another, self.digest)
        self.assertEqual(another.number, job.number + 1)

    def test_crash_does_not_send_or_write_and_draft_is_consumed(self):
        self.store.save([], dict(text="draft", source=self.digest))
        first = self.submit(True)
        next(self.queue.startable())
        self.store.save(self.queue.jobs)
        self.submit()
        restored, draft = self.reopen()
        self.assertEqual(draft, {})
        self.assertEqual([j.state for j in restored.jobs], [State.INTERRUPTED] * 2)
        self.assertFalse(list(restored.startable()))
        self.assertFalse(restored.working)
        self.assertEqual(self.store.image(first.number), b"data")
        first.state = State.WRITING
        self.store.save(self.queue.jobs)
        self.assertEqual(self.reopen()[0].jobs[0].state, State.INTERRUPTED)

    def test_notification_preference_survives_submit_archive_and_updated_design(self):
        draft = dict(source=self.digest, notifications=False, text="draft")
        self.store.save([], draft)
        job = self.answer()
        self.assertEqual(self.reopen()[1], dict(notifications=False))
        self.store.save([job], draft)
        self.store.set_archived([job], True)
        self.assertEqual(
            self.store.load("new")[1], dict(notifications=False, text="draft")
        )

    def test_answers_and_reply_draft_are_private_to_version(self):
        first = self.submit()
        next(self.queue.startable())
        self.queue.finish(first, ("answer", []), None)
        second = self.submit(reply_to=first.reply_context())
        next(self.queue.startable())
        self.queue.finish(second, None, ValueError("check failed"))
        draft = dict(
            text="draft",
            selected=second.number,
            source=self.digest,
            reply_to=first.reply_context(),
            views={"基板": drawing.View(strokes=[[[1, 2], [2, 3]]]).snapshot(800, 600)},
        )
        self.store.save(self.queue.jobs, draft)
        restored, again = self.reopen()
        self.assertEqual(again, draft)
        self.assertEqual(restored.jobs[0].summary, "answer")
        self.assertEqual(restored.jobs[1].error, "check failed")
        self.assertEqual(restored.jobs[1].request["reply_to"]["number"], first.number)
        _, changed = self.store.load("other source")
        self.assertEqual(changed, dict(text="draft", selected=second.number))

    def test_restore_view_across_window_sizes(self):
        view = drawing.View(
            hidden={"B.Cu"},
            excluded={"via"},
            focus_layer="F.Cu",
            net="GND",
            selection={("pad", "")},
            fills=False,
            show_nets=False,
        )
        view.fit((10, 20, 100, 200), 800, 600)
        view.zoom(123, 456, 3)
        self.store.save(
            [], dict(source=self.digest, views={"基板": view.snapshot(800, 600)})
        )
        _, draft = self.reopen()
        restored = drawing.View.restore(draft["views"]["基板"], 1024, 768)
        actual, expected = restored.snapshot(1024, 768), view.snapshot(800, 600)
        for a, b in zip(actual.pop("center"), expected.pop("center")):
            self.assertAlmostEqual(a, b)
        self.assertEqual(actual, expected)

    def prepare(self, automatic):
        job = self.submit(automatic)
        next(self.queue.startable())
        with (
            patch.object(project, "check", return_value=Counter()),
            patch.object(drawing, "load", return_value=self.pages),
        ):
            result = comparison.validate_options(
                self.source,
                self.pages,
                "test",
                self.specs[:1] if automatic else self.specs,
            )
        self.queue.finish(job, result, None)
        job.index = len(job.options) - 1
        self.store.save(self.queue.jobs)
        return job

    def test_review_rebuilds_from_edits_only_on_same_version(self):
        job = self.prepare(False)
        queue, _ = self.reopen()
        saved = queue.jobs[0]
        self.assertEqual(saved.state, State.SAVED)
        self.assertEqual(saved.index, 1)
        self.assertIsNone(saved.option)
        self.assertFalse(queue.begin_publish(saved, False))
        saved.state = State.QUEUED
        next(queue.startable())
        with (
            patch.object(project, "check", return_value=Counter()) as checks,
            patch.object(drawing, "load", return_value=self.pages),
            patch.object(comparison.codex, "ask", side_effect=AssertionError),
        ):
            result = comparison.validate_options(
                self.source, self.pages, saved.summary, saved.specs
            )
        queue.finish(saved, result, None)
        self.assertEqual(checks.call_count, 3)
        self.assertEqual(
            saved.option.candidate.result.files, job.option.candidate.result.files
        )
        self.board.write_text("external")
        with self.assertRaises(ValueError):
            saved.option.candidate.publish(approved=True)
        stale, _ = self.store.load(fingerprint(project.Project.read(self.board)))
        self.assertEqual(stale.jobs[0].state, State.STALE)
        self.assertNotIn("edits", stale.jobs[0].specs[0])
        self.assertEqual(self.board.read_text(), "external")

    def saved_choice(self):
        job = self.prepare(False)
        self.assertEqual(job.option.title, "B")
        self.assertTrue(self.queue.begin_publish(job, False))
        self.store.save([job])
        option = job.option
        backup = option.candidate.publish(approved=True)
        saved_id = fingerprint(option.candidate.result)
        record = restoration.record(option, backup, saved_id)
        self.queue.published(job, backup, None, source_id=saved_id, undo_record=record)
        self.store.save([job])
        return job, option.candidate.result, backup

    def test_rebuild_chosen_alternative_after_restart_and_restore_from_archive(self):
        job, saved, _ = self.saved_choice()
        self.store.set_archived([job], True)
        store = History(saved)
        queue, _ = store.load(fingerprint(saved))
        job = queue.jobs[0]
        self.assertTrue(job.archived)
        self.assertEqual(job.undo_record["edits"], self.specs[1]["edits"])
        original = restoration.restore_project(saved, job.undo_record)
        self.assertEqual(original.files, self.source.files)
        self.assertEqual(original.root, self.root)
        candidate = project.Candidate(saved, original, Counter(), Counter())
        self.assertFalse(queue.begin_revert(job, candidate))
        store.set_archived([job], False)
        self.assertTrue(queue.begin_revert(job, candidate))
        store.save(queue.jobs)
        self.assertFalse(queue.begin_revert(job, candidate))
        backup = candidate.publish(approved=True)
        queue.published(job, backup, None, source_id=self.digest)
        store.save(queue.jobs)
        restored, _ = self.reopen()
        self.assertEqual(restored.jobs[0].state, State.REVERTED)
        self.assertEqual(restored.jobs[0].undo_record["edits"], self.specs[1]["edits"])
        self.assertFalse(restored.begin_revert(restored.jobs[0], candidate))
        self.assertEqual(
            self.board.read_bytes(), self.source.files[Path(self.board.name)]
        )

    def apply_history_change(self, job, current, *, reapply):
        result = restoration.restore_project(current, job.undo_record, reapply=reapply)
        candidate = project.Candidate(current, result, Counter(), Counter())
        self.assertTrue(self.queue.begin_revert(job, candidate, reapply=reapply))
        self.store.save([job])
        backup = candidate.publish(approved=True)
        self.queue.published(
            job,
            backup,
            None,
            source_id=fingerprint(result),
            undo_record=restoration.transition_record(candidate, backup),
        )
        self.store.save([job])
        return result

    def test_reapply_selected_option_after_restart_and_reject_old_window(self):
        job, saved, _ = self.saved_choice()
        original = self.apply_history_change(job, saved, reapply=False)
        stale = History(original)
        stale_queue, _ = stale.load(self.digest)
        self.store = History(original)
        self.queue, _ = self.store.load(self.digest)
        job = self.queue.jobs[0]
        reapplied = self.apply_history_change(job, original, reapply=True)
        self.assertEqual(reapplied.files, saved.files)
        self.assertEqual(self.board.read_text(), "(kicad_pcb B)")
        self.assertEqual(job.state, State.APPLIED)
        self.assertEqual(job.undo_record["edits"], self.specs[1]["edits"])
        self.assertNotIn("バックアップ", job.reply_context()["answer"])
        self.assertNotIn("取り消し済み", job.reply_context()["answer"])
        self.apply_history_change(job, reapplied, reapply=False)
        # Same file and state as before, but its history has advanced twice.
        stale_job = stale_queue.jobs[0]
        candidate = project.Candidate(original, saved, Counter(), Counter())
        self.assertTrue(stale_queue.begin_revert(stale_job, candidate, reapply=True))
        with self.assertRaises(sqlite3.IntegrityError):
            stale.save([stale_job])
        restored = self.reopen()[0].jobs[0]
        self.assertEqual(restored.undo_record["generation"], 3)
        self.assertEqual(restored.state, State.REVERTED)
        self.assertIn("取り消し済み", restored.reply_context()["answer"])

    def test_reapply_reservation_failure_retry_and_interruption(self):
        job, saved, _ = self.saved_choice()
        original = self.apply_history_change(job, saved, reapply=False)
        candidate = project.Candidate(original, saved, Counter(), Counter())
        self.store.set_archived([job], True)
        self.assertFalse(self.queue.begin_revert(job, candidate, reapply=True))
        self.store.set_archived([job], False)
        candidate.added[("DRC", "error")] = 1
        self.assertFalse(self.queue.begin_revert(job, candidate, reapply=True))
        candidate.added.clear()
        self.assertTrue(self.queue.begin_revert(job, candidate, reapply=True))
        self.assertTrue(self.queue.working)
        self.store.save([job])
        interrupted = self.reopen()[0]
        self.assertEqual(interrupted.jobs[0].state, State.INTERRUPTED)
        self.assertFalse(interrupted.working)
        self.queue.published(job, None, ValueError("locked"))
        self.store.save([job])
        self.assertEqual(job.status, "再反映失敗")
        self.assertEqual(job.state, State.REVERTED)
        self.assertEqual(job.undo_record["generation"], 1)
        self.assertEqual(self.board.read_text(), "(kicad_pcb)")
        self.apply_history_change(job, original, reapply=True)
        self.assertEqual(job.state, State.APPLIED)
        self.assertFalse(job.error)

    def test_reapply_legacy_reverted_without_verified_edits_is_disabled(self):
        job = self.answer()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET state='REVERTED' WHERE number=?", (job.number,))
        queue, _ = self.reopen()
        previous = queue.jobs[0]
        self.assertEqual(previous.state, State.REVERTED)
        self.assertIsNone(previous.undo_record)
        self.assertFalse(queue.begin_revert(previous, None, reapply=True))

    def reverted_change(self, edits, later=()):
        before = project.Project.read(self.board)
        saved = project.edited(before, edits)
        record = dict(
            backup=before.backup().name,
            before=fingerprint(before),
            after=fingerprint(saved),
            edits=edits,
        )
        current = project.edited(saved, later)
        undone = restoration.restore_project(current, record)
        candidate = project.Candidate(current, undone, Counter(), Counter())
        record.update(
            generation=1,
            last=restoration.transition_record(candidate, current.backup()),
        )
        return record, undone, current

    def test_reapply_preserves_other_edits_and_blocks_changed_target(self):
        self.board.write_text(
            '(kicad_pcb (segment (uuid "a") (width 1)) (segment (uuid "b") (width 2)))'
        )
        edits = [dict(file=self.board.name, before="(width 1)", after="(width 3)")]
        record, undone, saved = self.reverted_change(edits)
        other = [dict(file=self.board.name, before="(width 2)", after="(width 4)")]
        current = project.edited(undone, other)
        self.assertEqual(
            restoration.restore_project(current, record, reapply=True),
            project.edited(saved, other),
        )
        changed = project.edited(undone, [{**edits[0], "after": "(width 5)"}])
        for conflict in (saved, changed, project.edited(saved, other)):
            with self.assertRaisesRegex(ValueError, self.board.name):
                restoration.restore_project(conflict, record, reapply=True)
        undone.verify_contents()

    def test_reapply_insertion_uses_verified_context_from_last_undo(self):
        anchor = '(segment (uuid "a"))'
        via = '(via (uuid "x"))'
        self.board.write_text(f"(kicad_pcb {anchor})")
        # Another via was inserted in the same gap before undoing the first.
        record, undone, current = self.reverted_change(
            [dict(file=self.board.name, before=anchor, after=f"{via} {anchor}")],
            [dict(file=self.board.name, before=via, after=f'(via (uuid "y")) {via}')],
        )
        self.assertEqual(
            restoration.restore_project(undone, record, reapply=True), current
        )
        with self.assertRaisesRegex(ValueError, "照合"):
            restoration.restore_project(undone, record)
        backup = project.backup_directory() / record["last"]["backup"]
        (backup / self.board.name).write_text("(kicad_pcb corrupted)")
        with self.assertRaisesRegex(ValueError, "照合"):
            restoration.restore_project(undone, record, reapply=True)

    def test_revert_reserves_job_and_never_resumes_an_interrupted_write(self):
        job, saved, _ = self.saved_choice()
        other = History(saved)
        queue, _ = other.load(fingerprint(saved))
        candidate = project.Candidate(saved, self.source, Counter(), Counter())
        self.assertTrue(self.queue.begin_revert(job, candidate))
        self.store.save([job])
        self.assertTrue(queue.begin_revert(queue.jobs[0], candidate))
        with self.assertRaises(sqlite3.IntegrityError):
            other.save(queue.jobs)
        interrupted, _ = self.reopen()
        self.assertEqual(interrupted.jobs[0].state, State.INTERRUPTED)
        self.assertFalse(interrupted.working)
        self.assertFalse(list(interrupted.startable()))
        self.assertEqual(self.board.read_text(), "(kicad_pcb B)")
        self.queue.published(job, None, ValueError("locked"))
        self.store.save([job])
        retry = self.reopen()[0].jobs[0]
        self.assertEqual(retry.state, State.APPLIED)
        self.assertTrue(retry.undo_record)

    def test_stale_preview_cannot_replace_a_completed_undo(self):
        job = self.prepare(False)
        stale = History(self.source)
        stale_job = stale.load(self.digest)[0].jobs[0]
        self.assertEqual(stale_job.state, State.SAVED)
        self.assertTrue(self.queue.begin_publish(job, False))
        self.store.save([job])
        candidate = job.option.candidate
        backup = candidate.publish(approved=True)
        record = restoration.record(job.option, backup, fingerprint(candidate.result))
        self.queue.published(job, backup, None, undo_record=record)
        self.store.save([job])
        stale_job.state = State.WRITING
        with self.assertRaises(sqlite3.IntegrityError):
            stale.save([stale_job])
        reverse = project.Candidate(candidate.result, self.source, Counter(), Counter())
        self.assertTrue(self.queue.begin_revert(job, reverse))
        self.store.save([job])
        with self.assertRaises(sqlite3.IntegrityError):
            stale.save([stale_job])
        self.queue.published(job, reverse.publish(approved=True), None)
        self.store.save([job])
        with self.assertRaises(sqlite3.IntegrityError):
            stale.save([stale_job])
        self.assertEqual(self.reopen()[0].jobs[0].state, State.REVERTED)

    def test_revert_rejects_mismatched_record_and_backup_without_writing(self):
        job, saved, backup = self.saved_choice()
        for changes in (
            {"before": "invalid"},
            {"after": "invalid"},
            {"edits": self.specs[0]["edits"]},
            {"backup": "../outside"},
            {"backup": str(backup)},
            {"backup": "missing"},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(ValueError, "照合"),
            ):
                restoration.restore_project(saved, {**job.undo_record, **changes})
        (backup / self.board.name).write_text("(kicad_pcb corrupted)")
        with self.assertRaisesRegex(ValueError, "照合"):
            restoration.restore_project(saved, job.undo_record)
        self.assertEqual(self.board.read_text(), "(kicad_pcb B)")

    def test_migrate_prior_history_without_inventing_undo_data(self):
        job = self.answer()
        with self.store.connect() as db:
            db.execute("ALTER TABLE jobs DROP COLUMN undo_record")
            db.execute("UPDATE jobs SET state='APPLIED' WHERE number=?", (job.number,))
        previous = self.reopen()[0].jobs[0]
        self.assertEqual(previous.state, State.APPLIED)
        self.assertIsNone(previous.undo_record)
        self.assertEqual(previous.request, job.request)

    def test_restored_automatic_job_is_manual_even_when_recheck_passes(self):
        self.prepare(True)
        restored, _ = self.reopen()
        job = restored.jobs[0]
        self.assertEqual(job.state, State.SAVED)
        job.state = State.QUEUED
        next(restored.startable())
        restored.finish(job, ("ok", self.queue.jobs[0].options), None)
        self.assertEqual(job.state, State.REVIEW)
        self.assertFalse(restored.begin_publish(job, True))
        self.assertTrue(restored.begin_publish(job, False))
        backup = job.option.candidate.publish(approved=True)
        restored.published(job, backup, None)
        self.store.save(restored.jobs)
        applied = self.store.load(fingerprint(project.Project.read(self.board)))[
            0
        ].jobs[0]
        self.assertEqual(applied.state, State.APPLIED)
        self.assertIn(str(backup), applied.summary)
        self.assertNotIn(str(backup), applied.reply_context(0)["answer"])
        self.assertNotIn("proposed_diff", applied.reply_context(0))
        self.assertEqual((backup / self.board.name).read_text(), "(kicad_pcb)")

    def test_migrated_history_tracks_latest_review_without_mutating_request(self):
        original = self.prepare(False)
        with self.store.connect() as db:
            db.execute("ALTER TABLE jobs DROP COLUMN reviewed_source")
        store = History(self.source)
        queue, _ = store.load(self.digest, project=self.source)
        job = queue.jobs[0]
        self.assertEqual(job.state, State.SAVED)
        self.assertIs(job.previous, self.source)

        # An unrelated settings change still requires a new inspection.
        self.board.with_suffix(".kicad_pro").write_text("{}")
        latest = project.Project.read(self.board)
        digest = fingerprint(latest)
        queue.invalidate_previous(source_id=digest)
        self.assertEqual(next(queue.startable()), job)
        store.save(queue.jobs)
        self.assertEqual(History(latest).load(digest)[0].jobs[0].state, State.STALE)
        with (
            patch.object(project, "check", return_value=Counter()) as checks,
            patch.object(drawing, "load", return_value=self.pages),
            patch.object(comparison.codex, "ask", side_effect=AssertionError),
        ):
            result = revalidate(job, latest, self.pages, comparison.validate_options)
        queue.finish(job, result, None)
        store.save(queue.jobs)
        self.assertEqual(checks.call_count, 3)
        self.assertEqual(job.option.title, "B")
        with store.connect() as db:
            row = db.execute("SELECT source, reviewed_source FROM jobs").fetchone()
            self.assertEqual(tuple(row), (self.digest, digest))
        restored, _ = History(latest).load(digest)
        current = restored.jobs[0]
        self.assertEqual(current.state, State.SAVED)
        self.assertEqual(current.request, original.request)
        self.assertTrue(current.rebased)
        self.assertEqual(current.index, 1)
        self.assertEqual(store.image(current.number), b"data")
        self.assertEqual(self.reopen()[0].jobs[0].state, State.STALE)
