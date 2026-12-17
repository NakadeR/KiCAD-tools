"""Project-wide component and net lookup, independent of GTK."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Target:
    page: str
    kind: str
    name: str

    @property
    def title(self):
        kind = "部品" if self.kind == "ref" else "ネット"
        return f"{kind} {self.name}　{self.page}"


def targets(pages):
    for page, drawing in pages.items():
        for ref in drawing.parts:
            yield Target(page, "ref", ref)
        for net in sorted({o.net for o in drawing.items if o.net}):
            yield Target(page, "net", net)


def search(index, query, current):
    term = query.strip().casefold()
    if not term:
        return []

    def rank(t):
        name = t.name.casefold()
        return (
            name != term,
            not name.startswith(term),
            t.page != current,
            len(name),
            name,
        )

    return sorted((t for t in index if term in t.name.casefold()), key=rank)


def counterparts(pages, current, refs, net):
    result = []
    for name, drawing in pages.items():
        if drawing.board == pages[current].board:
            continue
        for ref in refs:
            if ref in drawing.parts:
                result.append(Target(name, "ref", ref))
        if net and any(o.net == net for o in drawing.items):
            result.append(Target(name, "net", net))
    return result


def locate(page, view, target, width, height):
    """Resolve the target in the destination version and frame it with context."""
    if target.kind == "ref":
        objects = [
            o
            for o in page.items
            if o.ref == target.name and o.kind in ("footprint", "symbol")
        ]
    else:
        objects = [o for o in page.items if o.net == target.name]
    if not objects:
        return False
    if view.focus_layer and not any(o.visible(view) for o in objects):
        view.focus_layer = None
    # Reveal a hidden target with the minimum layer change.
    if not any(o.visible(view) for o in objects):
        view.hidden.discard(objects[0].layers[0])
    visible = [o for o in objects if o.visible(view)]
    view.region = None
    view.net = target.name if target.kind == "net" else ""
    view.selection = set() if view.net else {o.key for o in visible}
    if target.kind == "ref":
        view.excluded.discard(objects[0].kind)
    x = min(o.bounds[0] for o in visible)
    y = min(o.bounds[1] for o in visible)
    r = max(o.bounds[2] for o in visible)
    b = max(o.bounds[3] for o in visible)
    margin = max(5 if page.board else 12, 0.14 * max(r - x, b - y))
    view.fit(
        (x - margin, y - margin, r - x + 2 * margin, b - y + 2 * margin), width, height
    )
    return True
