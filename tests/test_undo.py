"""Undo a single saved request against a later project, without using KiCad."""

from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from review.project import Project, edited
from review.undo import reverse_changes

PCB = Path("demo.kicad_pcb")
SCH = Path("sheets/child.kicad_sch")
FIRST = '(segment (uuid "a") (width 0.2) (net "GND"))'
SECOND = '(segment (uuid "b") (width 0.3) (net "GND"))'
VIA = '(via (uuid "v") (at 2 3))'
R1 = '(symbol (uuid "r1") (property "Reference" "R1") (at 0 0))'
R2 = '(symbol (uuid "r2") (property "Reference" "R2") (at 2 2))'


def edit(path, before, after):
    return dict(file=str(path), before=before, after=after)


class UndoTest(TestCase):
    def setUp(self):
        self.before = Project(
            Path("backup"),
            "demo",
            {
                PCB: f"(kicad_pcb\r\n\t{FIRST}\r\n\t{SECOND}\r\n)\r\n".encode(),
                SCH: f"(kicad_sch {R1} {R2})".encode(),
                Path("demo.kicad_pro"): b"{}",
            },
        )
        self.project = replace(self.before, root=Path("live"))
        self.width = edit(PCB, "(width 0.2)", "(width 0.3)")
        self.move = edit(SCH, "(at 0 0)", "(at 1 1)")

    def test_exact_restore_handles_repeated_values_and_empty_replacements(self):
        edits = [self.width, edit(SCH, R1, "")]
        saved = edited(self.project, edits)
        result = reverse_changes(self.before, saved, saved, edits)
        self.assertEqual(result, self.project)
        self.assertNotEqual(result.files, saved.files)

    def test_preserve_later_independent_edits_even_with_duplicate_width(self):
        edits = [self.width, self.move]
        later = [
            edit(PCB, SECOND, SECOND.replace("GND", "VCC")),
            edit(SCH, R2, R2.replace("2 2", "5 5")),
        ]
        saved = edited(self.project, edits)
        live = edited(saved, later)
        self.assertEqual(
            reverse_changes(self.before, saved, live, edits),
            edited(self.project, later),
        )

    def test_undo_addition_after_anchor_was_modified(self):
        edits = [edit(PCB, FIRST, VIA + "\r\n\t" + FIRST)]
        saved = edited(self.project, edits)
        live = edited(saved, [self.width, self.move])
        self.assertEqual(
            reverse_changes(self.before, saved, live, edits),
            edited(self.project, [self.width, self.move]),
        )

    def test_restore_deletion_next_to_an_independent_change(self):
        edits = [edit(SCH, " " + R1, "")]
        later = [edit(SCH, R2, R2.replace("2 2", "5 5"))]
        saved = edited(self.project, edits)
        self.assertEqual(
            reverse_changes(self.before, saved, edited(saved, later), edits),
            edited(self.project, later),
        )

    def test_deletion_conflicts_with_reused_identity_or_ambiguous_gap(self):
        edits = [edit(SCH, " " + R1, "")]
        saved = edited(self.project, edits)
        for replacement in (
            R2 + " " + R1.replace("R1", "R3"),
            R2 + " " + R1.replace("r1", "r3"),
            R1.replace("r1", "r3").replace("R1", "R3") + " " + R2,
        ):
            with self.subTest(replacement=replacement):
                live = edited(saved, [edit(SCH, R2, replacement)])
                with self.assertRaisesRegex(ValueError, SCH.name):
                    reverse_changes(self.before, saved, live, edits)

    def test_target_changes_abort_all_files_without_mutating_snapshots(self):
        edits = [self.move, self.width]
        saved = edited(self.project, edits)
        target = FIRST.replace("0.2", "0.3")
        for change in (
            "",
            target.replace("GND", "VCC"),
            target + " " + target,
            target + " " + target.replace("GND", "VCC"),
        ):
            with self.subTest(change=change):
                live = edited(saved, [edit(PCB, target, change)])
                original = live.files.copy()
                with self.assertRaisesRegex(ValueError, PCB.name):
                    reverse_changes(self.before, saved, live, edits)
                self.assertEqual(live.files, original)

    def test_deleted_metadata_has_been_recreated_with_other_content(self):
        title = '(title_block (title "first"))'
        before = edited(self.project, [edit(PCB, FIRST, title + " " + FIRST)])
        edits = [edit(PCB, title + " ", "")]
        saved = edited(before, edits)
        live = edited(
            saved, [edit(PCB, SECOND, SECOND + " " + title.replace("first", "last"))]
        )
        with self.assertRaisesRegex(ValueError, PCB.name):
            reverse_changes(before, saved, live, edits)

    def test_reject_undo_twice_and_missing_target(self):
        edits = [self.width]
        saved = edited(self.project, edits)
        missing = replace(self.project, files={SCH: self.before.files[SCH]})
        for current in (self.project, missing):
            with self.assertRaisesRegex(ValueError, PCB.name):
                reverse_changes(self.before, saved, current, edits)
