"""Status checks never edit or save the open editor document."""

import os
from pathlib import Path
import stat
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from kipy.errors import ApiError, ConnectionError
from kipy.proto.common import ApiStatusCode as Status

from review import connection, ipc
from review.connection import Connection, Probe
from review.live_board import snapshot
from review.project import Project


class SocketsTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, KICAD_API_SOCKET="", KICAD_API_TOKEN="")
        )

    def test_local_kicad_sockets_only(self):
        directory = self.root / "kicad"
        directory.mkdir()
        sockets = ("api.sock", "api-314.sock", "api-other.sock", "test.sock")
        for name in sockets:
            (directory / name).touch()
        (directory / "api-123.sock").symlink_to(directory / "test.sock")
        (directory / "api-456.sock").touch()
        (directory / "api.lock").touch()
        # Simulate socket metadata without needing to bind in a sandbox.
        uid = os.getuid()
        lstat = Path.lstat

        def metadata(path):
            if path.name in sockets:
                return Mock(
                    st_mode=stat.S_IFSOCK,
                    st_uid=uid,
                    st_dev=1,
                    st_ino=sockets.index(path.name),
                )
            return lstat(path)

        self.enterContext(patch.object(Path, "lstat", metadata))
        with patch.object(
            ipc,
            "socket_directories",
            return_value=[directory, self.root / "absent", directory],
        ):
            self.assertCountEqual(
                ipc.socket_paths(),
                [f"ipc://{directory}/api.sock", f"ipc://{directory}/api-314.sock"],
            )
            with patch.object(os, "getuid", return_value=os.getuid() + 1):
                self.assertEqual(ipc.socket_paths(), ())

    def test_custom_tempdir_and_flatpak(self):
        with patch.object(ipc, "gettempdir", return_value=str(self.root)):
            self.assertIn(self.root / "kicad", ipc.socket_directories())
            self.assertIn(Path("/tmp/kicad"), ipc.socket_directories())
            self.assertIn(
                Path.home() / ".var/app/org.kicad.KiCad/cache/tmp/kicad",
                ipc.socket_directories(),
            )

    def test_inaccessible_socket_directory_reports_permissions(self):
        with (
            patch.object(ipc, "socket_directories", return_value=[self.root]),
            patch.object(Path, "iterdir", side_effect=PermissionError),
            self.assertRaisesRegex(ipc.EditorError, "権限") as failure,
        ):
            ipc.socket_paths()
        self.assertEqual(failure.exception.state, Connection.ERROR)
        self.assertIn(str(self.root), failure.exception.detail)

    def test_explicit_socket_or_token_disables_discovery(self):
        with patch.object(ipc, "socket_directories") as directories:
            for path in ("/tmp/example.sock", "ipc:///tmp/example.sock"):
                with patch.dict(os.environ, KICAD_API_SOCKET=path):
                    self.assertEqual(ipc.socket_paths(), ("ipc:///tmp/example.sock",))
            with patch.dict(os.environ, KICAD_API_TOKEN="private"):
                self.assertEqual(ipc.socket_paths(), (None,))
            directories.assert_not_called()


class ConnectionTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "board.kicad_pcb"
        self.original = "(kicad_pcb (version 20260206) (segment (width 0.30)))"
        self.changed = self.original.replace("0.30", "0.4")
        self.path.write_text(self.original)
        self.source = Project.read(self.path)
        self.paths = self.enterContext(
            patch.object(ipc, "socket_paths", return_value=("ipc:///mock/api.sock",))
        )
        self.client = self.enterContext(patch("kipy.KiCad"))
        self.board = self.client.return_value.get_board.return_value
        self.board.name = self.path.name
        self.board.document.project.path = str(self.root)
        self.board.get_as_string.return_value = self.original
        self.probe = Probe()

    def test_no_board_does_not_connect(self):
        path = self.root / "schematic.kicad_sch"
        path.write_text("(kicad_sch)")
        self.assertEqual(self.probe.check(Project.read(path)), Connection.NO_BOARD)
        self.client.assert_not_called()

    def test_different_board_does_not_fetch_contents(self):
        self.board.document.project.path = str(self.root / "other")
        self.assertEqual(self.probe.check(self.source), Connection.OTHER)
        self.board.get_as_string.assert_not_called()

    def test_no_running_kicad(self):
        self.paths.return_value = ()
        self.assertEqual(self.probe.check(self.source), Connection.OFFLINE)
        self.assertIn("ソケット", self.probe.detail)
        self.client.assert_not_called()

    def test_transport_error_and_empty_board_diagnostics(self):
        get_board = self.client.return_value.get_board
        get_board.side_effect = ConnectionError(
            "Failed to connect to KiCad: Permission denied"
        )
        self.assertEqual(self.probe.check(self.source), Connection.ERROR)
        self.assertIn("許可", self.probe.detail)
        get_board.side_effect = ConnectionError(
            "Error receiving reply from KiCad: Timed out"
        )
        self.assertEqual(self.probe.check(self.source), Connection.BUSY)
        get_board.side_effect = None
        self.board.name = ""
        self.assertEqual(self.probe.check(self.source), Connection.NO_EDITOR)
        self.board.get_as_string.assert_not_called()

    @patch.object(connection, "saved_snapshot")
    def test_manager_then_matching_editor_and_restart(self, normalize):
        normalize.return_value = snapshot(self.original)
        manager = Mock()
        manager.get_board.side_effect = ApiError("no handler", code=Status.AS_UNHANDLED)
        self.client.side_effect = [
            manager,
            manager,
            self.client.return_value,
            self.client.return_value,
        ]
        self.assertEqual(self.probe.check(self.source), Connection.NO_EDITOR)
        self.paths.return_value += ("ipc:///mock/api-42.sock",)
        self.assertEqual(self.probe.check(self.source), Connection.SAVED)
        self.assertIn("api-42.sock", self.probe.detail)
        self.paths.return_value = ("ipc:///mock/api-43.sock",)
        self.assertEqual(self.probe.check(self.source), Connection.SAVED)
        self.assertIn("api-43.sock", self.probe.detail)
        self.assertNotIn("api-42.sock", self.probe.detail)
        self.assertEqual(self.client.call_args.kwargs["socket_path"], self.probe.detail)
        normalize.assert_called_once()

    def test_selection_ignores_dead_and_same_named_board(self):
        self.paths.return_value = ("dead", "other", "target")
        other = Mock()
        other.get_board.return_value.name = str(self.root / "other" / self.path.name)
        self.client.side_effect = [
            ConnectionError("refused"),
            other,
            self.client.return_value,
        ]
        self.board.get_selection.return_value = [Mock(id=Mock(value="expected"))]
        self.assertEqual(ipc.selected_ids(self.path), {"expected"})
        other.get_board.return_value.get_selection.assert_not_called()

    def test_multiple_matching_editors_block_selection_and_probe(self):
        self.paths.return_value = ("first", "second")
        self.assertEqual(self.probe.check(self.source), Connection.AMBIGUOUS)
        self.board.get_as_string.assert_not_called()
        with self.assertRaisesRegex(ipc.EditorError, "複数"):
            ipc.selected_ids(self.path)
        self.board.get_selection.assert_not_called()

    def test_api_errors_are_not_reported_as_disabled_api(self):
        for code, expected in (
            (Status.AS_BUSY, Connection.BUSY),
            (Status.AS_NOT_READY, Connection.BUSY),
            (Status.AS_TIMEOUT, Connection.BUSY),
            (Status.AS_TOKEN_MISMATCH, Connection.ERROR),
        ):
            with self.subTest(code=code):
                self.client.return_value.get_board.side_effect = ApiError(
                    "private", code=code
                )
                self.assertEqual(self.probe.check(self.source), expected)
                self.assertNotIn("private", self.probe.detail)
        self.client.return_value.get_board.side_effect = ConnectionError("refused")
        self.assertEqual(self.probe.check(self.source), Connection.OFFLINE)

    @patch.object(connection, "saved_snapshot")
    def test_change_undo_and_saved_revision(self, normalize):
        normalize.side_effect = lambda source, p: snapshot(source.files[p].decode())
        with patch.object(connection, "snapshot", wraps=snapshot) as parse:
            self.assertEqual(self.probe.check(self.source), Connection.SAVED)
            self.assertEqual(self.probe.check(self.source), Connection.SAVED)
            parse.assert_called_once()
            self.board.get_as_string.return_value = self.changed
            self.assertEqual(self.probe.check(self.source), Connection.UNSAVED)
            self.board.get_as_string.return_value = self.original
            self.assertEqual(self.probe.check(self.source), Connection.SAVED)
            self.board.get_as_string.return_value = self.changed
            self.assertEqual(self.probe.check(self.source), Connection.UNSAVED)
            normalize.assert_called_once()
            self.path.write_text(self.changed)
            self.assertEqual(
                self.probe.check(Project.read(self.path)), Connection.SAVED
            )
            self.assertEqual(normalize.call_count, 2)
        self.board.save.assert_not_called()
        self.board.save_as.assert_not_called()
        self.board.begin_commit.assert_not_called()

    @patch.object(connection, "saved_snapshot")
    def test_reconnect_and_failed_comparison(self, normalize):
        self.client.side_effect = TimeoutError
        self.assertEqual(self.probe.check(self.source), Connection.BUSY)
        self.client.side_effect = None
        normalize.side_effect = [TimeoutExpired("worker", 30), snapshot(self.original)]
        self.assertEqual(self.probe.check(self.source), Connection.UNKNOWN)
        self.assertEqual(self.probe.check(self.source), Connection.SAVED)
        self.board.get_as_string.side_effect = TimeoutError
        self.assertEqual(self.probe.check(self.source), Connection.BUSY)
        self.client.return_value.get_board.side_effect = TimeoutError
        self.assertEqual(self.probe.check(self.source), Connection.BUSY)

    def test_normalization_uses_an_isolated_saved_copy(self):
        def run(args, *, cwd, env, **kwargs):
            source, output = args[-2:]
            self.assertEqual(env["KICAD_CONFIG_HOME"], str(cwd))
            self.assertTrue(source.is_relative_to(cwd))
            self.assertTrue(output.is_relative_to(cwd))
            self.assertNotEqual(source, self.path)
            self.assertEqual(source.read_text(), self.original)
            output.write_text(self.original.replace("0.30", "0.3"))

        self.path.write_text(self.changed)
        self.board.get_as_string.return_value = (
            "(kicad_pcb (segment   (width 0.3)) (version 20260206))"
        )
        with patch.object(connection.subprocess, "run", side_effect=run) as worker:
            self.assertEqual(self.probe.check(self.source), Connection.SAVED)
        self.assertFalse(worker.call_args.kwargs["cwd"].exists())
        self.assertEqual(self.path.read_text(), self.changed)
