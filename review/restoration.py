"""Preview an offline undo or redo using verified local snapshots."""

from hashlib import sha256
from pathlib import Path

from . import comparison, drawing
from .history import fingerprint
from .project import Candidate, Project, backup_directory, edited
from .undo import reverse_changes


def record(option, backup, saved_id):
    return {
        "backup": backup.name,
        "before": fingerprint(option.candidate.source),
        "after": saved_id,
        "edits": option.edits,
    }


def transition_record(candidate, backup):
    """Keep the exact context of the most recent undo or redo."""
    return {
        "backup": backup.name,
        "before": fingerprint(candidate.source),
        "files": {
            str(path): sha256(candidate.result.files[path]).hexdigest()
            for path in candidate.changed
        },
    }


def _read_backup(stem, record):
    folder = record["backup"]
    if not folder or Path(folder).name != folder or folder == "..":
        raise ValueError
    backup = backup_directory() / folder
    if backup.is_symlink():
        raise ValueError
    board = backup / (stem + ".kicad_pcb")
    snapshot = Project.read(
        board if board.is_file() else board.with_suffix(".kicad_sch")
    )
    if fingerprint(snapshot) != record["before"]:
        raise ValueError
    return snapshot


def restore_project(current, data, *, reapply=False):
    # The summary is user-visible text, never a source of file paths or edits.
    try:
        before = _read_backup(current.stem, data)
        edits = data["edits"]
        after = edited(before, edits)
        if fingerprint(after) != data["after"]:
            raise ValueError
        # An insertion's neighbors may already have changed before undo.
        # For files unchanged since that operation, its backup is exact.
        exact = {}
        if "generation" in data and data["generation"] % 2 != int(reapply):
            raise ValueError
        if (last := data.get("last")) is not None:
            previous = _read_backup(current.stem, last)
            for name, digest in last["files"].items():
                path = Path(name)
                if sha256(current.files[path]).hexdigest() == digest:
                    exact[path] = previous.files[path]
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "バックアップと変更履歴を照合できません。元のファイルは変更していません。"
        ) from exc
    target, base = (after, before) if reapply else (before, after)
    return reverse_changes(target, base, current, edits, exact=exact)


def preview(source, pages, data, *, reapply=False):
    source.verify_contents()
    result = restore_project(source, data, reapply=reapply)
    candidate = Candidate.validate(source, result)
    restored = drawing.load(result)
    overlays, changes = comparison.compare(pages, restored)
    source.verify_contents()
    return comparison.Option(
        "再反映" if reapply else "取り消し",
        "もう一度反映する内容を確認してください。"
        if reapply
        else "元に戻す内容を確認してください。",
        candidate,
        restored,
        overlays,
        changes,
        "",
        [],
    ), source.locked_files()
