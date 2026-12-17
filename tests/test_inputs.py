import io
from pathlib import Path
import signal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import wave

from review import ipc, speech
from review.drawing import View
from review.items import Item


class SpeechTest(TestCase):
    def test_local_wav_and_hints(self):
        pcm = b"\x01\x00" * 16000
        with patch.object(speech.subprocess, "run") as run:
            run.return_value = SimpleNamespace(
                stdout="  抵抗のR2\n".encode(), returncode=0
            )
            self.assertEqual(
                speech.transcribe(
                    pcm, "whisper-cli", "model", ["R2", "C1", "other text"]
                ),
                "抵抗のR2",
            )
            args = run.call_args.args[0]
            self.assertEqual(args[args.index("-l") + 1], "ja")
            self.assertEqual(args[args.index("-f") + 1], "-")
            self.assertEqual(args[args.index("-of") + 1], "-")
            hint = args[args.index("--prompt") + 1]
            self.assertIn("R2、C1", hint)
            self.assertNotIn("other text", hint)
            with wave.open(io.BytesIO(run.call_args.kwargs["input"])) as audio:
                self.assertEqual(audio.getparams()[:4], (1, 2, 16000, 16000))
                self.assertEqual(audio.readframes(16000), pcm)

    def test_silence_and_short_recordings(self):
        with patch.object(speech.subprocess, "run") as run:
            for pcm in [b"short", bytes(16000)]:
                with self.assertRaises(ValueError):
                    speech.transcribe(pcm, "unused", "unused")
            run.assert_not_called()

    @patch.object(speech, "tools", return_value=("whisper-cli", "model"))
    @patch.object(speech.subprocess, "Popen")
    @patch.object(speech, "transcribe", return_value="R2")
    def test_stop_and_recognize(self, transcribe, popen, tools):
        proc = popen.return_value
        proc.communicate.return_value = (b"pcm", b"")
        recording = speech.Recording(("R2",))
        recording.stop()
        proc.send_signal.assert_called_once_with(signal.SIGINT)
        callback = Mock()
        self.assertEqual(recording.finish(callback), "R2")
        callback.assert_called_once()
        transcribe.assert_called_once_with(b"pcm", "whisper-cli", "model", ("R2",))

    def test_optional_corrections_only_for_known_parts(self):
        text = "アールツーとC 10、アールスリー、R99、0.35ミリメートル、4.7キロオーム、10マイクロファラド"
        edits = speech.corrections(text, {"R2", "C10"})
        self.assertEqual(
            [(text[a:b], replacement) for a, b, replacement in edits],
            [
                ("アールツー", "R2"),
                ("C 10", "C10"),
                ("ミリメートル", "mm"),
                ("キロオーム", "kΩ"),
                ("マイクロファラド", "µF"),
            ],
        )
        self.assertEqual(
            list(speech.corrections("R2 1ミリアンペア", {"R2"})), [(4, 10, "mA")]
        )


class IpcTest(TestCase):
    def test_matching_file_only(self):
        client = Mock()
        board = client.get_board.return_value
        board.name = "demo.kicad_pcb"
        board.document.project.path = "/tmp/project"
        board.get_selection.return_value = [
            SimpleNamespace(id=SimpleNamespace(value="track"))
        ]
        with self.assertRaises(ValueError):
            ipc.selected_ids(Path("/tmp/other/demo.kicad_pcb"), client)
        board.get_selection.assert_not_called()
        self.assertEqual(
            ipc.selected_ids(Path("/tmp/project/demo.kicad_pcb"), client), {"track"}
        )

    def test_ambiguous_ids_and_multilayer_zone(self):
        items = [
            Item("repeated", "pad", [0, 0, 1, 1], ["F.Cu"]),
            Item("repeated", "pad", [2, 2, 3, 3], ["F.Cu"]),
            Item("zone", "zone", [0, 0, 2, 2], ["F.Cu"]),
            Item("zone", "zone", [1, 1, 3, 3], ["B.Cu"]),
            Item("track", "track", [2, 2, 4, 4], ["F.Cu"]),
        ]
        matched, ambiguous = ipc.match(items, {"repeated", "zone", "missing"})
        self.assertEqual(matched, items[2:4])
        self.assertEqual(ambiguous, {"repeated"})
        view = View(
            focus_layer="B.Cu", hidden={"F.Cu"}, excluded={"zone", "via"}, net="GND"
        )
        points = ipc.reveal(matched, view)
        self.assertEqual(points, [[0, 0], [2, 2], [1, 1], [3, 3]])
        self.assertEqual(view.selection, {("zone", "F.Cu"), ("zone", "B.Cu")})
        self.assertIsNone(view.focus_layer)
        self.assertFalse(view.net)
        self.assertEqual(view.excluded, {"via"})
        self.assertTrue(all(item.visible(view) for item in matched))
