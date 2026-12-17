"""Exercise IPC transactions without opening or contacting a real editor."""

import base64
from collections import Counter
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from google.protobuf.any_pb2 import Any
from kipy.board_types import Track

from review import live_board
from review.project import Candidate, Project


def tracks(*specs):
    """Build matching board text and IPC messages for the converter stub."""
    messages = {}
    forms = ["(version 20260206)"]
    for number, width in specs:
        track = Track()
        uid = f"11111111-1111-4111-8111-{number:012d}"
        track.id.value = uid
        track.width = width * 1000
        message = Any()
        message.Pack(track.proto)
        messages[uid] = base64.b64encode(message.SerializeToString()).decode()
        forms.append(f'(segment\n\t\t(width {width / 1000})\n\t\t(uuid "{uid}")\n\t)')
    return "(kicad_pcb\n\t" + "\n\t".join(forms) + "\n)", messages


class LiveBoardTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_STATE_HOME=str(root / "state")))
        self.before, old = tracks((1, 200), (2, 300))
        self.after, new = tracks((1, 400), (3, 350))
        self.convert = self.enterContext(patch.object(live_board, "convert"))
        self.convert.return_value = (self.before, old), (self.after, new)

        self.path = root / "demo.kicad_pcb"
        self.path.write_text(self.before)
        self.path.with_suffix(".kicad_sch").write_text("(kicad_sch)")
        self.lock = root / "~demo.kicad_pcb.lck"
        self.lock.write_text("locked")
        source = Project.read(self.path)
        result = replace(
            source, files={**source.files, Path(self.path.name): self.after.encode()}
        )
        self.candidate = Candidate(source, result, Counter(), Counter())

        self.client = Mock()
        board = self.board = self.client.get_board.return_value
        board.name = str(self.path)
        self.live = self.before
        board.get_as_string.side_effect = lambda: self.live
        board.update_items.side_effect = self.update_tracks
        board.create_items.side_effect = lambda items: items
        board.push_commit.side_effect = lambda *_: setattr(self, "live", self.after)
        board.drop_commit.side_effect = lambda *_: setattr(self, "live", self.before)
        board.save.side_effect = lambda: self.path.write_text(self.live)

    def update_tracks(self, items):
        # Updates are visible before push, additions and deletions are queued.
        self.live = tracks((1, 400), (2, 300))[0]
        return items

    def publish(self):
        return live_board.publish(self.candidate, approved=True, client=self.client)

    def test_one_undoable_commit_and_editor_save_with_original_backup(self):
        self.live = tracks((2, 300), (1, 200))[0]
        backup, saved = self.publish()
        self.assertEqual((backup / self.path.name).read_text(), self.before)
        self.assertEqual(self.lock.read_text(), "locked")
        self.assertEqual(self.path.read_text(), self.after)
        self.assertEqual(saved.files, self.candidate.result.files)
        board = self.board
        board.begin_commit.assert_called_once()
        for send, width in (
            (board.remove_items, 300000),
            (board.update_items, 400000),
            (board.create_items, 350000),
        ):
            send.assert_called_once()
            self.assertEqual([t.width for t in send.call_args.args[0]], [width])
        board.push_commit.assert_called_once_with(
            board.begin_commit.return_value, "KiCad Review"
        )
        board.save.assert_called_once()
        board.drop_commit.assert_not_called()

    def test_requires_approval_clean_checks_and_board_only(self):
        with self.assertRaises(ValueError):
            live_board.publish(self.candidate, client=self.client)
        self.candidate.added["clearance", "error"] = 1
        with self.assertRaises(ValueError):
            self.publish()
        self.candidate.added.clear()
        self.candidate.result.files[Path("demo.kicad_sch")] += b"\n"
        with self.assertRaises(ValueError):
            self.publish()
        self.client.get_board.assert_not_called()
        self.assertEqual(self.path.read_text(), self.before)

    def test_same_name_in_another_project(self):
        self.board.name = self.path.name
        self.board.document.project.path = str(self.path.parent / "other")
        with self.assertRaises(ValueError):
            self.publish()
        self.board.begin_commit.assert_not_called()

    @patch("review.ipc.socket_paths", return_value=("other", "target"))
    @patch("kipy.KiCad")
    def test_discovery_pins_one_matching_client_through_save(self, connect, paths):
        other = Mock()
        other.get_board.return_value.name = str(
            self.path.parent / "elsewhere" / self.path.name
        )
        connect.side_effect = [other, self.client]
        live_board.publish(self.candidate, approved=True)
        paths.assert_called_once()
        self.assertEqual(connect.call_count, 2)
        other.get_board.return_value.get_as_string.assert_not_called()
        other.get_board.return_value.begin_commit.assert_not_called()
        other.get_board.return_value.save.assert_not_called()
        self.assertEqual(self.client.get_board.call_count, 3)
        self.board.save.assert_called_once()

    @patch("review.ipc.socket_paths", return_value=("first", "second"))
    @patch("kipy.KiCad")
    def test_duplicate_open_board_never_starts_transaction(self, connect, paths):
        second = Mock()
        second.get_board.return_value.name = str(self.path)
        connect.side_effect = [self.client, second]
        with self.assertRaisesRegex(ValueError, "複数"):
            live_board.publish(self.candidate, approved=True)
        paths.assert_called_once()
        self.board.begin_commit.assert_not_called()
        second.get_board.return_value.begin_commit.assert_not_called()
        self.convert.assert_not_called()
        self.assertEqual(self.path.read_text(), self.before)

    def test_other_review_window_cannot_apply_concurrently(self):
        with self.candidate.source.writer():
            with self.assertRaisesRegex(ValueError, "反映中"):
                self.publish()
            with self.assertRaisesRegex(ValueError, "反映中"):
                self.candidate.publish(automatic=True)
        self.client.get_board.assert_not_called()
        self.publish()
        self.board.save.assert_called_once()

    def test_unsaved_edit_in_editor(self):
        self.live = tracks((1, 220), (2, 300))[0]
        with self.assertRaises(ValueError):
            self.publish()
        self.board.begin_commit.assert_not_called()
        self.board.save.assert_not_called()

    def test_unsupported_setting_change_blocks_entire_plan(self):
        original, (text, items) = self.convert.return_value
        self.convert.return_value = (
            original,
            (text[:-1] + "(general (thickness 1.2)))", items),
        )
        with self.assertRaises(ValueError):
            self.publish()
        self.board.begin_commit.assert_not_called()

    def test_external_save_during_staging_is_preserved(self):
        def create(items):
            self.path.write_text("external")
            return items

        self.board.create_items.side_effect = create
        with self.assertRaises(ValueError):
            self.publish()
        self.board.drop_commit.assert_called_once_with(
            self.board.begin_commit.return_value
        )
        self.board.push_commit.assert_not_called()
        self.board.save.assert_not_called()
        self.assertEqual(self.path.read_text(), "external")

    def test_unexpected_editor_change_during_staging_aborts_before_push(self):
        def create(items):
            self.live = tracks((1, 400), (2, 300), (4, 200))[0]
            return items

        self.board.create_items.side_effect = create
        with self.assertRaisesRegex(ValueError, "反映中"):
            self.publish()
        self.board.drop_commit.assert_called_once()
        self.board.push_commit.assert_not_called()
        self.board.save.assert_not_called()
        self.assertEqual(self.path.read_text(), self.before)

    def test_rollback_mismatch_requires_sync(self):
        self.board.create_items.side_effect = lambda _: []
        self.board.drop_commit.side_effect = None
        with self.assertRaises(live_board.SyncRequired):
            self.publish()
        self.board.push_commit.assert_not_called()
        self.board.save.assert_not_called()

    def test_missing_ipc_result_aborts_transaction(self):
        self.board.create_items.side_effect = lambda _: []
        with self.assertRaises(ValueError):
            self.publish()
        self.board.drop_commit.assert_called_once_with(
            self.board.begin_commit.return_value
        )
        self.board.push_commit.assert_not_called()
        self.assertEqual(self.path.read_text(), self.before)

    def test_uncertain_rollback_requires_sync(self):
        self.board.create_items.side_effect = TimeoutError
        self.board.drop_commit.side_effect = TimeoutError
        with self.assertRaises(live_board.SyncRequired):
            self.publish()
        self.board.drop_commit.assert_called_once()
        self.board.push_commit.assert_not_called()
        self.board.save.assert_not_called()

    def assert_sync_without_replay(self, *, saves=0):
        with self.assertRaises(live_board.SyncRequired):
            self.publish()
        self.board.begin_commit.assert_called_once()
        self.board.push_commit.assert_called_once()
        self.board.drop_commit.assert_not_called()
        self.assertEqual(self.board.save.call_count, saves)
        self.assertEqual(self.path.read_text(), self.before)

    def test_uncertain_push(self):
        self.board.push_commit.side_effect = TimeoutError
        self.assert_sync_without_replay()

    def test_editor_mismatch_after_push(self):
        self.board.push_commit.side_effect = None
        self.assert_sync_without_replay()

    def test_edit_during_verification_stops_save(self):
        def commit(*_):
            self.board.get_as_string.side_effect = [self.after, self.before]

        self.board.push_commit.side_effect = commit
        self.assert_sync_without_replay()

    def test_disk_mismatch_after_save(self):
        self.board.save.side_effect = None
        self.assert_sync_without_replay(saves=1)

    def test_comparison_preserves_whitespace_inside_strings(self):
        snapshot = live_board.snapshot
        text = '(kicad_pcb (gr_text "A  B" (at 3 4)))'
        self.assertEqual(snapshot(text), snapshot(text.replace("(at ", "(at\n ")))
        self.assertNotEqual(snapshot(text), snapshot(text.replace("A  B", "A B")))

    def test_regenerated_pad_id_only_allowed_on_new_footprint(self):
        snapshot = live_board.snapshot
        point = "11111111-1111-4111-8111-111111111111"
        pad = "22222222-2222-4222-8222-222222222222"
        text = (
            f'(kicad_pcb\n\t(footprint "Demo:TP"\n\t\t(uuid "{point}")'
            f'\n\t\t(pad "1" smd circle\n\t\t\t(net "GND")\n\t\t\t(uuid "{pad}"))))'
        )
        actual = text.replace(pad, "33333333-3333-4333-8333-333333333333")
        self.assertNotEqual(snapshot(actual), snapshot(text))
        self.assertEqual(snapshot(actual, {point}), snapshot(text, {point}))
        self.assertNotEqual(
            snapshot(actual.replace("GND", "VCC"), {point}), snapshot(text, {point})
        )
