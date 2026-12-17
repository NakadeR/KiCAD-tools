"""Read-only status of the open PCB editor. Used off the GTK thread."""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from .ipc import Connection, EditorError, connect_board, is_busy
from .live_board import snapshot


def saved_snapshot(source, pcb):
    # Use the same KiCad serializer as live publishing, without compiling the
    # protobuf bridge. Keep wx in a separate process and off the real project.
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        source.copy_to(root / "source")
        output = root / "normalized.kicad_pcb"
        subprocess.run(
            [
                "/usr/bin/python3",
                "-I",
                "-c",
                "import pcbnew, sys\n"
                "board = pcbnew.LoadBoard(sys.argv[1])\n"
                "sys.exit(0 if pcbnew.SaveBoard(sys.argv[2], board, True) else 1)",
                root / "source" / pcb,
                output,
            ],
            cwd=root,
            env=dict(
                os.environ,
                KICAD_CONFIG_HOME=tmp,
                XDG_CONFIG_HOME=tmp,
                XDG_CACHE_HOME=tmp,
                TMPDIR=tmp,
            ),
            capture_output=True,
            timeout=30,
            check=True,
        )
        return snapshot(output.read_text())


class Probe:
    """Poll serially per window. Never use the cached status to authorize a write."""

    def __init__(self):
        self.detail = ""
        self._source = None
        self._baseline = None
        self._digest = None
        self._status = Connection.UNKNOWN

    def check(self, source):
        self.detail = ""
        if self._source is not source:
            self._source = source
            self._baseline = self._digest = None
        pcb = source.main(".kicad_pcb") if source else None
        if not pcb:
            return Connection.NO_BOARD

        try:
            _, board, self.detail = connect_board(source.root / pcb)
        except EditorError as exc:
            self.detail = exc.detail
            return exc.state
        except Exception as exc:
            self.detail = type(exc).__name__
            return Connection.ERROR

        try:
            live = board.get_as_string()
        except Exception as exc:
            self.detail += f"\n{type(exc).__name__}"
            return Connection.BUSY if is_busy(exc) else Connection.UNKNOWN

        try:
            # KiCad 10 does not expose a modified bit on the document. Only
            # parse the editor's serialization again if the content changes.
            digest = sha256(live.encode()).digest()
            if digest != self._digest:
                if self._baseline is None:
                    self._baseline = saved_snapshot(source, pcb)
                self._status = (
                    Connection.SAVED
                    if snapshot(live) == self._baseline
                    else Connection.UNSAVED
                )
                self._digest = digest
            return self._status
        except Exception as exc:
            self.detail += f"\n{type(exc).__name__}"
            return Connection.UNKNOWN
