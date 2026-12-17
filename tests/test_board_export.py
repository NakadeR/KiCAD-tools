"""Exercise the native converter without connecting to a KiCad session."""

import base64
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from google.protobuf.any_pb2 import Any
from kipy.board_types import BoardLayer, FootprintInstance, Pad, Track, unwrap

from review import board_export


def items(path):
    return {
        uid: unwrap(Any.FromString(base64.b64decode(data, validate=True)))
        for uid, data in json.loads(path.read_bytes()).items()
    }


class BoardExportTest(unittest.TestCase):
    def test_nonempty_output_cannot_overwrite_working_files(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp)
            source = output / "before.kicad_pcb"
            source.write_bytes(b"original")
            with self.assertRaisesRegex(ValueError, "空のディレクトリ"):
                board_export.main(source, source, output)
            self.assertEqual(source.read_bytes(), b"original")

    @unittest.skipUnless(
        shutil.which("swig")
        and shutil.which("g++")
        and Path("/usr/include/google/protobuf/any.pb.h").is_file(),
        "KiCad IPC conversion requires SWIG, g++ and protobuf development headers",
    )
    def test_native_footprint_move_and_board_only_test_point(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "export"
            output.mkdir()
            before = root / "before.kicad_pcb"
            after = root / "after.kicad_pcb"
            resistor = "11111111-1111-4111-8111-111111111111"
            point = "22222222-2222-4222-8222-222222222222"
            trace = "33333333-3333-4333-8333-333333333333"
            baseline = f"""(kicad_pcb (version 20260206) (generator "pcbnew")
              (footprint "Demo:R" (layer "F.Cu") (uuid "{resistor}")
                (at 30 32)
                (property "Reference" "R1" (at 0 0) (layer "F.SilkS")))"""
            addition = f"""
              (footprint "Demo:TP" (layer "F.Cu") (uuid "{point}")
                (at 30 42)
                (property "Reference" "TP1" (at 0 -2) (layer "F.SilkS"))
                (attr smd board_only exclude_from_pos_files exclude_from_bom)
                (pad "1" smd circle (at 0 0) (size 1.2 1.2)
                  (layers "F.Cu" "F.Mask") (net "GND")))
              (segment (start 30 42) (end 31 42) (width 0.3) (layer "F.Cu")
                (net "GND") (uuid "{trace}"))"""
            before.write_text(baseline + ")")
            after.write_text(
                baseline.replace("(at 30 32)", "(at 31 32)") + addition + ")"
            )
            before.with_suffix(".kicad_pro").write_text("{}")
            originals = {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
            subprocess.run(
                [
                    "/usr/bin/python3",
                    "-I",
                    board_export.__file__,
                    before,
                    after,
                    output,
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(
                originals, {p: p.read_bytes() for p in root.iterdir() if p.is_file()}
            )
            self.assertEqual(
                {f.name for f in output.iterdir()},
                {"before.kicad_pcb", "after.kicad_pcb", "before.json", "after.json"},
            )
            self.assertNotIn(point, (output / before.name).read_text())
            self.assertIn(point, (output / after.name).read_text())
            old, new = items(output / "before.json"), items(output / "after.json")
            self.assertEqual(set(new) - set(old), {point, trace})
            self.assertEqual(old[resistor].position.x, 30_000_000)
            self.assertEqual(new[resistor].position.x, 31_000_000)
            self.assertIsInstance(new[point], FootprintInstance)
            self.assertTrue(new[point].proto.attributes.not_in_schematic)
            pad = unwrap(new[point].proto.definition.items[0])
            self.assertIsInstance(pad, Pad)
            self.assertEqual(pad.net.name, "GND")
            self.assertEqual(
                set(pad.proto.pad_stack.layers),
                {BoardLayer.BL_F_Cu, BoardLayer.BL_F_Mask},
            )
            self.assertEqual(pad.proto.pad_stack.copper_layers[0].size.x_nm, 1_200_000)
            self.assertIsInstance(new[trace], Track)
            self.assertEqual(new[trace].width, 300_000)
            self.assertEqual(new[trace].net.name, "GND")
            self.assertEqual(new[trace].layer, BoardLayer.BL_F_Cu)
