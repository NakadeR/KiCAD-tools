"""KiCad export adapter. Keep all geometry in drawing millimetres."""

from dataclasses import dataclass, field
from pathlib import Path
import json
import cairo
import tempfile
from threading import Lock

from kicad_review import kireview_sch as sch, kireview_board as board

from .gtk import Rsvg
from .items import Item, trace, select
from .schematic import sheet_items


@dataclass
class Drawing:
    bounds: tuple
    shapes: dict
    parts: dict
    nets: dict
    board: bool = False

    items: list = field(default_factory=list)
    layers: dict = field(default_factory=dict)
    copper: list = field(default_factory=list)
    children: dict = field(default_factory=dict)
    parent: str | None = None
    comparison: tuple | None = None
    source_file: str | None = None

    def child_at(self, x, y):
        for name, (left, top, right, bottom) in self.children.items():
            if left <= x <= right and top <= y <= bottom:
                return name
        return None

    def initial_hidden(self):
        return (
            set(self.layers)
            - set(self.copper)
            - {"F.Silkscreen", "B.Silkscreen", "Edge.Cuts"}
        )

    @property
    def background(self):
        return (0.09, 0.11, 0.15) if self.board else (1, 1, 1)

    def paint(self, cr, view):
        cr.set_source_rgb(*self.background)
        cr.paint()
        rect = Rsvg.Rectangle()
        rect.x, rect.y, rect.width, rect.height = self.bounds
        if view.focus_layer:
            self.paint_layers(cr, rect, view, focused=False)
            # Fade the whole stack once so coincident layers stay subdued.
            cr.set_source_rgba(*self.background, 0.77)
            cr.paint()
        self.paint_layers(cr, rect, view, focused=True)

    def paint_layers(self, cr, rect, view, focused):
        def include(layer):
            if view.focus_layer:
                if focused:
                    return layer == view.focus_layer
                if layer == view.focus_layer:
                    return False
            return layer not in view.hidden

        if self.board:
            cr.save()
            cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
            for obj in self.items:
                if obj.kind != "zone" or not include(obj.layers[0]):
                    continue
                layer = obj.layers[0]
                color = {"F.Cu": (0.98, 0.34, 0.46), "B.Cu": (0.32, 0.78, 0.91)}.get(
                    layer, (0.65, 0.74, 0.39)
                )
                if view.fills and obj.fills:
                    trace(cr, obj.fills)
                    cr.set_source_rgba(
                        *color, 0.42 if layer in ("F.Cu", "B.Cu") else 0.18
                    )
                    cr.fill()
                else:
                    obj.outline(cr)
                    cr.set_line_width(1 / view.scale)
                    cr.set_source_rgba(*color, 0.85)
                    cr.stroke()
            cr.restore()
        for key, layer in self.shapes.items():
            if include(key):
                layer.render_document(cr, rect)


def load_board(path, root):
    # Keep SWIG in a separate process, and give the CLI canonical layer names.
    output = root / "items.json"
    script = Path(__file__).with_name("pcb_extract.py").resolve()
    board.run([board.kp.python(None), str(script), str(path), str(output)], str(root))
    data = json.loads(output.read_text())
    layers, copper = data["layers"], data["copper"]
    items = [Item(**item) for item in data["items"]]
    parts = {item.ref: item.bounds for item in items if item.kind == "footprint"}
    nets = {ref: {} for ref in parts}
    for item in items:
        if item.kind == "pad":
            nets[item.ref][item.pin] = item.net
    svg_dir = root / "svg"
    svg_dir.mkdir()
    # Plot a separate file without the zone copper. The saved polygons are
    # rendered underneath the tracks, and can be toggled without re-exporting.
    plot = svg_dir / path.name
    plot.write_text(board.strip_fills(path.read_text()))
    project = path.with_suffix(".kicad_pro")
    if project.exists():
        plot.with_suffix(".kicad_pro").write_bytes(project.read_bytes())
    board.run(
        [
            board.kp.cli(None),
            "pcb",
            "export",
            "svg",
            "--mode-multi",
            "--exclude-drawing-sheet",
            "--page-size-mode",
            "1",
            "--drill-shape-opt",
            "2",
            "-l",
            ",".join(layers),
            "-o",
            str(svg_dir),
            str(plot),
        ],
        str(root),
    )
    x, y, r, b = data["bounds"]
    bounds = (x - 2, y - 2, r - x + 4, b - y + 4)
    shapes = {}
    other = [k for k in layers if k not in copper]
    for key in [*reversed(copper), *other]:
        file = svg_dir / (path.stem + "-" + layers[key].replace(".", "_") + ".svg")
        if file.is_file():
            board.crop_svg(file, (x - 2, y - 2, r + 2, b + 2))
            shapes[key] = Rsvg.Handle.new_from_data(file.read_bytes())
    if not set(copper) <= shapes.keys():
        raise ValueError("銅箔層の SVG を読み込めませんでした")
    menu = {k: layers[k] for k in [*copper, *other] if k in shapes}
    return Drawing(bounds, shapes, parts, nets, True, items, menu, copper)


_schematic_lock = Lock()


def load(project):
    pages = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = root / "project"
        project.copy_to(work)
        path = project.main(".kicad_sch")
        if path:
            # The exporter stores its cache directory in a module global.
            with _schematic_lock:
                previous = sch.CACHE
                try:
                    sch.CACHE = str(root / "sch")
                    side = sch.prepare_side(str(work / path), None)
                finally:
                    sch.CACHE = previous
            for name, sheet in side["sheets"].items():
                svg = Path(side["info"]["dir"]) / "svg" / sheet["svg"]
                parts = {
                    ref: item["box"]
                    for ref, item in side["pos"].items()
                    if item["sheet"] == name
                }
                nets = {ref: {} for ref in parts}
                for (ref, pin), net in side["net"]["pin_net"].items():
                    if ref in nets:
                        nets[ref][pin] = net
                pages["回路図  " + name] = Drawing(
                    tuple(sheet["box"]),
                    {"sheet": Rsvg.Handle.new_from_data(svg.read_bytes())},
                    parts,
                    nets,
                    source_file=sheet["source"] or path.name,
                    children={
                        "回路図  " + link["path"]: link["box"]
                        for link in sheet["children"]
                        if link["path"] in side["sheets"]
                    },
                    items=sheet_items(
                        work / (sheet["source"] or path.name), parts, side["net"], name
                    ),
                )
            for name, page in pages.items():
                for destination in page.children:
                    pages[destination].parent = name
        path = project.main(".kicad_pcb")
        if path:
            pages["基板"] = load_board(work / path, root)
    return pages


def hit(parts, start, end=None):
    items = [Item(ref, "symbol", bounds, ref=ref) for ref, bounds in parts.items()]
    return [o.ref for o in select(items, View(), start, end, tolerance_px=0)]


@dataclass
class View:
    x: float = 0
    y: float = 0
    scale: float = 0
    strokes: list = field(default_factory=list)
    region: tuple | None = None
    selection: set = field(default_factory=set)
    hidden: set = field(default_factory=set)
    focus_layer: str | None = None
    excluded: set = field(default_factory=set)
    fills: bool = True
    show_nets: bool = True
    net: str = ""
    framed: tuple | None = None

    def snapshot(self, w, h):
        """Save the centre in drawing coordinates, independent of window size."""
        return {
            "center": self.mm(w / 2, h / 2) if self.scale else None,
            "scale": self.scale,
            "framed": self.framed,
            "strokes": self.strokes,
            "region": self.region,
            "selection": [] if self.region else sorted(self.selection),
            "hidden": sorted(self.hidden),
            "focus_layer": self.focus_layer,
            "excluded": sorted(self.excluded),
            "fills": self.fills,
            "show_nets": self.show_nets,
            "net": self.net,
        }

    @classmethod
    def restore(cls, data, w, h):
        view = cls(
            strokes=data["strokes"],
            region=data["region"],
            selection={tuple(key) for key in data["selection"]},
            hidden=set(data["hidden"]),
            focus_layer=data["focus_layer"],
            excluded=set(data["excluded"]),
            fills=data["fills"],
            show_nets=data["show_nets"],
            net=data["net"],
        )
        if data["framed"]:
            view.fit(tuple(data["framed"]), w, h)
        elif data["center"]:
            cx, cy = data["center"]
            view.scale = data["scale"]
            view.x = w / 2 - cx * view.scale
            view.y = h / 2 - cy * view.scale
        return view

    def fit(self, bounds, w, h):
        self.framed = bounds
        x, y, width, height = bounds
        self.scale = 0.96 * min(w / width, h / height)
        self.x = w / 2 - (x + width / 2) * self.scale
        self.y = h / 2 - (y + height / 2) * self.scale

    def mm(self, x, y):
        return (x - self.x) / self.scale, (y - self.y) / self.scale

    def zoom(self, x, y, factor, center=None):
        self.framed = None
        u, v = self.mm(x, y)
        self.scale = max(0.05, min(1200, self.scale * factor))
        cx, cy = center or (x, y)
        self.x = cx - u * self.scale
        self.y = cy - v * self.scale
