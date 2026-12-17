"""Prepare and compare independent alternatives against the same project."""

from dataclasses import dataclass, replace
import difflib
import math

import cairo
import numpy as np

from . import codex, drawing
from .changes import Change, center, changes, jump_targets
from .project import Candidate, edited, scan


def compare(pages, preview):
    if pages.keys() != preview.keys():
        raise ValueError("図面の構成が変わったため反映できません")
    overlays = {}
    entries = []
    for name, after in preview.items():
        before = pages[name]
        delta = list(changes(name, before, after))
        entries.extend(jump_targets(delta, before, after))
        x, y, w, h = before.bounds
        u, v, r, b = after.bounds
        left, top = min(x, u), min(y, v)
        bounds = (left, top, max(x + w, u + r) - left, max(y + h, v + b) - top)
        overlays[name] = replace(
            after,
            bounds=bounds,
            layers=before.layers | after.layers,
            comparison=(before, after, delta),
        )
    return overlays, entries


@dataclass
class Option:
    title: str
    summary: str
    candidate: Candidate
    pages: dict
    overlays: dict
    changes: list[Change]
    text: str
    edits: list


def prepare(source, pages, request, image, multiple, *, on_check=None):
    data = codex.ask(source, request, image, multiple=multiple)
    if multiple:
        specs = [
            {**spec, "title": f"{label}　{spec['title']}"}
            for label, spec in zip("AB", data["options"])
        ]
    else:
        specs = (
            [dict(title="A　変更案", summary="", edits=data["edits"])]
            if data["edits"]
            else []
        )
    if specs and on_check:
        on_check()
    return validate_options(source, pages, data["summary"], specs)


def validate_options(source, pages, summary, specs):
    """Rebuild previews and run the same checks for fresh and saved proposals."""
    options = []
    failures = []
    baseline = scan(source) if specs else None
    for spec in specs:
        title = spec["title"]
        try:
            result = edited(source, spec["edits"])
            if any(o.candidate.result.files == result.files for o in options):
                raise ValueError("他の案と同一の変更です")
            candidate = Candidate.validate(source, result, baseline)
            preview = drawing.load(candidate.result)
            overlays, entries = compare(pages, preview)
            lines = []
            for p in candidate.changed:
                lines.extend(
                    difflib.unified_diff(
                        source.files[p].decode().splitlines(),
                        candidate.result.files[p].decode().splitlines(),
                        fromfile=str(p),
                        tofile=str(p),
                        lineterm="",
                    )
                )
            options.append(
                Option(
                    title,
                    spec["summary"],
                    candidate,
                    preview,
                    overlays,
                    entries,
                    "\n".join(lines),
                    spec["edits"],
                )
            )
        except Exception as exc:
            failures.append(f"{title} を除外　{exc}")
    return "\n".join([summary, *failures]), options


def difference(cr, view, before, after, delta):
    """Compare KiCad pixels in one drawing coordinate system, before UI marks."""
    surface = cr.get_target()
    width, height = surface.get_width(), surface.get_height()
    original = cairo.ImageSurface(cairo.FORMAT_RGB24, width, height)
    original.set_device_scale(*surface.get_device_scale())
    old = cairo.Context(original)
    old.set_matrix(cr.get_matrix())
    before.paint(old, view)
    after.paint(cr, view)
    original.flush()
    surface.flush()
    a = np.frombuffer(original.get_data(), dtype=np.uint32).reshape(height, width)
    b = np.frombuffer(surface.get_data(), dtype=np.uint32).reshape(height, width)
    # Process strips so the extra temporary arrays stay bounded on HiDPI.
    bg = sum(
        round(value * 255) << shift
        for value, shift in zip(after.background, (16, 8, 0))
    )
    plus, minus = (0x38F5A5, 0xFF637E) if after.board else (0x008856, 0xD62448)
    for y in range(0, height, 96):
        left = a[y : y + 96]
        right = b[y : y + 96]
        diff = ((left ^ right) & 0xFFFFFF) != 0
        src, dst = left[diff], right[diff]

        def contrast(pixels):
            result = np.zeros(pixels.shape, dtype=np.int16)
            for bit in (0, 8, 16):
                channel = ((pixels >> bit) & 255).astype(np.int16)
                result += np.abs(channel - ((bg >> bit) & 255))
            return result

        # Quiet common geometry and preserve the original canvas background.
        right[:] = 0xFF000000 | ((right & bg) + (((right ^ bg) & 0xFEFEFE) >> 1))
        right[diff] = np.where(contrast(dst) >= contrast(src), plus, minus) | 0xFF000000
    surface.mark_dirty()
    for change in delta:
        a, b = change.before, change.after
        if (
            not a
            or not b
            or b.kind not in ("symbol", "footprint")
            or not b.visible(view)
        ):
            continue
        x, y = center(a)
        u, v = center(b)
        cr.save()
        cr.set_source_rgb(*((1, 0.76, 0.08) if after.board else (0.78, 0.4, 0.02)))
        cr.set_line_width(2 / view.scale)
        if math.hypot(x - u, y - v) * view.scale > 4:
            cr.move_to(x, y)
            cr.line_to(u, v)
            cr.stroke()
            cr.translate(u, v)
            cr.rotate(math.atan2(v - y, u - x))
            cr.move_to(0, 0)
            cr.line_to(-9 / view.scale, -4 / view.scale)
            cr.line_to(-9 / view.scale, 4 / view.scale)
            cr.fill()
        else:
            cr.set_dash([4 / view.scale, 3 / view.scale])
            b.outline(cr)
            cr.stroke()
        cr.restore()
