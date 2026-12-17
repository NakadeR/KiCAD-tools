"""Run under KiCad's Python on a project copy, without loading wx into GTK."""

import json
from pathlib import Path
import sys

import pcbnew as pcb


def mm(n):
    return round(n / 1_000_000, 6)


def point(p):
    return mm(p.x), mm(p.y)


def bounds(b):
    return mm(b.GetX()), mm(b.GetY()), mm(b.GetRight()), mm(b.GetBottom())


def contours(polygons):
    def points(chain):
        return [point(chain.CPoint(i)) for i in range(chain.PointCount())]

    lines = []
    for n in range(polygons.OutlineCount()):
        lines.append(points(polygons.COutline(n)))
        for hole in range(polygons.HoleCount(n)):
            lines.append(points(polygons.CHole(n, hole)))
    return lines


def extract(path):
    board = pcb.LoadBoard(str(path))
    enabled = board.GetEnabledLayers()
    names = {layer: pcb.LayerName(layer) for layer in enabled.Seq()}
    copper = list(enabled.CuStack())
    items = []

    def add(obj, kind, *, ref="", layers=None, **meta):
        if layers is None:
            layers = [obj.GetLayer()]
        layer_names = [names[i] for i in layers if i in names]
        if not layer_names:
            return
        bbox = (
            obj.GetBoundingBox(False, False)
            if kind == "footprint"
            else obj.GetBoundingBox()
        )
        items.append(
            dict(
                uid=obj.m_Uuid.AsString(),
                kind=kind,
                ref=ref,
                layers=layer_names,
                bounds=bounds(bbox),
                **meta,
            )
        )

    def polygon(obj, layer):
        poly = pcb.SHAPE_POLY_SET()
        obj.TransformShapeToPolygon(poly, layer, 0, 10000, pcb.ERROR_INSIDE)
        return contours(poly)

    def graphic(obj, ref=""):
        if isinstance(obj, pcb.PCB_TEXT):
            if obj.IsVisible() and obj.GetText():
                add(obj, "text", ref=ref, text=obj.GetShownText(True))
        elif isinstance(obj, pcb.PCB_SHAPE):
            add(obj, "graphic", ref=ref, paths=polygon(obj, obj.GetLayer()))
        else:
            add(obj, "graphic", ref=ref)

    for fp in board.GetFootprints():
        ref = fp.GetReference()
        side = "B." if fp.IsFlipped() else "F."
        add(
            fp,
            "footprint",
            ref=ref,
            text=fp.GetValue(),
            anchor=point(fp.GetPosition()),
            angle=fp.GetOrientationDegrees(),
            layers=[i for i, k in names.items() if k.startswith(side)],
        )
        for pad in fp.Pads():
            layers = [i for i in copper if pad.IsOnLayer(i)]
            if layers:
                add(
                    pad,
                    "pad",
                    ref=ref,
                    pin=pad.GetNumber(),
                    net=pad.GetNetname(),
                    layers=layers,
                    paths=polygon(pad, layers[0]),
                )
        for obj in fp.GraphicalItems():
            graphic(obj, ref)
        for obj in fp.GetFields():
            graphic(obj, ref)

    for track in board.GetTracks():
        net = track.GetNetname()
        if isinstance(track, pcb.PCB_VIA):
            add(
                track,
                "via",
                net=net,
                layers=[i for i in copper if track.IsOnLayer(i)],
                paths=polygon(track, track.TopLayer()),
            )
        elif isinstance(track, pcb.PCB_ARC):
            add(track, "track", net=net, paths=polygon(track, track.GetLayer()))
        else:
            add(
                track,
                "track",
                net=net,
                paths=[[point(track.GetStart()), point(track.GetEnd())]],
                width=mm(track.GetWidth()),
            )

    for obj in board.GetDrawings():
        graphic(obj)

    for zone in board.Zones():
        for layer in zone.GetLayerSet().Seq():
            if layer not in names:
                continue
            fills = []
            if zone.IsFilled() and not zone.GetIsRuleArea():
                poly = zone.GetFilledPolysList(layer)
                if poly:
                    fills = contours(poly)
            add(
                zone,
                "zone",
                net=zone.GetNetname(),
                layers=[layer],
                paths=contours(zone.Outline()),
                fills=fills,
            )

    edges = board.GetBoardEdgesBoundingBox()
    if edges.GetWidth() <= 0 or edges.GetHeight() <= 0:
        edges = board.ComputeBoundingBox()
    return dict(
        bounds=bounds(edges),
        items=items,
        copper=[names[i] for i in copper],
        layers={name: board.GetLayerName(i) for i, name in names.items()},
    )


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(extract(sys.argv[1]), ensure_ascii=False))
