"""Identify a matching open board and read its selection."""

from collections import Counter
from enum import Enum
import os
from pathlib import Path
import re
import stat
from tempfile import gettempdir


class Connection(Enum):
    SAVED = "接続済み"
    UNSAVED = "要保存"
    OTHER = "別の基板"
    OFFLINE = "未接続"
    NO_EDITOR = "基板待ち"
    BUSY = "応答待ち"
    AMBIGUOUS = "重複起動"
    ERROR = "APIエラー"
    UNKNOWN = "照合不可"
    NO_BOARD = "基板なし"

    @property
    def hint(self):
        return {
            Connection.SAVED: "KiCad で開いている基板とビューアの保存版が一致しています。",
            Connection.UNSAVED: "編集中の基板と保存版に差があります。内容を確認し、必要なら KiCad で保存してください。",
            Connection.OTHER: "KiCad では別の基板が開いています。ロックのない図面には直接保存できます。",
            Connection.OFFLINE: "KiCad は未接続です。ロックのない図面には起動せずに直接保存できます。",
            Connection.NO_EDITOR: "KiCad の API は応答しています。直接保存にはプロジェクトマネージャーから基板を開く必要はありません。",
            Connection.BUSY: "KiCad の処理が終わると自動で再確認します。開いているダイアログも確認してください。",
            Connection.AMBIGUOUS: "同じ基板を複数のエディターで開いています。反映先を一つに絞ってください。",
            Connection.ERROR: "KiCad API への問い合わせに失敗しました。",
            Connection.UNKNOWN: "基板には接続していますが、保存版との一致を確認できません。",
            Connection.NO_BOARD: "この設計には照合する基板がありません。",
        }[self]


class EditorError(ValueError):
    def __init__(self, state, detail=""):
        self.state = state
        self.detail = detail
        super().__init__(f"{state.hint}\n{detail}".rstrip())


def socket_directories():
    return (
        Path(gettempdir()) / "kicad",
        Path("/tmp/kicad"),
        Path.home() / ".var/app/org.kicad.KiCad/cache/tmp/kicad",
    )


def socket_paths():
    """Only probe KiCad's local sockets owned by the current user."""
    explicit = os.environ.get("KICAD_API_SOCKET")
    if explicit:
        return (f"ipc://{explicit}" if explicit.startswith("/") else explicit,)
    if os.environ.get("KICAD_API_TOKEN"):
        # Keep kipy's default endpoint. Never send a token to other instances.
        return (None,)

    found = {}
    denied = []
    for directory in dict.fromkeys(socket_directories()):
        try:
            entries = sorted(
                directory.iterdir(), key=lambda path: path.name != "api.sock"
            )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            denied.append(str(directory))
            continue
        for path in entries:
            if not re.fullmatch(r"api(?:-[0-9]+)?\.sock", path.name):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            except PermissionError:
                denied.append(str(path))
                continue
            if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
                found.setdefault((info.st_dev, info.st_ino), f"ipc://{path}")
    if not found and denied:
        raise EditorError(
            Connection.ERROR, "接続先を確認する権限がありません。\n" + "\n".join(denied)
        )
    return tuple(found.values())


def matching_board(path, client):
    board = client.get_board()
    if not board.name:
        raise EditorError(Connection.NO_EDITOR)
    name = Path(board.name)
    if not name.is_absolute():
        root = Path(board.document.project.path)
        if root.suffix == ".kicad_pro":
            root = root.parent
        if not root.is_absolute():
            raise EditorError(
                Connection.ERROR, "開いている基板の場所を確認できません。"
            )
        name = root / name
    if name.resolve() != path.resolve():
        raise EditorError(Connection.OTHER, f"開いている基板　{name}")
    return board


def is_busy(exc):
    from kipy.errors import ApiError, ConnectionError
    from kipy.proto.common import ApiStatusCode as Status

    if isinstance(exc, ApiError):
        return exc.code in (Status.AS_BUSY, Status.AS_NOT_READY, Status.AS_TIMEOUT)
    return isinstance(exc, TimeoutError) or (
        isinstance(exc, ConnectionError) and "timed out" in str(exc).lower()
    )


def _failure(exc):
    from kipy.errors import ApiError, ConnectionError
    from kipy.proto.common import ApiStatusCode as Status

    if isinstance(exc, EditorError):
        return exc.state, exc.detail
    if is_busy(exc):
        return Connection.BUSY, ""
    if isinstance(exc, ApiError):
        # A project manager without a PCB editor has no GetOpenDocuments handler.
        if exc.code == Status.AS_UNHANDLED or str(exc) == (
            "Expected to be able to retrieve at least one board"
        ):
            return Connection.NO_EDITOR, ""
        if exc.code == Status.AS_TOKEN_MISMATCH:
            return Connection.ERROR, "KiCad の接続トークンが一致しません。"
        return Connection.ERROR, f"API 応答コード {exc.code}"
    if isinstance(exc, ConnectionError):
        if any(
            message in str(exc).lower()
            for message in ("permission denied", "operation not permitted")
        ):
            return Connection.ERROR, "API ソケットへの接続が許可されていません。"
        return Connection.OFFLINE, ""
    return Connection.ERROR, type(exc).__name__


def connect_board(path, *, timeout_ms=2000):
    """Resolve once per operation. Keep the returned client for the entire write."""
    from kipy import KiCad

    match = None
    failures = {}
    for endpoint in socket_paths():
        label = endpoint or "既定の接続先"
        try:
            client = KiCad(socket_path=endpoint, timeout_ms=timeout_ms)
            board = matching_board(path, client)
        except Exception as exc:
            state, detail = _failure(exc)
            failures.setdefault(state, []).append(f"{label}　{detail}".rstrip())
            continue
        if match is not None:
            raise EditorError(Connection.AMBIGUOUS, f"{match[2]}\n{label}")
        match = client, board, label
    if match is not None:
        return match

    for state in (
        Connection.BUSY,
        Connection.ERROR,
        Connection.OTHER,
        Connection.NO_EDITOR,
        Connection.OFFLINE,
    ):
        if state in failures:
            raise EditorError(state, "\n".join(failures[state]))
    raise EditorError(Connection.OFFLINE, "KiCad の API ソケットが見つかりません。")


def selected_ids(path, client=None):
    if client is None:
        _, board, _ = connect_board(path)
    else:
        board = matching_board(path, client)
    return {item.id.value for item in board.get_selection() if item.id.value}


def match(items, ids):
    matches = [item for item in items if item.uid in ids]
    # A zone can span several layers. Repeated IDs on the same key are ambiguous.
    counts = Counter(item.key for item in matches)
    ambiguous = {item.uid for item in matches if counts[item.key] > 1}
    return [item for item in matches if item.uid not in ambiguous], ambiguous


def reveal(items, view):
    if view.focus_layer and not all(item.visible(view) for item in items):
        view.focus_layer = None
    for item in items:
        view.excluded.discard(item.kind)
        if not item.visible(view):
            view.hidden.discard(item.layers[0])
    view.region = None
    view.net = ""
    view.selection = {item.key for item in items}
    return [point for item in items for point in (item.bounds[:2], item.bounds[2:])]
