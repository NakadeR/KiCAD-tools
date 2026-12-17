"""Selectable geometry in drawing coordinates (mm)."""

from dataclasses import dataclass, field
from itertools import pairwise

import cairo

KINDS = {
    "footprint": "フットプリント",
    "symbol": "シンボル",
    "track": "配線",
    "wire": "ワイヤ・バス",
    "pad": "パッド",
    "via": "ビア",
    "zone": "ゾーン",
    "graphic": "図形",
    "text": "テキスト",
    "label": "ラベル",
}
PRIORITY = {
    "pad": 0,
    "via": 0,
    "label": 1,
    "text": 1,
    "track": 2,
    "wire": 2,
    "symbol": 3,
    "footprint": 3,
    "graphic": 4,
    "zone": 5,
}


def box(start, end):
    x, y = start
    u, v = end
    return min(x, u), min(y, v), max(x, u), max(y, v)


def intersects(a, b):
    return a[0] <= b[2] and a[1] <= b[3] and a[2] >= b[0] and a[3] >= b[1]


def crosses(p, q, rect):
    """Clip a segment to a rectangle along both axes."""
    low, high = 0, 1
    for i in (0, 1):
        d = q[i] - p[i]
        if not d:
            if not rect[i] <= p[i] <= rect[i + 2]:
                return False
            continue
        a, b = (rect[i] - p[i]) / d, (rect[i + 2] - p[i]) / d
        low, high = max(low, min(a, b)), min(high, max(a, b))
        if low > high:
            return False
    return True


def trace(cr, paths, closed=True):
    for path in paths:
        if not path:
            continue
        cr.move_to(*path[0])
        for pt in path[1:]:
            cr.line_to(*pt)
        if closed:
            cr.close_path()


@dataclass
class Item:
    uid: str
    kind: str
    bounds: list
    layers: list = field(default_factory=list)
    ref: str = ""
    net: str = ""
    pin: str = ""
    text: str = ""
    paths: list = field(default_factory=list)
    fills: list = field(default_factory=list)
    width: float = 0
    anchor: list | None = None
    angle: float = 0

    @property
    def key(self):
        return (self.uid, self.layers[0] if self.kind == "zone" else "")

    @property
    def title(self):
        name = self.ref + ("." + self.pin if self.pin else "")
        return " ".join(filter(None, [KINDS[self.kind], name, self.text, self.net]))

    def context(self):
        return {
            k: v for k, v in vars(self).items() if k not in ("paths", "fills") and v
        }

    def visible(self, view):
        if self.layers and view.focus_layer:
            return view.focus_layer in self.layers
        return not self.layers or any(layer not in view.hidden for layer in self.layers)

    def outline(self, cr):
        if self.paths:
            trace(cr, self.paths, closed=not self.width)
        else:
            x, y, r, b = self.bounds
            cr.rectangle(x, y, r - x, b - y)

    def touches(self, rect, fill):
        if not self.paths:
            return True
        x, y, r, b = rect
        radius = self.width / 2
        expanded = (x - radius, y - radius, r + radius, b + radius)
        polygons = (self.fills if fill else []) if self.kind == "zone" else self.paths
        edges = polygons or self.paths
        for path in edges:
            if not path:
                continue
            if any(crosses(p, q, expanded) for p, q in pairwise(path)):
                return True
            if not self.width and crosses(path[-1], path[0], expanded):
                return True
        if self.width:
            return False
        if not polygons:
            return False
        cr = cairo.Context(cairo.RecordingSurface(cairo.CONTENT_ALPHA, None))
        cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
        trace(cr, polygons)
        return cr.in_fill((x + r) / 2, (y + b) / 2)


def select(items, view, start, end=None, *, tolerance_px=3):
    click = end is None
    if click:
        x, y = start
        tol = tolerance_px / max(view.scale, 0.05)
        rect = (x - tol, y - tol, x + tol, y + tol)
    else:
        rect = box(start, end)
    found = []
    for obj in items:
        if (
            obj.kind in view.excluded
            or not intersects(rect, obj.bounds)
            or not obj.visible(view)
        ):
            continue
        if not click and start[0] <= end[0]:
            a, b, c, d = obj.bounds
            if not (a >= rect[0] and b >= rect[1] and c <= rect[2] and d <= rect[3]):
                continue
        elif not click and not obj.touches(rect, view.fills):
            continue
        found.append(obj)
    if click:

        def rank(item):
            a, b, c, d = item.bounds
            return PRIORITY[item.kind], (c - a) * (d - b)

        for obj in sorted(found, key=rank):
            if obj.touches(rect, view.fills):
                return [obj]
        return []
    return found
