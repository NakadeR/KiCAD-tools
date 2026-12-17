"""Turn extracted geometry into per-item links for a proposal."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from .items import Item, KINDS


def center(item):
    if item.anchor is not None:
        return item.anchor
    x, y, r, b = item.bounds
    return (x + r) / 2, (y + b) / 2


def layers(item):
    # A footprint lists every layer on its side, including non-copper layers.
    if item.kind == "footprint":
        return [layer for layer in item.layers if layer.endswith(".Cu")] or item.layers
    return item.layers


@dataclass
class Change:
    page: str
    title: str
    before: Item | None
    after: Item | None

    @property
    def points(self):
        return tuple(
            point
            for item in (self.before, self.after)
            if item
            for point in (item.bounds[:2], item.bounds[2:])
        )

    def reveal(self, view):
        """Reveal the old and new positions without selecting them for a request."""
        targets = [layers(o) for o in (self.before, self.after) if o and o.layers]
        if view.focus_layer and any(view.focus_layer not in group for group in targets):
            view.focus_layer = None
        if not view.focus_layer:
            for group in targets:
                if all(layer in view.hidden for layer in group):
                    view.hidden.discard(group[0])
        if self.before and self.after and self.before.fills != self.after.fills:
            view.fills = True
        return self.points


def label(item):
    if item.kind in ("symbol", "footprint"):
        return item.ref or KINDS[item.kind]
    if item.kind == "text":
        return " ".join(filter(None, (item.ref, "注記")))
    if item.kind == "pad":
        name = ".".join(filter(None, (item.ref, item.pin)))
        return f"{name} パッド" if name else "パッド"
    return " ".join(filter(None, (item.ref, item.net, KINDS[item.kind])))


def describe(a, b):
    item = b or a
    if not a or not b:
        title = ("＋ " if b else "− ") + label(item)
        repeated = (
            item.kind == "footprint" and item.ref.rstrip("0123456789") == item.text
        )
        if item.text and not repeated and item.text not in (item.ref, item.net):
            title += f"　{item.text}"
        if item.kind == "pad" and item.net:
            title += f"　{item.net}"
        if item.kind == "track" and item.width:
            title += f"　幅 {item.width:g} mm"
        visible = layers(item)
        if len(visible) == 1:
            title += f"　{visible[0]}"
        return title

    fields = []
    x, y = center(a)
    u, v = center(b)
    if (x, y) != (u, v) and a.kind in ("symbol", "footprint"):
        fields.append(f"移動 Δ({u - x:+.3g}, {v - y:+.3g}) mm")
    elif (x, y) != (u, v) and a.text == b.text:
        fields.append(f"中心 ({x:.2f}, {y:.2f}) → ({u:.2f}, {v:.2f}) mm")
    if a.text != b.text:
        fields.append(f"{a.text or '空欄'} → {b.text or '空欄'}")
    if a.net != b.net and (a.net, b.net) != (a.text, b.text):
        fields.append(f"{a.net or 'ネット名なし'} → {b.net or 'ネット名なし'}")
    rename = a.ref != b.ref and a.kind in ("symbol", "footprint")
    if a.ref != b.ref and not rename:
        fields.append(f"{a.ref} → {b.ref}")
    if a.pin != b.pin:
        fields.append(f"ピン {a.pin} → {b.pin}")
    if a.width != b.width:
        fields.append(f"幅 {a.width:g} → {b.width:g} mm")
    if a.angle != b.angle:
        fields.append(f"{a.angle:g}° → {b.angle:g}°")
    if layers(a) != layers(b):
        fields.append(f"{', '.join(layers(a))} → {', '.join(layers(b))}")
    if a.fills != b.fills:
        fields.append("塗りつぶし")
    title = label(a if a.net == b.net else replace(a, net=""))
    if rename:
        title += f" → {label(b)}"
        if not fields:
            return title
    if a.text and a.text == b.text and a.kind in ("text", "label") and a.text != a.net:
        title += f" {a.text}"
    return title + "　" + (" / ".join(fields) or "形状")


def changes(page, original, proposal):
    by_key = defaultdict(lambda: ([], []))
    for side, drawing in enumerate((original, proposal)):
        for item in drawing.items:
            by_key[item.kind, item.key][side].append(item)
    for old, new in by_key.values():
        if len(old) == len(new) == 1:
            a, b = old[0], new[0]
            if a != b:
                yield Change(page, describe(a, b), a, b)
            continue
        # Duplicate UUIDs occur on real boards. Cancel exact matches, but don't
        # invent a move between two unrelated pads sharing an ID.
        for item in old:
            if item in new:
                new.remove(item)
            else:
                yield Change(page, describe(item, None), item, None)
        for item in new:
            yield Change(page, describe(None, item), None, item)


def follows_parent(change, parent):
    """Omit a constituent's duplicate row, never an independent electrical edit."""
    a, b = change.before, change.after
    old, new = parent.before, parent.after
    if not old or not new:
        return bool(a) == bool(old) and bool(b) == bool(new)
    if not a or not b or a.net != b.net or a.pin != b.pin or a.layers != b.layers:
        return False
    if (a.ref, b.ref) != (old.ref, new.ref):
        return False
    if a.text != b.text and (a.text, b.text) not in (
        (old.ref, new.ref),
        (old.text, new.text),
    ):
        return False
    if a.kind == "text" and a.text != b.text:
        return True
    x, y = center(old)
    u, v = center(new)
    shift = (u - x, v - y)
    if shift == (0, 0):
        return a.ref != b.ref and replace(a, ref=b.ref) == b

    def translated(start, end):
        return all(abs(q - p - d) < 1e-6 for p, q, d in zip(start, end, shift))

    return (
        translated(a.bounds[:2], b.bounds[:2])
        and translated(a.bounds[2:], b.bounds[2:])
        and len(a.paths) == len(b.paths)
        and all(
            len(path) == len(other)
            and all(translated(p, q) for p, q in zip(path, other))
            for path, other in zip(a.paths, b.paths)
        )
    )


def visible_changes(delta):
    # KiCad assigns fresh UUIDs on each read for some implicit fields. Suppress
    # add/remove pairs only when *all* extracted properties except the ID match.
    def key(item):
        return item.kind, item.ref, item.pin, tuple(item.bounds)

    additions = defaultdict(list)
    for index, change in enumerate(delta):
        if change.before is None:
            additions[key(change.after)].append(index)
    hidden = set()
    for index, change in enumerate(delta):
        if change.after is not None:
            continue
        group = additions.get(key(change.before), ())
        for other in group:
            added = delta[other].after
            if replace(change.before, uid=added.uid) == added:
                hidden.update((index, other))
                group.remove(other)
                break
    return [change for i, change in enumerate(delta) if i not in hidden]


def jump_targets(delta, before, after):
    """Keep raw changes for rendering. Group child rows only for unique refs."""
    delta = visible_changes(delta)
    if not delta:
        return
    parents = {}
    for side, drawing in (("before", before), ("after", after)):
        counts = Counter(o.ref for o in drawing.items if o.kind == "footprint")
        for change in delta:
            item = getattr(change, side)
            if item and item.kind == "footprint" and item.ref and counts[item.ref] == 1:
                parents[side, item.ref] = change
    rows = []
    pads = defaultdict(list)
    for change in delta:
        item = change.after or change.before
        if item.ref and item.kind in ("pad", "graphic", "text"):
            parent = parents.get(("after" if change.after else "before", item.ref))
            if parent and follows_parent(change, parent):
                if item.kind == "pad" and (not parent.before or not parent.after):
                    pads[bool(change.after), item.ref].append(item)
                continue
        rows.append(change)

    counts = Counter(change.title for change in rows)
    for change in rows:
        item = change.after or change.before
        if item.kind == "footprint":
            children = pads[bool(change.after), item.ref]
            if len(children) == 1 and children[0].net:
                change = replace(
                    change, title=f"{change.title}　{children[0].net} パッド"
                )
        if counts[change.title] > 1:
            x, y = center(item)
            change = replace(change, title=f"{change.title}　({x:.2f}, {y:.2f}) mm")
        yield change
