"""Attach the exported netlist to selectable sheet geometry."""

from collections import defaultdict
import math
from kicad_review.kireview_sch import (
    child,
    children,
    nums,
    parse_sexpr,
    label_box,
    field_box,
)
from .items import Item, box


def xy(node):
    return tuple(nums(node, 2))


def pin_positions(symbol, lib):
    at = child(symbol, "at")
    x, y = xy(at)
    rot = math.radians(float(at[3]) if len(at) > 3 else 0)
    c, s = round(math.cos(rot)), round(math.sin(rot))
    mirror = (child(symbol, "mirror") or [None, None])[1]
    unit = (child(symbol, "unit") or [None, "1"])[1]
    style = (child(symbol, "convert") or [None, "1"])[1]
    for sub in children(lib, "symbol"):
        fields = sub[1].rsplit("_", 2)
        if (
            len(fields) != 3
            or fields[1] not in ("0", unit)
            or fields[2] not in ("0", style)
        ):
            continue
        for pin in children(sub, "pin"):
            u, v = xy(child(pin, "at"))
            dx, dy = u * c - v * s, -u * s - v * c
            px = x - dx if mirror == "y" else x + dx
            py = y - dy if mirror == "x" else y + dy
            yield child(pin, "number")[1], (round(px, 6), round(py, 6))


def sheet_items(src, parts, netlist, sheet_name):
    refs = {uid: ref for ref in parts for uid in netlist["comps"][ref]["uuids"]}
    items = [
        Item(
            netlist["comps"][ref]["uuids"][0]
            if netlist["comps"][ref]["uuids"]
            else ref,
            "symbol",
            bounds,
            ref=ref,
            text=netlist["comps"][ref]["fields"].get("Value", ""),
        )
        for ref, bounds in parts.items()
    ]
    if not src.is_file():
        return items
    root = parse_sexpr(src.read_text())[0]
    libs = {lib[1]: lib for lib in children(child(root, "lib_symbols") or [], "symbol")}
    names = defaultdict(set)
    labels = defaultdict(set)
    label_items = defaultdict(list)
    wires = defaultdict(list)
    for node in root[1:]:
        if not isinstance(node, list) or not node:
            continue
        uid = child(node, "uuid")
        if not uid:
            continue
        uid = uid[1]
        kind = node[0]
        at = child(node, "at")
        if kind == "symbol":
            ref = refs.get(uid)
            lib = libs.get((child(node, "lib_id") or [None, None])[1])
            if ref and lib and at:
                for number, point in pin_positions(node, lib):
                    net = netlist["pin_net"].get((ref, number))
                    if net:
                        names[point].add(net)
        elif kind in ("wire", "bus", "polyline", "rectangle"):
            if kind == "rectangle":
                a, b = xy(child(node, "start")), xy(child(node, "end"))
                points = [a, (a[0], b[1]), b, (b[0], a[1]), a]
            else:
                points = [xy(p) for p in children(child(node, "pts") or [], "xy")]
            if len(points) < 2:
                continue
            xs, ys = zip(*points)
            bounds = (min(xs), min(ys), max(xs), max(ys))
            item = Item(
                uid,
                "wire" if kind in ("wire", "bus") else "graphic",
                bounds,
                paths=[points],
                width=0.15,
            )
            items.append(item)
            if kind == "wire":
                for pt in points:
                    wires[pt].append(item)
        elif kind in ("label", "global_label", "hierarchical_label") and at:
            item = Item(uid, "label", label_box(node[1], at, 1.27), text=node[1])
            items.append(item)
            label_items[xy(at)].append(item)
            candidate = node[1] if kind == "global_label" else sheet_name + node[1]
            if candidate in netlist["nets"]:
                labels[xy(at)].add(candidate)
        elif kind == "text" and at:
            bounds = field_box(["property", "Text", *node[1:]])
            if bounds:
                items.append(Item(uid, "text", bounds, text=node[1]))
        elif kind == "circle":
            x, y = xy(child(node, "center"))
            r = float(child(node, "radius")[1])
            pts = [
                (x + r * math.cos(i * math.pi / 32), y + r * math.sin(i * math.pi / 32))
                for i in range(65)
            ]
            items.append(
                Item(
                    uid,
                    "graphic",
                    box((x - r, y - r), (x + r, y + r)),
                    paths=[pts],
                    width=0.15,
                )
            )

    # Only join shared wire endpoints. Never infer a connection from crossing lines.
    for start in list(wires):
        if start not in wires:
            continue
        pending = [start]
        group = []
        nets = set()
        local_names = set()
        while pending:
            pt = pending.pop()
            nets.update(names.get(pt, ()))
            local_names.update(labels.get(pt, ()))
            group.extend(label_items.pop(pt, ()))
            for wire in wires.pop(pt, []):
                group.append(wire)
                pending.extend(wire.paths[0])
        if not nets:
            nets = local_names
        if len(nets) == 1:
            for item in group:
                item.net = next(iter(nets))
    for pt, group in label_items.items():
        nets = names.get(pt) or labels.get(pt, set())
        if len(nets) == 1:
            for item in group:
                item.net = next(iter(nets))
    return items
