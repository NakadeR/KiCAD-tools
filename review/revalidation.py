"""Recheck independent options without changing the original request."""

from collections import defaultdict
from pathlib import Path

from .design_context import REFERENCE, UUID, forms
from .project import edited


class Conflict(ValueError):
    """No alternative can safely be replayed on the latest saved design."""


def ensure_independent(previous, source, edits):
    # Reuse the same path, uniqueness, overlap and hierarchy checks as a fresh
    # proposal. Never search for a nearby or approximate replacement.
    edited(source, edits)
    by_file = defaultdict(list)
    for edit in edits:
        by_file[Path(edit["file"])].append(edit)
    for path, changes in by_file.items():
        old, new = previous.files[path], source.files[path]
        if new != old:
            check_items(path, old.decode(), new.decode(), changes)


def check_items(path, old, new, changes):
    fragments = []
    additions = {UUID: set(), REFERENCE: set()}
    for edit in changes:
        before, after = edit["before"], edit["after"]
        fragments.append(before)
        for pattern, added in additions.items():
            added.update(set(pattern.findall(after)) - set(pattern.findall(before)))
        # An insertion leaves its anchor in place. A second insertion of the
        # same object would therefore pass the uniqueness check above.
        if before in after:
            for part in after.partition(before)[::2]:
                addition = part.strip()
                if addition and new.count(addition) > old.count(addition):
                    raise ValueError(f"追加対象が既に存在します　{path}")

    # KiCad can reformat new objects while saving. Check their identities too.
    for pattern, added in additions.items():
        if added and added.intersection(pattern.findall(new)) - set(
            pattern.findall(old)
        ):
            raise ValueError(f"追加する識別子が既に存在します　{path}")

    # A fragment such as a coordinate may still be unique but now belong
    # to a different component. Require its enclosing item to be intact.
    for form in forms(old):
        if any(part in form for part in fragments) and form not in new:
            raise ValueError(f"対象の要素が更新されています　{path}")


def revalidate(job, source, pages, validate_options):
    """Run in the worker. Only JobQueue.finish mutates the job on completion."""
    specs = job.specs
    summary = job.summary
    if job.rechecking:
        specs = []
        conflicts = []
        for spec in job.specs:
            try:
                ensure_independent(job.previous, source, spec["edits"])
            except ValueError as exc:
                conflicts.append(f"{spec['title']} を除外　{exc}")
            else:
                specs.append(spec)
        if not specs:
            raise Conflict(
                "保存版と変更箇所が競合しています。\n" + "\n".join(conflicts)
            )
        summary = "\n".join([summary, *conflicts])
    summary, options = validate_options(source, pages, summary, specs)
    if len(options) != len(specs):
        # Keep the specs on a transient inspection or rendering failure.
        raise ValueError(summary)
    return summary, options
