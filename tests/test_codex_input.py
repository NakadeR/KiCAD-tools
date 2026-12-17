import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from review import codex
from review.design_context import MAX_INLINE_BYTES, design_context, forms
from review.project import Project, edited


class DesignInput(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = self.root / "試験 基板.kicad_pcb"
        self.board.write_bytes('(kicad_pcb\r\n\t(net 1 "GND")\r\n)'.encode())
        self.sheet = self.board.with_suffix(".kicad_sch")
        self.sheet.write_text("(kicad_sch)")
        self.board.with_suffix(".kicad_pro").write_text("private-settings")
        self.project = Project.read(self.board)

    def test_send_snapshot_even_without_shell_access(self):
        # The saved source may already differ from the bytes captured on open.
        self.board.write_text("external edit")
        request = dict(page="基板", instruction="test")

        def reply(cmd, *, input, cwd, **kwargs):
            self.assertNotEqual(cwd, self.root)
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
            self.assertNotIn("private-settings", input)
            payload = json.loads(input.rsplit("\n", 1)[1])
            files = payload["design"]["text"]
            self.assertEqual(set(files), {self.sheet.name, self.board.name})
            for name, content in files.items():
                self.assertEqual(content.encode(), self.project.files[Path(name)])
            Path(cmd[cmd.index("-o") + 1]).write_text('{"summary":"ok","options":[]}')
            return SimpleNamespace(returncode=0)

        with patch.object(codex.subprocess, "run", reply):
            result = codex.ask(self.project, request, b"image", multiple=True)
        self.assertEqual(result["summary"], "ok")
        self.assertNotIn("design", request)
        self.assertEqual(self.board.read_text(), "external edit")

    def test_large_board_nearby_ground_and_unique_exact_insertion(self):
        far = "\n".join(f"(via (at {200 + i} 43) (net 1))" for i in range(3000))
        via = '(via\r\n\t(at 123.2 43) (layers "F.Cu" "B.Cu") (net 1) (uuid "near"))'
        text = f"""(kicad_pcb
            (version 20250513)
            (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
            (net 1 "GND")
            {far}
            {via}
            (gr_line (start 100 45) (end 160 45) (layer "Edge.Cuts"))
            (segment (start 100 44) (end 160 44) (net 1))
        )"""
        self.board.write_bytes(text.encode())
        project = Project.read(self.board)
        target = {"基板": [[(122, 42), (124, 44)]]}
        for selection in (
            dict(strokes_mm=target),
            dict(region_mm=[(124, 44), (122, 42)]),
            dict(reply_to=dict(target=dict(page="基板", strokes_mm=target))),
        ):
            material = design_context(project, dict(page="基板", **selection))
            self.assertLessEqual(
                len(json.dumps(material, ensure_ascii=False).encode()), MAX_INLINE_BYTES
            )
            self.assertEqual(material["file"], self.board.name)
            fragments = material["fragments"]
            self.assertIn(via, fragments)
            self.assertIn('(net 1 "GND")', fragments)
            for prefix in ("(layers", "(segment", "(gr_line"):
                self.assertTrue(any(f.startswith(prefix) for f in fragments))
            self.assertTrue(all(f in text for f in fragments))
            anchor = material["insert_before"]
            edit = dict(
                file=material["file"], before=anchor, after="(footprint NEW)\n" + anchor
            )
            result = edited(project, [edit])
            self.assertIn(
                "(footprint NEW)", forms(result.files[Path(self.board.name)].decode())
            )

    def test_quoted_parentheses_are_not_objects(self):
        quoted = r'(gr_text "\\ \" ) (via (at 1 2))" (at 3 4))'
        self.assertEqual(
            list(forms(f"(kicad_pcb {quoted} (net 1))")), [quoted, "(net 1)"]
        )

    def test_large_project_uses_displayed_child_sheet_without_selection(self):
        self.board.write_bytes(b" " * MAX_INLINE_BYTES)
        self.sheet.write_text(
            '(kicad_sch (sheet (property "Sheetfile" "child.kicad_sch")))'
        )
        child = self.root / "child.kicad_sch"
        child.write_text('(kicad_sch (text "child" (at 1 2)))')
        project = Project.read(self.sheet)
        target = dict(page="回路図  /child/", source_file=child.name)
        self.assertEqual(
            design_context(project, target)["text"], {child.name: child.read_text()}
        )

    def test_mismatched_copy_is_not_sent(self):
        def corrupted(project, work):
            work.mkdir()
            for path in project.files:
                (work / path).write_bytes(b"")

        with (
            patch.object(Project, "copy_to", corrupted),
            patch.object(codex.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "作業コピー"):
                codex.ask(self.project, {}, b"image")
            run.assert_not_called()

    def test_failure_diagnostics_do_not_echo_private_prompts(self):
        failure = SimpleNamespace(
            returncode=1, stderr="sensitive board data\nbwrap: Operation not permitted"
        )
        with patch.object(codex.subprocess, "run", return_value=failure):
            with self.assertRaisesRegex(RuntimeError, "実行制限") as error:
                codex.ask(self.project, {}, b"image")
            self.assertNotIn("sensitive", str(error.exception))
        with patch.object(
            codex.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 600)
        ):
            with self.assertRaisesRegex(RuntimeError, "10 分"):
                codex.ask(self.project, {}, b"image")
