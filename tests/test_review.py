from collections import Counter
from pathlib import Path
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from review import project, codex
from review.drawing import View, hit
from review.project import Project, Candidate, DesignLocked, edited


class Geometry(unittest.TestCase):
    def test_coincident_pad_and_track(self):
        pad = dict(
            description="パッド 1 [+5V] - C1 ( F.Cu 上)",
            uuid="pad",
            pos={"x": 111, "y": 109.05},
        )
        track = dict(
            pad, description="配線 [+5V] ( F.Cu 上、長さ: 4.0500 mm )", uuid="segment"
        )

        def key(item):
            return project.item_key("unconnected_items", item)

        self.assertEqual(key(pad), key(track))
        self.assertNotEqual(key(pad), key(dict(track, pos={"x": 111, "y": 109.06})))
        for description in [
            "配線 [+5V] ( B.Cu 上)",
            "配線 [GND] ( F.Cu 上)",
            "unknown",
        ]:
            self.assertNotEqual(key(pad), key(dict(track, description=description)))
        self.assertNotEqual(
            project.item_key("violations", pad), project.item_key("violations", track)
        )

    def test_zoom(self):
        view = View()
        view.fit((100, 50, 30, 20), 900, 600)
        point = view.mm(100, 200)
        view.zoom(100, 200, 1.2)
        self.assertEqual(point, view.mm(100, 200))
        view.zoom(100, 200, 1.2, (450, 300))
        self.assertEqual(point, view.mm(450, 300))

    def test_directional_selection(self):
        boxes = {"R2": [1, 1, 3, 3]}
        self.assertEqual(hit(boxes, (1.2, 2)), ["R2"])
        self.assertEqual(hit(boxes, (0, 0), (2, 2)), [])
        self.assertEqual(hit(boxes, (2, 2), (0, 0)), ["R2"])


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state"))
        state.start()
        self.addCleanup(state.stop)
        self.sch = self.root / "demo.kicad_sch"
        self.pcb = self.root / "demo.kicad_pcb"
        self.sch.write_text('(kicad_sch (property "Value" "1k"))')
        self.pcb.write_text('(kicad_pcb (property "Value" "1k"))')
        self.source = Project.read(self.pcb)
        self.edits = [
            dict(file=f.name, before="1k", after="2k") for f in (self.sch, self.pcb)
        ]
        self.candidate = Candidate(
            self.source, edited(self.source, self.edits), Counter(), Counter()
        )

    def test_review_before_apply(self):
        self.assertIsNone(self.candidate.publish())
        self.assertIn("1k", self.pcb.read_text())
        backup = self.candidate.publish(approved=True)
        self.assertIn("2k", self.sch.read_text())
        self.assertEqual(Project.read(backup / self.sch.name).files, self.source.files)
        with self.assertRaises(ValueError):
            self.candidate.publish(approved=True)

    def test_rechecking_same_library_warning_ignores_temporary_directory(self):
        def erc(cmd, *, cwd, **kwargs):
            item = dict(
                severity="warning",
                type="lib_symbol_issues",
                items=[],
                description=f"Library at '{cwd}/demo.kicad_sym' is missing",
            )
            Path(cmd[cmd.index("-o") + 1]).write_text(
                json.dumps({"sheets": [{"path": "/", "violations": [item]}]})
            )
            return SimpleNamespace(returncode=0)

        source = Project(
            self.root, "demo", {Path(self.sch.name): self.sch.read_bytes()}
        )
        with patch.object(project.subprocess, "run", erc):
            before = project.check(source)
            self.assertEqual(before, project.check(source))
        self.assertEqual(before.total(), 1)
        self.assertIn("./demo.kicad_sym", next(iter(before))[-1])

    def test_automatic(self):
        self.candidate.publish(automatic=True)
        self.assertIn("2k", self.sch.read_text())
        self.assertIn("2k", self.pcb.read_text())

    def test_file_save_with_only_project_manager_or_unrelated_editor_open(self):
        settings = self.sch.with_suffix(".kicad_pro")
        settings.write_text("{}")
        manager_lock = self.root / f"~{settings.name}.lck"
        manager_lock.write_text("manager")
        for index, mode in enumerate(({"approved": True}, {"automatic": True})):
            other = (self.pcb, self.sch)[index]
            lock = self.root / f"~{other.name}.lck"
            lock.write_text("other editor")
            source = Project.read(settings)
            result = edited(source, [self.edits[index]])
            candidate = Candidate(source, result, Counter(), Counter())
            backup = candidate.publish(**mode)
            self.assertEqual(Project.read(settings).files, result.files)
            self.assertEqual(Project.read(backup / settings.name).files, source.files)
            self.assertEqual(manager_lock.read_text(), "manager")
            self.assertEqual(lock.read_text(), "other editor")
            lock.unlink()

    def test_root_lock_protects_child_and_child_lock_protects_root(self):
        child = self.root / "child.kicad_sch"
        child.write_text('(kicad_sch (text "1k"))')
        self.sch.write_text(
            '(kicad_sch (text "1k") (sheet (property "Sheetfile" "child.kicad_sch")))'
        )
        source = Project.read(self.sch)
        for target, locked in ((child, self.sch), (self.sch, child)):
            lock = self.root / f"~{locked.name}.lck"
            lock.touch()
            result = edited(source, [dict(file=target.name, before="1k", after="2k")])
            candidate = Candidate(source, result, Counter(), Counter())
            for mode in ({"approved": True}, {"automatic": True}):
                with self.assertRaises(DesignLocked):
                    candidate.publish(**mode)
                self.assertEqual(Project.read(self.sch).files, source.files)
            lock.unlink()

    def test_unrelated_file_save_during_write_is_preserved_and_candidate_rolled_back(
        self,
    ):
        result = edited(self.source, [self.edits[1]])
        candidate = Candidate(self.source, result, Counter(), Counter())
        (self.root / f"~{self.sch.name}.lck").touch()
        for mode in ({"approved": True}, {"automatic": True}):
            self.sch.write_bytes(self.source.files[Path(self.sch.name)])
            with patch.object(
                os, "fsync", side_effect=lambda fd: self.sch.write_text("external")
            ):
                with self.assertRaisesRegex(RuntimeError, "原本が更新"):
                    candidate.publish(**mode)
            self.assertEqual(self.sch.read_text(), "external")
            self.assertEqual(
                self.pcb.read_bytes(), self.source.files[Path(self.pcb.name)]
            )

    def test_conflict(self):
        self.sch.write_text("user edit")
        for mode in ({"automatic": True}, {"approved": True}):
            with self.assertRaises(ValueError):
                self.candidate.publish(**mode)
            self.assertEqual(self.sch.read_text(), "user edit")
            self.assertIn("1k", self.pcb.read_text())

    def test_locked_project_can_retry_the_same_proposal_after_closing(self):
        lock = self.root / "~demo.kicad_pcb.lck"
        lock.write_text("editor")
        for mode in ({"automatic": True}, {"approved": True}):
            with self.assertRaises(DesignLocked) as failure:
                self.candidate.publish(**mode)
            self.assertEqual(failure.exception.paths, (Path(self.pcb.name),))
            self.assertIn(self.pcb.name, str(failure.exception))
            self.assertIn("同じ案", str(failure.exception))
            self.assertEqual(Project.read(self.pcb).files, self.source.files)
            self.assertEqual(lock.read_text(), "editor")
        self.assertFalse((self.root / "state").exists())
        lock.unlink()
        self.assertEqual(self.source.locked_files(), ())
        backup = self.candidate.publish(approved=True)
        self.assertEqual(Project.read(backup / self.pcb.name).files, self.source.files)
        self.assertEqual(Project.read(self.pcb).files, self.candidate.result.files)

    def test_detect_all_locks_including_child_sheets_without_reading_files(self):
        child = Path("nested/child.kicad_sch")
        (self.root / child.parent).mkdir()
        (self.root / child).write_text("(kicad_sch)")
        self.sch.write_text(f'(kicad_sch (sheet (property "Sheetfile" "{child}")))')
        project = Project.read(self.sch)
        (self.root / "~demo.kicad_sch.lck").touch()
        (self.root / child.parent / "~child.kicad_sch.lck").touch()
        (self.root / "~another.kicad_pcb.lck").touch()
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            self.assertCountEqual(project.locked_files(), (Path(self.sch.name), child))

    def test_changes_saved_while_locked_prevent_retry(self):
        lock = self.root / "~demo.kicad_pcb.lck"
        lock.touch()
        with self.assertRaises(DesignLocked):
            self.candidate.publish(approved=True)
        self.pcb.write_text("saved by editor")
        lock.unlink()
        for mode in ({"automatic": True}, {"approved": True}):
            with self.assertRaisesRegex(ValueError, "原本が更新"):
                self.candidate.publish(**mode)
            self.assertEqual(self.pcb.read_text(), "saved by editor")
            self.assertIn("1k", self.sch.read_text())

    def test_lock_during_second_file_staging_rolls_back_first(self):
        lock = self.root / "~demo.kicad_sch.lck"
        calls = 0

        def open_editor(_fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                lock.touch()

        with patch.object(os, "fsync", open_editor):
            with self.assertRaises(DesignLocked):
                self.candidate.publish(automatic=True)
        self.assertTrue(lock.exists())
        self.assertEqual(Project.read(self.pcb).files, self.source.files)

    def test_editor_save_during_staging_is_not_overwritten(self):
        def save(_fd):
            self.pcb.write_text("saved by editor")

        with patch.object(os, "fsync", save):
            with self.assertRaisesRegex(RuntimeError, "原本が更新"):
                self.candidate.publish(approved=True)
        self.assertEqual(self.pcb.read_text(), "saved by editor")
        self.assertIn("1k", self.sch.read_text())

    def test_lock_during_rollback_preserves_open_file_and_reports_backup(self):
        lock = self.root / "~demo.kicad_pcb.lck"
        calls = 0

        def open_during_rollback(_fd):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("write failure")
            if calls == 3:
                lock.touch()

        with patch.object(os, "fsync", open_during_rollback):
            with self.assertRaisesRegex(RuntimeError, "復元できなかった") as failure:
                self.candidate.publish(approved=True)
        self.assertTrue(lock.exists())
        self.assertIn("2k", self.pcb.read_text())
        self.assertIn("1k", self.sch.read_text())
        backup = next((self.root / "state/kicad-tools/backups").iterdir())
        self.assertIn(str(backup), str(failure.exception))
        self.assertEqual(Project.read(backup / self.sch.name).files, self.source.files)

    def test_link(self):
        (self.root / "demo.kicad_pro").symlink_to(self.sch)
        with self.assertRaises(ValueError):
            Project.read(self.sch)

    def test_unexpected_diagnostics(self):
        for group, severity in [
            ("violations", "error"),
            ("schematic_parity", "warning"),
            ("unconnected_items", "warning"),
        ]:
            self.candidate.added = Counter({(group, severity): 1})
            for mode in ({"automatic": True}, {"approved": True}):
                with self.assertRaises(ValueError):
                    self.candidate.publish(**mode)
            self.assertIn("1k", self.pcb.read_text())

    def test_rollback(self):
        replace = project.replace

        def fail_second(file, data, **kwargs):
            if file == self.sch:
                raise OSError("write failure")
            replace(file, data, **kwargs)

        with patch.object(project, "replace", fail_second):
            with self.assertRaises(RuntimeError):
                self.candidate.publish(automatic=True)
        self.assertEqual(Project.read(self.sch).files, self.source.files)

    def test_invalid_edits(self):
        for path, needle in [
            ("../demo.kicad_sch", "1k"),
            ("demo.kicad_sch", "missing"),
            ("demo.kicad_sch", '"'),
        ]:
            with self.assertRaises(ValueError):
                edited(self.source, [dict(file=path, before=needle, after="")])
        with self.assertRaises(ValueError):
            edited(self.source, self.edits * 2)

    def test_proposal(self):
        def reply(cmd, **kwargs):
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
            self.assertNotEqual(kwargs["cwd"], self.root)
            self.assertIn("R2", kwargs["input"])
            Path(cmd[cmd.index("-o") + 1]).write_text(
                json.dumps(dict(summary="change", edits=self.edits))
            )
            return SimpleNamespace(returncode=0)

        with (
            patch.object(codex.subprocess, "run", reply),
            patch.object(project, "check", return_value=Counter()) as checks,
        ):
            summary, candidate = codex.propose(
                self.source, {"selected": ["R2"]}, b"image"
            )
        self.assertEqual(checks.call_count, 2)
        self.assertEqual(summary, "change")
        self.assertEqual(candidate.result.files, self.candidate.result.files)
        self.assertEqual(Project.read(self.sch).files, self.source.files)
