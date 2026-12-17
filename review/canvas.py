"""Shared navigation, selection and freehand annotation for GTK 3."""

import io
import json
import math
from pathlib import Path
import cairo

from .gtk import Gtk, Gdk

from .drawing import View
from .render import Renderer
from .items import box, select


def center_on_zoom():
    try:
        settings = json.loads(
            (Path.home() / ".config/kicad/10.0/kicad_common.json").read_text()
        )
        return settings["input"]["center_on_zoom"]
    except (OSError, KeyError, ValueError, TypeError):
        return True


def scroll_steps(event):
    if event.direction == Gdk.ScrollDirection.SMOOTH:
        return event.delta_x, event.delta_y
    return {
        Gdk.ScrollDirection.UP: (0, -1),
        Gdk.ScrollDirection.DOWN: (0, 1),
        Gdk.ScrollDirection.LEFT: (-1, 0),
        Gdk.ScrollDirection.RIGHT: (1, 0),
    }.get(event.direction, (0, 0))


class Canvas(Gtk.DrawingArea):
    def __init__(self, notify, open_page):
        super().__init__()
        self.notify = notify
        self.open_page = open_page
        self.views = {}
        self.view = None
        self.page = None
        self.markers = ()
        self.renderer = Renderer(self.queue_draw)
        self.connect("destroy", lambda *_: self.renderer.close())
        self.selected = []
        self.chosen = []
        self.highlighted = []
        self.drag = None
        self.center = center_on_zoom()
        self.set_can_focus(True)
        self.set_has_tooltip(True)
        self.connect("query-tooltip", self.tooltip)
        self.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
            | Gdk.EventMask.FOCUS_CHANGE_MASK
        )
        self.size = None
        self.connect("size-allocate", self.resize)
        self.connect("draw", self.paint)
        self.connect("button-press-event", self.press)
        self.connect("button-release-event", self.release)
        self.connect("motion-notify-event", self.move)
        self.connect("scroll-event", self.scroll)
        self.connect("key-press-event", self.key)
        self.connect("focus-out-event", lambda *_: self.cancel())
        self.connect("grab-broken-event", lambda *_: self.cancel())

    def resize(self, widget, rect):
        if self.size:
            w, h = self.size
            for view in self.views.values():
                if view.framed:
                    view.fit(view.framed, rect.width, rect.height)
                elif view.scale:
                    view.x += (rect.width - w) / 2
                    view.y += (rect.height - h) / 2
        self.size = rect.width, rect.height

    def show_page(self, name, page):
        # A background publish can refresh the same sheet mid-stroke.
        if name not in self.views or self.views[name] is not self.view:
            self.cancel()
        self.markers = ()
        self.page = page
        self.renderer.base.key = None
        if name not in self.views:
            self.views[name] = View(hidden=page.initial_hidden())
        self.view = self.views[name]
        if not self.view.region and not self.view.selection and not self.view.net:
            self.view.selection = {
                o.key
                for o in page.items
                if o.kind in ("footprint", "symbol") and o.ref in self.selected
            }
        self.refresh_selection()

    def refresh_selection(self):
        v = self.view
        if v.region:
            self.chosen = select(self.page.items, v, *v.region)
            v.selection = {o.key for o in self.chosen}
        else:
            self.chosen = [
                o
                for o in self.page.items
                if o.key in v.selection and o.visible(v) and o.kind not in v.excluded
            ]
        self.selected = list(dict.fromkeys(o.ref for o in self.chosen if o.ref))
        self.highlighted = (
            [o for o in self.page.items if o.net == v.net and o.visible(v)]
            if v.net
            else []
        )
        self.renderer.invalidate_overlay()
        self.notify()
        self.queue_draw()

    def show_points(self, points, mark):
        xs, ys = zip(*points)
        margin = 4 if self.page.board else 12
        bounds = (
            min(xs) - margin,
            min(ys) - margin,
            max(xs) - min(xs) + 2 * margin,
            max(ys) - min(ys) + 2 * margin,
        )
        self.view.fit(bounds, self.get_allocated_width(), self.get_allocated_height())
        self.markers = points if mark else ()
        self.grab_focus()
        self.queue_draw()

    def clear_selection(self):
        self.markers = ()
        self.view.net = ""
        self.view.selection.clear()
        self.view.region = None
        self.refresh_selection()

    def tooltip(self, widget, x, y, keyboard, tooltip):
        if not self.page or self.drag or keyboard or not self.view.scale:
            return False
        point = self.view.mm(x, y)
        child = self.page.child_at(*point)
        if child:
            tooltip.set_text(f"ダブルクリックで開く　{child}")
            return True
        found = select(self.page.items, self.view, point)
        if not found:
            return False
        obj = found[0]
        lines = [obj.title]
        if obj.layers:
            lines.append(" / ".join(obj.layers))
        if obj.kind in ("symbol", "footprint"):
            lines.extend(
                f"{pin}　{net}"
                for pin, net in list(self.page.nets.get(obj.ref, {}).items())[:16]
            )
        tooltip.set_text(chr(10).join(lines))
        return True

    def fit(self, *_):
        if self.page:
            self.view.fit(
                self.page.bounds,
                self.get_allocated_width(),
                self.get_allocated_height(),
            )
            self.queue_draw()

    def paint(self, widget, cr, exact=False):
        if not self.page:
            return
        v = self.view
        if not v.scale:
            self.fit()
        width, height = self.get_allocated_width(), self.get_allocated_height()
        try:
            self.renderer.draw(
                cr,
                self.page,
                v,
                width,
                height,
                self.get_scale_factor(),
                (self.highlighted, self.chosen),
                exact,
            )
        except RuntimeError as exc:
            if exact:
                raise
            cr.set_source_rgb(0.95, 0.3, 0.15)
            cr.move_to(12, 28)
            cr.show_text(f"描画エラー　{exc}")
            return
        cr.save()
        cr.translate(v.x, v.y)
        cr.scale(v.scale, v.scale)
        for x, y in self.markers:
            cr.arc(x, y, 13 / v.scale, 0, math.tau)
            cr.set_line_width(5 / v.scale)
            cr.set_source_rgb(1, 1, 1)
            cr.stroke_preserve()
            cr.set_source_rgb(0.92, 0.1, 0.18)
            cr.set_line_width(3 / v.scale)
            cr.stroke()
        if v.region:
            self.draw_box(cr, *v.region)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_source_rgb(*((1, 0.82, 0.23) if self.page.board else (0.82, 0.18, 0.53)))
        cr.set_line_width(3 / v.scale)
        strokes = v.strokes
        if self.drag and self.drag["moved"]:
            pts = self.drag["points"]
            if self.drag["kind"] == "draw":
                strokes = [*strokes, pts]
            elif self.drag["kind"] == "box":
                self.draw_box(cr, pts[0], pts[-1])
        for points in strokes:
            cr.move_to(*points[0])
            for p in points[1:]:
                cr.line_to(*p)
            cr.stroke()
        cr.restore()

    def draw_box(self, cr, start, end):
        x, y, r, b = box(start, end)
        color = (0.97, 0.68, 0.08) if start[0] <= end[0] else (0.1, 0.6, 1)
        cr.save()
        cr.rectangle(x, y, r - x, b - y)
        cr.set_source_rgba(*color, 0.1)
        cr.fill_preserve()
        cr.set_source_rgb(*color)
        cr.set_line_width(2 / self.view.scale)
        cr.set_dash([6 / self.view.scale, 3 / self.view.scale])
        cr.stroke()
        cr.restore()

    def png(self):
        image = cairo.ImageSurface(
            cairo.FORMAT_RGB24, self.get_allocated_width(), self.get_allocated_height()
        )
        self.paint(self, cairo.Context(image), exact=True)
        buffer = io.BytesIO()
        image.write_to_png(buffer)
        return buffer.getvalue()

    def press(self, widget, event):
        # GTK also sends a regular press just before the double-click.
        if (
            self.page
            and self.page.children
            and self.view.scale
            and event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS
            and event.button == 1
            and not event.state & Gdk.ModifierType.SHIFT_MASK
            and (
                not self.drag
                or (self.drag["kind"] == "draw" and not self.drag["moved"])
            )
        ):
            destination = self.page.child_at(*self.view.mm(event.x, event.y))
            if destination:
                self.drag = None
                self.open_page(destination)
                return True
        if (
            not self.page
            or self.drag
            or event.button not in (1, 2, 3)
            or event.type != Gdk.EventType.BUTTON_PRESS
        ):
            return
        self.grab_focus()
        if not self.view.scale:
            self.fit()
        kind = (
            "pan"
            if event.button != 1
            else ("box" if event.state & Gdk.ModifierType.SHIFT_MASK else "draw")
        )
        self.drag = dict(
            kind=kind,
            button=event.button,
            start=(event.x, event.y),
            offset=(self.view.x, self.view.y),
            points=[self.view.mm(event.x, event.y)],
            moved=False,
        )

    def move(self, widget, event):
        d = self.drag
        if not d:
            return
        dx, dy = event.x - d["start"][0], event.y - d["start"][1]
        if not d["moved"] and math.hypot(dx, dy) < 4:
            return
        d["moved"] = True
        if d["kind"] == "pan":
            self.view.framed = None
            self.view.x, self.view.y = d["offset"][0] + dx, d["offset"][1] + dy
        else:
            d["points"].append(self.view.mm(event.x, event.y))
        self.queue_draw()

    def release(self, widget, event):
        if not self.drag or event.button != self.drag["button"]:
            return
        self.move(widget, event)
        d, self.drag = self.drag, None
        start = d["points"][0]
        if d["kind"] == "pan":
            return
        if d["kind"] == "draw" and d["moved"]:
            self.view.strokes.append(d["points"])
            self.notify()
            self.queue_draw()
            return
        self.markers = ()
        self.view.net = ""
        if not d["moved"]:
            self.view.region = None
            hit = select(self.page.items, self.view, start)
            self.view.selection = {o.key for o in hit}
            if hit:
                self.view.net = hit[0].net
        else:
            self.view.region = (start, d["points"][-1])
        self.refresh_selection()

    def cancel(self):
        if self.drag:
            if self.drag["kind"] == "pan":
                self.view.x, self.view.y = self.drag["offset"]
            self.drag = None
            self.queue_draw()

    def undo(self, *_):
        if self.page and self.view.strokes:
            self.view.strokes.pop()
            self.queue_draw()
            self.notify()

    def clear_strokes(self):
        # The request already owns a deep copy of the strokes on every sheet.
        for view in self.views.values():
            view.strokes.clear()
        self.queue_draw()
        self.notify()

    def zoom(self, event, x, y, factor):
        center = None
        # Keep the drawing under the pointer when zooming out.
        if factor > 1 and self.center and "X11" in self.get_display().__gtype__.name:
            device = event.get_device()
            if event.type == Gdk.EventType.KEY_PRESS:
                device = self.get_display().get_default_seat().get_pointer()
            if device:
                center = (
                    self.get_allocated_width() // 2,
                    self.get_allocated_height() // 2,
                )
                _, ox, oy = self.get_window().get_origin()
                device.warp(self.get_screen(), ox + center[0], oy + center[1])
        self.view.zoom(x, y, factor, center)
        self.queue_draw()

    def scroll(self, widget, event):
        if not self.page or self.drag:
            return
        if not self.view.scale:
            self.fit()
        dx, dy = scroll_steps(event)
        if event.state & Gdk.ModifierType.CONTROL_MASK or abs(dx) > abs(dy):
            self.view.framed = None
            self.view.x -= 50 * (dx if abs(dx) > abs(dy) else dy)
        elif event.state & Gdk.ModifierType.SHIFT_MASK:
            self.view.framed = None
            self.view.y -= 50 * dy
        elif dy:
            self.zoom(event, event.x, event.y, 1.2 ** max(-4, min(4, -dy)))
        self.queue_draw()
        return True

    def key(self, widget, event):
        if not self.page:
            return False
        key = event.keyval
        if key == Gdk.KEY_Escape:
            if self.drag:
                self.cancel()
            else:
                self.clear_selection()
        elif self.drag:
            return False
        elif key == Gdk.KEY_Home:
            self.fit()
        elif key in (Gdk.KEY_F1, Gdk.KEY_F2):
            device = self.get_display().get_default_seat().get_pointer()
            _, x, y, _ = self.get_window().get_device_position(device)
            self.zoom(event, x, y, 1.2 if key == Gdk.KEY_F1 else 1 / 1.2)
        elif key == Gdk.KEY_z and event.state & Gdk.ModifierType.CONTROL_MASK:
            self.undo()
        else:
            return False
        return True
