"""Snapshot, validate and publish KiCad changes independently of the GUI."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
from functools import partial
from pathlib import Path
import json
import os
import re
import subprocess
import tempfile

from kicad_review import kireview_sch as sch

DRAWINGS = (".kicad_sch", ".kicad_pcb")
SETTINGS = (".kicad_pro", ".kicad_dru")


def backup_directory():
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "kicad-tools/backups"


def blocking_locks(locks, targets):
    """The schematic editor can lock just the root of an entire hierarchy."""
    targets = set(targets)
    schematic = any(path.suffix == ".kicad_sch" for path in targets)
    return tuple(
        path
        for path in locks
        if path in targets or (schematic and path.suffix == ".kicad_sch")
    )


class DesignLocked(ValueError):
    def __init__(self, paths):
        self.paths = tuple(map(Path, paths))
        names = "、".join(map(str, self.paths))
        super().__init__(
            f"KiCad のロックを検出しました。{names} を保存して閉じてください。\n"
            "原本に変更がなければ、同じ案をもう一度反映できます。"
            "変更があれば同期後の再検査結果を確認してください。"
        )


@dataclass(frozen=True)
class Project:
    root: Path
    stem: str
    files: dict[Path, bytes]

    @classmethod
    def read(cls, path):
        path = Path(path).absolute()
        if not path.is_file() or path.suffix not in (*DRAWINGS, ".kicad_pro"):
            raise ValueError("KiCad のプロジェクト、回路図または基板を選択してください")
        root = path.parent.resolve()
        pending = [Path(path.stem + suffix) for suffix in DRAWINGS + SETTINGS]
        pending.extend([Path("sym-lib-table"), Path("fp-lib-table")])
        files = {}
        sheets = set()
        while pending:
            rel = pending.pop()
            file = root / rel
            if rel in files:
                continue
            if rel.is_absolute() or ".." in rel.parts or file.resolve() != file:
                raise ValueError(f"外部参照・リンクは未対応です　{rel}")
            if not file.is_file():
                if rel in sheets:
                    raise ValueError(f"子シートが見つかりません　{rel}")
                continue
            files[rel] = file.read_bytes()
            if rel.suffix == ".kicad_sch":
                tree = sch.parse_sexpr(files[rel].decode())[0]
                for sheet in sch.children(tree, "sheet"):
                    for field in sch.children(sheet, "property"):
                        if field[1] in ("Sheetfile", "Sheet file"):
                            child = rel.parent / field[2]
                            if child.suffix != ".kicad_sch":
                                raise ValueError(f"不正な子シート参照　{child}")
                            sheets.add(child)
                            pending.append(child)
        if not any(p.suffix in DRAWINGS for p in files):
            raise ValueError("同名の回路図または基板がありません")
        return cls(root, path.stem, files)

    def main(self, suffix):
        p = Path(self.stem + suffix)
        return p if p in self.files else None

    def copy_to(self, directory):
        for rel, data in self.files.items():
            p = directory / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)

    def locked_files(self) -> tuple[Path, ...]:
        """Check KiCad lock markers without reading the design contents."""
        return tuple(
            p for p in self.files if (self.root / p.parent / f"~{p.name}.lck").exists()
        )

    def ensure_unlocked(self, *targets):
        paths = self.locked_files()
        if targets:
            paths = blocking_locks(paths, targets)
        if paths:
            raise DesignLocked(paths)

    def verify_contents(self):
        for p, data in self.files.items():
            file = self.root / p
            if file.resolve() != file or file.read_bytes() != data:
                raise ValueError(f"原本が更新されました。開き直してください　{p}")
        for suffix in DRAWINGS + SETTINGS:
            if not self.main(suffix) and (self.root / (self.stem + suffix)).exists():
                raise ValueError("プロジェクト構成が変わりました。開き直してください")
        for name in ("sym-lib-table", "fp-lib-table"):
            if Path(name) not in self.files and (self.root / name).exists():
                raise ValueError("ライブラリ表が追加されました。開き直してください")

    def verify_source(self, *targets):
        self.verify_contents()
        self.ensure_unlocked(*targets)

    @contextmanager
    def writer(self):
        """Serialize review windows even across renames made by KiCad on save."""
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("別の画面で同じフォルダーの設計に反映中です") from exc
            yield
        finally:
            os.close(fd)

    def backup(self):
        state = backup_directory()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        backup = Path(tempfile.mkdtemp(dir=state))
        self.copy_to(backup)
        return backup


def edited(project, edits):
    """Resolve exact text replacements against a single immutable baseline."""
    spans = {}
    for edit in edits:
        p = Path(edit["file"])
        if p.suffix not in DRAWINGS or p not in project.files:
            raise ValueError(f"編集対象外のファイル　{p}")
        before, after = edit["before"].encode(), edit["after"].encode()
        data = project.files[p]
        start = data.find(before)
        if not before or start < 0 or data.find(before, start + 1) >= 0:
            raise ValueError(f"変更箇所が一意に決まりません　{p}")
        spans.setdefault(p, []).append((start, start + len(before), after))
    files = project.files.copy()
    for p, changes in spans.items():
        limit = len(files[p])
        for start, end, after in sorted(changes, reverse=True):
            if end > limit:
                raise ValueError("変更箇所が重複しています")
            files[p] = files[p][:start] + after + files[p][end:]
            limit = start
        if p.suffix == ".kicad_sch":

            def sheet_refs(data):
                tree = sch.parse_sexpr(data.decode())[0]
                return sch.children(tree, "sheet")

            if sheet_refs(files[p]) != sheet_refs(project.files[p]):
                raise ValueError("階層シートの構成変更には対応していません")
    return Project(project.root, project.stem, files)


def item_key(group, item):
    # KiCad can report either a pad or its coincident track endpoint on reruns.
    if group == "unconnected_items":
        description = item.get("description", "")
        net = re.search(r"\[(.+)\]", description)
        layer = re.search(
            r"\b((?:F|B|In\d+)\.Cu)\b", description[net.end() :] if net else ""
        )
        pos = item.get("pos", {})
        if net and layer and "x" in pos and "y" in pos:
            return ("end", net[1], layer[1], pos["x"], pos["y"])
    return ("id", item.get("uuid", ""))


@dataclass(frozen=True)
class Finding:
    key: tuple
    page: str
    points: tuple
    details: str

    @property
    def title(self):
        check_name = "DRC" if self.page == "基板" else "ERC"
        return f"{check_name} {self.key[1]}　{self.key[-1]}"


def finding(key, items):
    page = "回路図  " + key[0] if key[0].startswith("/") else "基板"
    points = []
    for item in items:
        pos = item.get("pos") or {}
        if "x" in pos and "y" in pos:
            points.append((pos["x"], pos["y"]))
    return Finding(
        key, page, tuple(points), " / ".join(i.get("description", "") for i in items)
    )


def scan(project):
    details = []
    counts = check(project, details)
    return counts, details


def check(project, details=None):
    issues = Counter()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        project.copy_to(directory)
        for suffix in DRAWINGS:
            p = project.main(suffix)
            if not p:
                continue
            report = directory / (suffix + ".json")
            cmd = ["kicad-cli"]
            if suffix == ".kicad_sch":
                cmd += ["sch", "erc"]
            else:
                cmd += ["pcb", "drc", "--refill-zones"]
                if project.main(".kicad_sch"):
                    cmd.append("--schematic-parity")
            result = subprocess.run(
                [*cmd, "--format", "json", "-o", str(report), str(p)],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=180,
            )
            if result.returncode:
                raise ValueError(
                    f"{p} の検査に失敗しました　{result.stderr or result.stdout}"
                )
            data = json.loads(report.read_text())
            if suffix == ".kicad_sch":
                groups = [(s["path"], s["violations"]) for s in data["sheets"]]
            else:
                groups = [(k, data[k]) for k in ("violations", "unconnected_items")]
                if project.main(".kicad_sch"):
                    groups.append(("schematic_parity", data["schematic_parity"]))
            for group, items in groups:
                for item in items:
                    key = (
                        group,
                        item["severity"],
                        item["type"],
                        tuple(sorted(item_key(group, i) for i in item["items"])),
                        # A fresh export directory must not turn the same
                        # project-relative library warning into a new issue.
                        item["description"].replace(tmp + "/", "./"),
                    )
                    issues[key] += 1
                    if details is not None:
                        details.append(finding(key, item["items"]))
    return issues


def replace(file, data, *, expected, check_lock):
    if file.resolve() != file:
        raise ValueError(f"原本が更新されました　{file.name}")
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), file.stat().st_mode & 0o777)
            os.fsync(stream.fileno())
            # The editor may have saved or opened the board while staging it.
            if file.resolve() != file or file.read_bytes() != expected:
                raise ValueError(f"原本が更新されました　{file.name}")
            check_lock()
            os.replace(tmp, file)
        finally:
            tmp.unlink(missing_ok=True)


@dataclass
class Candidate:
    source: Project
    result: Project
    added: Counter
    fixed: Counter
    findings: list = field(default_factory=list)

    @classmethod
    def validate(cls, source, result, baseline=None):
        if result.files == source.files:
            raise ValueError("変更はありません")
        before, original = baseline if baseline is not None else scan(source)
        after, proposal = scan(result)
        candidate = cls(source, result, after - before, before - after)
        for records, delta, state in (
            (proposal, candidate.added, "新規"),
            (original, candidate.fixed, "解消"),
        ):
            remaining = delta.copy()
            for record in records:
                if remaining[record.key] > 0:
                    candidate.findings.append((state, record))
                    remaining[record.key] -= 1
                elif state == "新規":
                    candidate.findings.append(("既存", record))
        candidate.findings.sort(key=lambda row: ("新規", "解消", "既存").index(row[0]))
        return candidate

    @property
    def changed(self):
        return [
            p for p in self.source.files if self.result.files[p] != self.source.files[p]
        ]

    @property
    def blocked(self):
        return any(
            k[1] == "error" or k[0] in ("schematic_parity", "unconnected_items")
            for k in self.added
        )

    @property
    def board_only(self):
        return self.changed == [self.source.main(".kicad_pcb")]

    def publish(self, *, automatic=False, approved=False):
        if not (automatic or approved):
            return None
        if self.blocked:
            raise ValueError("新しいエラー・未配線・回路図との不一致を解消してください")
        with self.source.writer():
            return self._publish()

    def _publish(self):
        changed = self.changed
        self.source.verify_source(*changed)
        backup = self.source.backup()
        self.source.verify_source(*changed)
        written = []
        try:
            for rel in changed:
                replace(
                    self.source.root / rel,
                    self.result.files[rel],
                    expected=self.source.files[rel],
                    check_lock=partial(self.source.ensure_unlocked, *changed),
                )
                written.append(rel)
            # Confirm the saved design, including unchanged files used by ERC/DRC.
            self.result.verify_contents()
        except Exception as exc:
            unrestored = []
            for rel in reversed(written):
                try:
                    # A new lock on another file must not prevent safe rollback.
                    replace(
                        self.source.root / rel,
                        self.source.files[rel],
                        expected=self.result.files[rel],
                        check_lock=partial(self.source.ensure_unlocked, rel),
                    )
                except (OSError, ValueError):
                    unrestored.append(str(rel))
            if unrestored:
                raise RuntimeError(
                    f"反映中止　復元できなかったファイル　{'、'.join(unrestored)}"
                    f"\nバックアップ　{backup}"
                ) from exc
            if isinstance(exc, DesignLocked):
                raise
            raise RuntimeError(f"反映中止　{exc}　バックアップ {backup}") from exc
        return backup
