"""Apply a reviewed PCB-only delta through the editor's undoable IPC transaction."""

import base64
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .design_context import forms
from .ipc import connect_board, matching_board
from .project import Project

# Compare whole top-level forms. The IPC writer wraps lines differently and
# includes standalone library headers inside footprints.
TOKEN = re.compile(r'"(?:[^"\\]++|\\.)*"|[^\s()"]+|[()]')
HEADER = re.compile(r"\n\t\t\((?:version|generator|generator_version) [^)]*\)")
ID = re.compile(r'\n\t\t\(uuid "([0-9a-fA-F-]{36})"\)')
CHILD_ID = re.compile(r'\(uuid "[0-9a-fA-F-]{36}"\)')
SUPPORTED = {
    "footprint",
    "segment",
    "arc",
    "via",
    "gr_text",
    "gr_line",
    "gr_arc",
    "gr_circle",
    "gr_rect",
    "gr_poly",
    "gr_curve",
}
UNSUPPORTED = "この変更は基板エディターで直接反映できません。KiCad を閉じて通常の反映をお使いください。"


class SyncRequired(RuntimeError):
    """The editor may already hold changes. Never replay the transaction."""


def snapshot(text, new_footprints=()):
    if not text.startswith("(kicad_pcb") or not text.rstrip().endswith(")"):
        raise ValueError("KiCad から完全な基板を取得できませんでした")
    result = Counter()
    for raw in forms(text):
        kind = raw[1:].split(None, 1)[0].rstrip(")")
        match = ID.search(raw)
        uid = match[1] if match else None
        if kind == "footprint":
            raw = HEADER.sub("", raw)
            # KiCad regenerates child UUIDs when creating a new footprint. The
            # parent ID, pad numbers, nets, geometry, attributes etc. must match.
            if uid in new_footprints:
                raw = CHILD_ID.sub("(uuid)", raw)
        result[kind, uid, " ".join(TOKEN.findall(raw))] += 1
    if not result:
        raise ValueError("基板の要素を取得できませんでした")
    return result


def convert(candidate):
    """Run system pcbnew in a separate interpreter, using only private copies."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        pcb = candidate.changed[0]
        candidate.source.copy_to(root / "original")
        candidate.result.copy_to(root / "proposal")
        out = root / "export"
        out.mkdir()
        script = Path(__file__).with_name("board_export.py").resolve()
        try:
            subprocess.run(
                [
                    "/usr/bin/python3",
                    "-I",
                    script,
                    root / "original" / pcb,
                    root / "proposal" / pcb,
                    out,
                ],
                cwd=root,
                capture_output=True,
                timeout=90,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                "KiCad 連携用の基板変換に失敗しました。pcbnew、swig、g++、python3-dev、libprotobuf-dev を確認してください。"
            ) from exc
        return [
            (
                (out / f"{name}.kicad_pcb").read_text(),
                json.loads((out / f"{name}.json").read_bytes()),
            )
            for name in ("before", "after")
        ]


def changed_items(current, other, messages):
    from google.protobuf.any_pb2 import Any
    from kipy.board_types import unwrap

    result = {}
    counts = Counter()
    for (_, uid, _), count in current.items():
        counts[uid] += count
    for kind, uid, _ in current - other:
        if kind not in SUPPORTED or not uid or counts[uid] != 1 or uid not in messages:
            raise ValueError(UNSUPPORTED)
        item = unwrap(Any.FromString(base64.b64decode(messages[uid], validate=True)))
        if item.id.value != uid:
            raise ValueError(UNSUPPORTED)
        result[uid] = item
    return result


@dataclass
class Plan:
    before: Counter
    after: Counter
    create: list
    update: list
    remove: list
    new_footprints: set

    @classmethod
    def prepare(cls, candidate):
        (original, old_items), (proposal, new_items) = convert(candidate)
        before, after = snapshot(original), snapshot(proposal)
        old = changed_items(before, after, old_items)
        new = changed_items(after, before, new_items)
        if not old and not new:
            raise ValueError(UNSUPPORTED)
        for uid in new.keys() & old.keys():
            if type(old[uid]) is not type(new[uid]) or old[uid].proto == new[uid].proto:
                raise ValueError(UNSUPPORTED)
        added = new.keys() - old.keys()
        footprints = {
            uid for kind, uid, _ in after if kind == "footprint" and uid in added
        }
        return cls(
            before,
            snapshot(proposal, footprints) if footprints else after,
            [item for uid, item in new.items() if uid not in old],
            [item for uid, item in new.items() if uid in old],
            [item for uid, item in old.items() if uid not in new],
            footprints,
        )

    def stage(self, board):
        if self.remove:
            board.remove_items(self.remove)
        for items, send in (
            (self.update, board.update_items),
            (self.create, board.create_items),
        ):
            if items:
                result = send(items)
                if Counter(item.id.value for item in result) != Counter(
                    item.id.value for item in items
                ):
                    raise ValueError("KiCad が変更の一部を受け付けませんでした")
        # Updates may already be visible, while creates/deletes wait for push.
        # Any other edit is a conflict, even if it has not been saved to disk.
        staged = snapshot(board.get_as_string(), self.new_footprints)
        if not (self.before & self.after) <= staged <= (self.before | self.after):
            raise ValueError("反映中に検査した変更案以外の編集を検出しました")

    def verify_live(self, board):
        if snapshot(board.get_as_string()) != self.before:
            raise ValueError(
                "KiCad の編集中の基板と保存版が一致しません。KiCad で保存し、同期後に差分を確認してください。"
            )

    def verify_result(self, text):
        if snapshot(text, self.new_footprints) != self.after:
            raise ValueError("KiCad の反映結果と検査した変更案が一致しません")


def publish(candidate, *, approved=False, client=None):
    """Never write a locked file ourselves. Only the matching editor may save."""
    if not approved or candidate.blocked or not candidate.board_only:
        raise ValueError("検査済みの基板単独の案を選んで承認してください")
    with candidate.source.writer():
        return _publish(candidate, client)


def _publish(candidate, client):
    source = candidate.source
    pcb = candidate.changed[0]
    path = source.root / pcb
    source.verify_contents()
    if client is None:
        client, board, _ = connect_board(path, timeout_ms=15000)
    else:
        board = matching_board(path, client)

    plan = Plan.prepare(candidate)
    plan.verify_live(board)
    source.verify_contents()
    backup = source.backup()
    board = matching_board(path, client)
    commit = board.begin_commit()
    try:
        plan.verify_live(board)
        source.verify_contents()
        plan.stage(board)
        source.verify_contents()
    except Exception:
        try:
            board.drop_commit(commit)
            plan.verify_live(board)
        except Exception as exc:
            raise SyncRequired(
                f"KiCad で変更の取り消しを確認できませんでした。\nバックアップ　{backup}"
            ) from exc
        raise

    # On a timeout push_commit may have succeeded. Do not issue another push,
    # undo an unrelated action, or reload a board over the user's changes.
    try:
        board.push_commit(commit, "KiCad Review")
        reviewed = board.get_as_string()
        plan.verify_result(reviewed)
        source.verify_contents()
        board = matching_board(path, client)
        if board.get_as_string() != reviewed:
            raise ValueError("保存直前に基板が変更されました")
        board.save()
        saved = Project.read(path)
        plan.verify_result(saved.files[pcb].decode())
        return backup, saved
    except Exception as exc:
        raise SyncRequired(
            f"{exc}\nKiCad 側に変更が残っている可能性があります。保存状態を確認し、必要なら元に戻してください。\nバックアップ　{backup}"
        ) from exc
