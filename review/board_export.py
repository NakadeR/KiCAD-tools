"""Convert two working copies into KiCad-native boards and IPC item messages."""

import base64
from itertools import chain
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory


def build_bridge(work):
    # The editor and this worker must use the same protobuf and SWIG runtime.
    # Build in a private directory. Do not load extensions from the project.
    interface = Path(__file__).resolve().with_name("board_any.i")
    subprocess.run(
        ["swig", "-c++", "-python", "-o", "bridge.cxx", str(interface)],
        cwd=work,
        check=True,
    )
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-shared",
            "-fPIC",
            "-I" + sysconfig.get_path("include"),
            "bridge.cxx",
            "-lprotobuf",
            "-o",
            "_board_any.so",
        ],
        cwd=work,
        check=True,
    )


def export(pcb, bridge, source, output):
    board = pcb.LoadBoard(str(source))
    # Skip project settings. Only the board file is needed for comparison.
    if not pcb.SaveBoard(str(output.with_suffix(".kicad_pcb")), board, True):
        raise RuntimeError("KiCad で基板の比較用コピーを保存できませんでした")
    items = {}
    seen = set()
    # Footprints contain their own pads, text and graphics in the IPC format.
    for item in chain(
        board.GetFootprints(),
        board.GetTracks(),
        board.GetDrawings(),
        board.Zones(),
        board.Groups(),
    ):
        uid = item.m_Uuid.AsString()
        if uid in seen:
            items.pop(uid, None)
            continue
        seen.add(uid)
        if not hasattr(item, "Serialize"):
            continue
        message = bridge.Any()
        item.Serialize(message)
        data = bridge.serialize(message)
        if data:
            items[uid] = base64.b64encode(data).decode("ascii")
    output.with_suffix(".json").write_text(json.dumps(items))


def main(before, after, destination):
    if any(destination.iterdir()):
        raise ValueError("比較用の出力先には空のディレクトリを指定してください")
    with TemporaryDirectory() as work:
        os.environ.update(
            KICAD_CONFIG_HOME=work,
            XDG_CONFIG_HOME=work,
            XDG_CACHE_HOME=work,
            TMPDIR=work,
        )
        build_bridge(work)
        sys.path.insert(0, work)
        import pcbnew
        import board_any

        export(pcbnew, board_any, before, destination / "before")
        export(pcbnew, board_any, after, destination / "after")


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
