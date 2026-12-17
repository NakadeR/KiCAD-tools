"""Pan cached drawing pixels on the UI thread. Rasterize SVGs on one worker."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import math

import cairo

from .gtk import GLib
from .drawing import View
from .comparison import difference
from .items import box, intersects


@dataclass
class Frame:
    view: View
    width: int
    height: int
    image: cairo.ImageSurface
    whole: bool

    def covers(self, view, width, height, inset=0):
        dx, dy = self.view.x - view.x, self.view.y - view.y
        x, y = self.width - width, self.height - height
        return self.view.scale == view.scale and (
            self.whole
            or (
                x * inset <= dx <= x * (1 - inset)
                and y * inset <= dy <= y * (1 - inset)
            )
        )

    def blit(self, cr, view):
        ratio = view.scale / self.view.scale
        cr.save()
        cr.translate(view.x - self.view.x * ratio, view.y - self.view.y * ratio)
        if ratio != 1:
            cr.scale(ratio, ratio)
        cr.set_source_surface(self.image)
        if ratio == 1:
            cr.get_source().set_filter(cairo.FILTER_NEAREST)
        cr.paint()
        cr.restore()


def raster(page, view, width, height, dpi, marks=None):
    x, y, w, h = page.bounds
    whole = (
        view.x + x * view.scale >= 0
        and view.y + y * view.scale >= 0
        and view.x + (x + w) * view.scale <= width
        and view.y + (y + h) * view.scale <= height
    )
    # Cap overscan at 10 million physical pixels per surface, even on HiDPI.
    if not whole:
        margin = max(
            0, min(0.4, (math.sqrt(10_000_000 / (width * height * dpi * dpi)) - 1) / 2)
        )
        dx, dy = int(width * margin), int(height * margin)
        width += 2 * dx
        height += 2 * dy
        view = replace(view, x=view.x + dx, y=view.y + dy)
    fmt = cairo.FORMAT_ARGB32 if marks else cairo.FORMAT_RGB24
    image = cairo.ImageSurface(fmt, width * dpi, height * dpi)
    image.set_device_scale(dpi, dpi)
    cr = cairo.Context(image)
    cr.translate(view.x, view.y)
    cr.scale(view.scale, view.scale)
    if marks:
        overlay(page, *marks, cr, view, width, height)
    elif page.comparison:
        difference(cr, view, *page.comparison)
    else:
        page.paint(cr, view)
    image.flush()
    return Frame(view, width, height, image, whole)


class RasterCache:
    def __init__(self, redraw):
        self.redraw = redraw
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.pending = None
        self.key = None
        self.detail = self.overview = None
        self.error = None

    def close(self):
        self.redraw = None
        self.worker.shutdown(wait=False, cancel_futures=True)

    def _ready(self, future, key):
        if not self.redraw:
            return
        self.pending = None
        if self.key == key:
            try:
                frame = future.result()
                if frame.whole:
                    self.overview = frame
                self.detail = frame
            except Exception as exc:
                self.error = str(exc) or type(exc).__name__
        # Re-evaluate the latest viewport. Never queue every intermediate position.
        self.redraw()

    def draw(self, cr, page, view, width, height, dpi, exact, marks=None, revision=0):
        hidden = frozenset(view.hidden)
        key = (
            id(page),
            width,
            height,
            dpi,
            hidden,
            view.fills,
            view.focus_layer,
            revision,
        )
        if key != self.key:
            self.key = key
            self.detail = self.overview = None
            self.error = None
        if self.error:
            raise RuntimeError(self.error)
        matched = next(
            (
                f
                for f in (self.detail, self.overview)
                if f and f.covers(view, width, height)
            ),
            None,
        )
        if exact and not matched:
            # Exports must never include scaled previews or obsolete layers.
            snapshot = replace(view, hidden=hidden)
            matched = self.worker.submit(
                raster, page, snapshot, width, height, dpi, marks
            ).result()
        if (
            not exact
            and not self.pending
            and (not matched or not matched.covers(view, width, height, 0.22))
        ):
            snapshot = replace(view, hidden=hidden)
            if not self.overview and not marks:
                snapshot.fit(page.bounds, width, height)
            self.pending = self.worker.submit(
                raster, page, snapshot, width, height, dpi, marks
            )
            self.pending.add_done_callback(lambda f: GLib.idle_add(self._ready, f, key))
        if matched:
            matched.blit(cr, view)
        elif marks:
            if self.detail:
                self.detail.blit(cr, view)
        else:
            if self.overview:
                self.overview.blit(cr, view)
            if self.detail and self.detail is not self.overview:
                self.detail.blit(cr, view)


class Renderer:
    def __init__(self, redraw):
        # Only the base worker touches librsvg. Both workers own their surfaces.
        self.base = RasterCache(redraw)
        self.marks = RasterCache(redraw)
        self.revision = 0

    def invalidate_overlay(self):
        self.revision += 1

    def close(self):
        self.base.close()
        self.marks.close()

    def draw(self, cr, page, view, width, height, dpi, marks, exact=False):
        cr.set_source_rgb(*page.background)
        cr.paint()
        self.base.draw(cr, page, view, width, height, dpi, exact)
        if view.show_nets or any(marks):
            self.marks.draw(
                cr, page, view, width, height, dpi, exact, marks, self.revision
            )


def overlay(page, highlighted, chosen, cr, v, width, height):
    bounds = box(v.mm(0, 0), v.mm(width, height))
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    for obj in highlighted:
        if not intersects(bounds, obj.bounds):
            continue
        obj.outline(cr)
        cr.set_source_rgba(
            *((1, 0.86, 0.12) if page.board else (0.9, 0.32, 0.04)), 0.88
        )
        cr.set_line_width(obj.width + 4 / v.scale)
        cr.stroke()
    for obj in chosen:
        if not intersects(bounds, obj.bounds):
            continue
        cr.set_source_rgba(0.1, 0.62, 0.98, 0.55 if obj.width else 1)
        obj.outline(cr)
        cr.set_line_width(2 / v.scale + obj.width)
        cr.stroke()
    if v.show_nets:
        if page.board:
            labels(page, cr, v, width, height)
        else:
            wire_labels(page, cr, bounds)


def wire_labels(page, cr, bounds):
    # Use the same millimetre transform as the sheet, including during zoom.
    cr.save()
    cr.select_font_face("Sans")
    opts = cr.get_font_options()
    opts.set_hint_metrics(cairo.HINT_METRICS_OFF)
    opts.set_hint_style(cairo.HINT_STYLE_NONE)
    cr.set_font_options(opts)
    cr.set_font_size(1)
    cr.set_font_size(1.27 / cr.text_extents("H").height)
    cr.set_source_rgb(0, 0.33, 0.36)
    occupied = set()
    for obj in page.items:
        if obj.kind != "wire" or not obj.net:
            continue
        x, y, r, b = obj.bounds
        vertical = b - y > r - x
        ext = cr.text_extents(obj.net)
        if max(r - x, b - y) < ext.width + 0.6:
            continue
        cx, cy = (x + r) / 2, (y + b) / 2
        half = ext.width / 2
        area = (
            (cx - 2.2, cy - half, cx, cy + half)
            if vertical
            else (cx - half, cy - 2.2, cx + half, cy)
        )
        cells = {
            (i, j)
            for i in range(math.floor(area[0]), math.ceil(area[2]))
            for j in range(math.floor(area[1]), math.ceil(area[3]))
        }
        if not occupied.isdisjoint(cells):
            continue
        occupied.update(cells)
        if not intersects(bounds, area):
            continue
        cr.save()
        cr.translate(cx, cy)
        if vertical:
            cr.rotate(-math.pi / 2)
        cr.move_to(-half - ext.x_bearing, -0.38)
        cr.show_text(obj.net)
        cr.restore()
    cr.restore()


def track_angle(start, end):
    dx, dy = end[0] - start[0], end[1] - start[1]
    return (math.atan2(dy, dx) + math.pi / 2) % math.pi - math.pi / 2


def labels(page, cr, v, width, height):
    bounds = box(v.mm(0, 0), v.mm(width, height))
    cr.save()
    cr.identity_matrix()
    cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    occupied = set()
    for obj in page.items:
        if (
            not obj.net
            or obj.kind not in ("track", "pad", "via")
            or not obj.visible(v)
            or not intersects(bounds, obj.bounds)
        ):
            continue
        x, y, r, b = obj.bounds
        cx, cy = (x + r) * v.scale / 2 + v.x, (y + b) * v.scale / 2 + v.y
        if not 0 <= cx <= width or not 0 <= cy <= height:
            continue
        angle = 0
        if obj.kind == "track":
            if not obj.width or not obj.paths or obj.width * v.scale < 3.5:
                continue
            start, end = obj.paths[0]
            angle = track_angle(start, end)
            length = (math.dist(start, end) - obj.width) * v.scale
            size = min(18, max(9.5, obj.width * v.scale * 0.84))
            lines = [obj.net]
        else:
            length, thickness = (r - x) * v.scale, (b - y) * v.scale
            if thickness > length * 1.45:
                length, thickness = thickness, length
                angle = -math.pi / 2
            if min(length, thickness) < 11:
                continue
            lines = [obj.pin, obj.net] if obj.pin and thickness > 19 else [obj.net]
            length *= 0.92
            size = min(20, thickness * 0.82 / len(lines))
        cr.set_font_size(12)
        text_width = max(cr.text_extents(line).width for line in lines)
        size = min(size, 12 * length / max(1, text_width))
        if size < 6.8:
            continue
        cr.set_font_size(size)
        w, h = text_width * size / 12, size * len(lines)
        cos, sin = abs(math.cos(angle)), abs(math.sin(angle))
        dx, dy = (w * cos + h * sin) / 2, (h * cos + w * sin) / 2
        cells = {
            (i, j)
            for i in range(int((cx - dx) // 5), int((cx + dx) // 5) + 1)
            for j in range(int((cy - dy) // 5), int((cy + dy) // 5) + 1)
        }
        if not occupied.isdisjoint(cells):
            continue
        occupied.update(cells)
        cr.save()
        cr.translate(cx, cy)
        cr.rotate(angle)
        for i, line in enumerate(lines):
            ext = cr.text_extents(line)
            cr.move_to(
                -ext.width / 2 - ext.x_bearing,
                (i - (len(lines) - 1) / 2) * size - ext.height / 2 - ext.y_bearing,
            )
            cr.text_path(line)
        cr.set_source_rgba(1, 1, 1, 0.64)
        cr.set_line_width(max(1, size * 0.11))
        cr.stroke_preserve()
        cr.set_source_rgb(0.05, 0.06, 0.1)
        cr.fill()
        cr.restore()
    cr.restore()
