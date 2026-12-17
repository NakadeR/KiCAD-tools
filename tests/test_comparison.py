from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
import math
import tempfile

import numpy as np

from review import codex, comparison, project
from review.drawing import Drawing, View
from review.items import Item
from review.render import raster, track_angle


class OverlayTest(TestCase):
    def test_readable_track_angles(self):
        self.assertAlmostEqual(track_angle((2, 2), (0, 0)), math.pi / 4)
        self.assertAlmostEqual(track_angle((0, 2), (2, 0)), -math.pi / 4)
        self.assertAlmostEqual(track_angle((0, 1), (0, 4)), -math.pi / 2)
        self.assertEqual(track_angle((2, 0), (0, 0)), 0)

    def test_registered_diff_colours_and_common_background(self):
        def drawing(x):
            marker = Item(
                "zone",
                "zone",
                [x, 2, x + 3, 4],
                ["F.Cu"],
                fills=[[(x, 2), (x + 3, 2), (x + 3, 4), (x, 4)]],
            )
            return Drawing((x, 0, 12, 8), {}, {}, {}, True, [marker])

        before, after = drawing(1), drawing(8)
        pages, changes = comparison.compare({"pcb": before}, {"pcb": after})
        self.assertEqual(pages["pcb"].bounds, (1, 0, 19, 8))
        self.assertEqual(len(changes), 1)
        for dpi in (1, 2):
            frame = raster(pages["pcb"], View(scale=10), 220, 100, dpi)
            pixels = np.frombuffer(frame.image.get_data(), dtype=np.uint32).reshape(
                100 * dpi, 220 * dpi
            )
            self.assertEqual(pixels[30 * dpi, 20 * dpi] & 0xFFFFFF, 0xFF637E)
            self.assertEqual(pixels[30 * dpi, 90 * dpi] & 0xFFFFFF, 0x38F5A5)
            self.assertEqual(pixels[50 * dpi, 20 * dpi], pixels[50 * dpi, 90 * dpi])

    def test_attributes_and_move(self):
        old = Item("uid", "footprint", [0, 0, 4, 4], ref="R1", text="1k")
        new = Item("uid", "footprint", [1, 2, 5, 6], ref="R1", text="2k", angle=90)
        delta = list(
            comparison.changes(
                "pcb", SimpleNamespace(items=[old]), SimpleNamespace(items=[new])
            )
        )
        self.assertEqual(len(delta), 1)
        self.assertIn("移動", delta[0].title)
        self.assertIn("1k → 2k", delta[0].title)
        self.assertIn("90°", delta[0].title)
        self.assertEqual(delta[0].points, ([0, 0], [4, 4], [1, 2], [5, 6]))


class ProposalTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pcb = self.root / "demo.kicad_pcb"
        self.pcb.write_text("source")
        self.source = project.Project.read(self.pcb)
        self.pages = {"基板": Drawing((0, 0, 10, 10), {}, {}, {}, True)}
        self.answer = {
            "summary": "比較",
            "options": [
                dict(
                    title=name,
                    summary="変更説明",
                    edits=[dict(file=self.pcb.name, before="source", after=name)],
                )
                for name in ("first", "second")
            ],
        }

    def prepare(self):
        def reply(cmd, **kwargs):
            schema = json.loads(Path(cmd[cmd.index("--output-schema") + 1]).read_text())
            self.assertIn("options", schema["properties"])
            self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(self.answer))
            return SimpleNamespace(returncode=0)

        with (
            patch.object(codex.subprocess, "run", reply),
            patch.object(comparison.drawing, "load", return_value=self.pages),
        ):
            return comparison.prepare(self.source, self.pages, {}, b"image", True)

    def test_independent_choices_and_shared_baseline(self):
        with patch.object(project, "check", return_value=Counter()) as checks:
            summary, options = self.prepare()
        self.assertEqual(checks.call_count, 3)
        self.assertEqual(summary, "比較")
        self.assertEqual(len(options), 2)
        self.assertEqual(self.pcb.read_text(), "source")
        with patch.dict("os.environ", XDG_STATE_HOME=str(self.root / "state")):
            backup = options[1].candidate.publish(approved=True)
            self.assertEqual(self.pcb.read_text(), "second")
            self.assertEqual((backup / self.pcb.name).read_text(), "source")
            with self.assertRaises(ValueError):
                options[0].candidate.publish(approved=True)

    def test_invalid_first_choice_does_not_block_second(self):
        self.answer["options"][0]["edits"][0]["before"] = "missing"
        with patch.object(project, "check", return_value=Counter()):
            summary, options = self.prepare()
        self.assertIn("除外", summary)
        self.assertEqual(len(options), 1)
        self.assertTrue(options[0].title.startswith("B"))
        self.assertEqual(self.pcb.read_text(), "source")

    def test_question_does_not_run_checks(self):
        self.answer["options"] = []
        with patch.object(project, "check") as check:
            self.assertEqual(self.prepare(), ("比較", []))
            check.assert_not_called()

    def test_new_existing_fixed_with_coordinates(self):
        erc = project.finding(
            ("/CH1/", "warning", "type", (), "erc"), [dict(pos=dict(x=1, y=2))]
        )
        drc = project.finding(
            ("violations", "error", "type", (), "drc"),
            [dict(pos=dict(x=4, y=5)), dict(pos=dict(x=8, y=9))],
        )
        self.assertEqual(erc.page, "回路図  /CH1/")
        self.assertEqual(drc.page, "基板")
        self.assertEqual(drc.points, ((4, 5), (8, 9)))
        result = project.edited(self.source, self.answer["options"][0]["edits"])
        before = Counter({erc.key: 2}), [erc, erc]
        after = Counter({erc.key: 1, drc.key: 1}), [erc, drc]
        with patch.object(project, "scan", side_effect=[before, after]):
            c = project.Candidate.validate(self.source, result)
        self.assertEqual(c.findings, [("新規", drc), ("解消", erc), ("既存", erc)])
        self.assertTrue(c.blocked)
        for mode in (dict(approved=True), dict(automatic=True)):
            with self.assertRaises(ValueError):
                c.publish(**mode)
        self.assertEqual(self.pcb.read_text(), "source")
