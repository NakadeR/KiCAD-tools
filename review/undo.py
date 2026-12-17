"""Reverse one saved proposal on the current snapshot, without writing files."""

from collections import Counter
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path
import re

from .design_context import REFERENCE, UUID, forms
from .project import DRAWINGS, Project


def _blocks(data):
    """Keep each complete top-level item together with its leading whitespace."""
    text = data.decode()
    header = re.match(r"\s*\(kicad_(?:pcb|sch)\b", text)
    if not header:
        raise ValueError("図面の構成を確認できません")
    blocks = [header.group()]
    offset = header.end()
    for item in forms(text):
        end = text.index(item, offset) + len(item)
        blocks.append(text[offset:end])
        offset = end
    blocks.append(text[offset:])
    if blocks[-1].strip() != ")":
        raise ValueError("図面の末尾を確認できません")
    return blocks


def _check_identities(base, live, changes):
    # A later edit may have reused an identity with different positions or text.
    removed = [block for i, j, _ in changes for block in base[i:j]]
    restored = [block for _, _, blocks in changes for block in blocks]
    for pattern in (UUID, REFERENCE):
        keys = {key for b in removed + restored for key in pattern.findall(b)}
        if keys:
            prior = Counter(key for b in base for key in pattern.findall(b))
            now = Counter(key for b in live for key in pattern.findall(b))
            for key in keys:
                if prior[key] != now[key] or (pattern is UUID and now[key] > 1):
                    raise ValueError("対象の識別子または部品番号が競合しています")

    # Metadata such as title_block has no UUID. Do not reinsert it if
    # another block of the same kind appeared since the deletion.
    def anonymous(blocks):
        return Counter(
            block.split(maxsplit=1)[0].rstrip(")")
            for block in blocks
            if not UUID.search(block) and not REFERENCE.search(block)
        )

    additions = anonymous(restored) - anonymous(removed)
    if additions and additions & (anonymous(live) - anonymous(base)):
        raise ValueError("復元する項目が後から追加されています")


def _merge(original, saved, current):
    old, base, live = map(_blocks, (original, saved, current))
    # Diff the two known versions only. Never use approximate matches to locate
    # a change on the live design, even when it is a one-character edit.
    changes = [
        (i, j, old[x:y])
        for tag, i, j, x, y in SequenceMatcher(None, base, old).get_opcodes()
        if tag != "equal"
    ]
    saved_counts = Counter(block.lstrip() for block in base)
    live_counts = Counter(block.lstrip() for block in live)
    positions = {block: i for i, block in enumerate(live)}

    def unique(block):
        return saved_counts[block.lstrip()] == live_counts[block.lstrip()] == 1

    result = []
    offset = 0
    for start, end, restore in changes:
        remove = base[start:end]
        if remove:
            pos = positions.get(remove[0])
            if (
                pos is None
                or not all(map(unique, remove))
                or live[pos : pos + len(remove)] != remove
            ):
                raise ValueError("対象が変更されたか、一意に特定できません")
        else:
            # To restore a deletion, surviving neighbors must agree on the gap.
            anchors = {
                positions[block] + shift
                for block, shift in ((base[start - 1], 1), (base[start], 0))
                if block in positions and unique(block)
            }
            if len(anchors) != 1:
                raise ValueError("削除した要素の復元位置を特定できません")
            pos = anchors.pop()
        if pos < offset:
            raise ValueError("対象の並び順が変更されています")
        if any(live_counts[b.lstrip()] > saved_counts[b.lstrip()] for b in restore):
            raise ValueError("復元する要素が既に存在します")
        result.extend(live[offset:pos])
        result.extend(restore)
        offset = pos + len(remove)
    result.extend(live[offset:])

    _check_identities(base, live, changes)
    return "".join(result).encode()


def reverse_changes(
    before: Project, after: Project, current: Project, edits: list[dict], *, exact=None
) -> Project:
    """Return a candidate for the verified edits, preserving unrelated work."""
    files = current.files.copy()
    for path in dict.fromkeys(Path(edit["file"]) for edit in edits):
        if path.suffix not in DRAWINGS or any(
            path not in project.files for project in (before, after, current)
        ):
            raise ValueError(f"変更対象の図面を確認できません　{path}")
        old, saved, live = before.files[path], after.files[path], files[path]
        if old == saved:
            continue
        if exact and path in exact:
            files[path] = exact[path]
            continue
        if live == old:
            raise ValueError(f"既に変更後の内容と一致しています　{path}")
        try:
            files[path] = old if live == saved else _merge(old, saved, live)
        except ValueError as exc:
            raise ValueError(f"{exc}　{path}") from exc
    if files == current.files:
        raise ValueError("反映する変更がありません")
    return replace(current, files=files)
