from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import cairo

from review.canvas import Canvas
from review.drawing import Drawing, View
from review.gtk import Gdk
from review.items import Item, select
from review.schematic import sheet_items


class Viewer:
    """Run the drawing-area event handlers without opening a GTK display."""

    press = Canvas.press
    move = Canvas.move
    release = Canvas.release
    refresh_selection = Canvas.refresh_selection
    clear_selection = Canvas.clear_selection
    scroll = Canvas.scroll
    zoom = Canvas.zoom
    drag = None
    center = True

    def __init__(self, items):
        self.renderer = SimpleNamespace(invalidate_overlay=lambda: None)
        self.page = Drawing((0, 0, 10, 10), {}, {}, {}, items=items)
        self.view = View(scale=20)

    def queue_draw(self):
        pass

    notify = grab_focus = queue_draw


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.track = Item(
            "line",
            "track",
            [1, 1, 9, 9],
            ["F.Cu"],
            net="GND",
            paths=[[(1, 1), (9, 9)]],
            width=0.2,
        )
        self.part = Item("fp", "footprint", [4, 4, 6, 6], ["F.Cu"], ref="R1")
        self.canvas = Viewer([self.part, self.track])
        self.view = self.canvas.view

    def test_wheel_out(self):
        v = self.view
        anchor = v.mm(32, 120)
        for direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.SMOOTH):
            event = SimpleNamespace(
                direction=direction, x=32, y=120, state=0, delta_x=0, delta_y=0.45
            )
            for _ in range(4):
                scale = v.scale
                self.canvas.scroll(None, event)
                self.assertLess(v.scale, scale)
                for a, b in zip(anchor, v.mm(32, 120)):
                    self.assertAlmostEqual(a, b)

    def drag(self, start, end, shift):
        press = SimpleNamespace(
            button=1,
            x=start[0],
            y=start[1],
            state=Gdk.ModifierType.SHIFT_MASK if shift else 0,
            type=Gdk.EventType.BUTTON_PRESS,
        )
        release = SimpleNamespace(button=1, x=end[0], y=end[1], state=0)
        self.canvas.press(None, press)
        self.canvas.release(None, release)

    def test_double_click_opens_instance_after_second_press(self):
        page = self.canvas.page
        page.children = {"left": [0, 0, 4, 4], "right": [6, 0, 10, 4]}
        opened = []
        self.canvas.open_page = opened.append
        self.view.x, self.view.y = 35, -10
        press = SimpleNamespace(
            button=1, x=195, y=30, state=0, type=Gdk.EventType.BUTTON_PRESS
        )
        self.canvas.press(None, press)
        press.type = Gdk.EventType.DOUBLE_BUTTON_PRESS
        self.assertTrue(self.canvas.press(None, press))
        self.canvas.release(None, press)
        self.assertEqual(opened, ["right"])
        self.assertIsNone(self.canvas.drag)
        self.assertFalse(self.view.strokes)
        press.state = Gdk.ModifierType.SHIFT_MASK
        self.canvas.press(None, press)
        press.state = 0
        press.x = 135
        self.canvas.press(None, press)
        self.assertEqual(opened, ["right"])

    def test_focus_limits_selection_and_restores_hidden_state(self):
        back = Item("back", "track", [1, 1, 9, 9], ["B.Cu"])
        self.view.hidden.add("B.Cu")
        self.view.focus_layer = "B.Cu"
        items = [self.track, back]
        self.assertEqual(select(items, self.view, (5, 5)), [back])
        self.assertEqual(select(items, self.view, (0, 0), (10, 10)), [back])
        self.view.focus_layer = None
        self.assertEqual(select(items, self.view, (5, 5)), [self.track])

    def test_persistent_region(self):
        self.drag((0, 0), (12, 12), True)
        self.assertEqual(self.canvas.chosen, [])
        self.assertEqual(self.view.region, ((0, 0), (0.6, 0.6)))
        self.drag((0, 0), (200, 200), True)
        self.assertEqual(self.canvas.selected, ["R1"])
        self.view.excluded.add("footprint")
        self.canvas.refresh_selection()
        self.assertEqual(self.canvas.chosen, [self.track])
        self.drag((10, 10), (50, 50), False)
        self.assertEqual(len(self.view.strokes), 1)
        self.view.hidden.add("F.Cu")
        self.canvas.refresh_selection()
        self.assertEqual(self.canvas.chosen, [])
        self.assertEqual(self.view.region, ((0, 0), (10, 10)))
        self.canvas.clear_selection()
        self.assertIsNone(self.view.region)

    def test_click_highlights_visible_net_without_changing_selection(self):
        front = Item("other", "pad", [0, 0, 1, 1], ["F.Cu"], net="GND")
        back = Item("via", "via", [0, 0, 1, 1], ["B.Cu"], net="GND")
        self.canvas.page.items.extend([front, back])
        self.view.hidden.add("B.Cu")
        self.drag((100, 100), (100, 100), False)
        self.assertEqual(self.canvas.chosen, [self.track])
        self.assertEqual(self.canvas.highlighted, [self.track, front])
        self.canvas.clear_selection()
        self.assertFalse(self.canvas.highlighted)

    def test_hit_and_direction(self):
        items = self.canvas.page.items
        self.assertEqual(select(items, self.view, (5, 5)), [self.track])
        self.view.excluded.add("track")
        self.assertEqual(select(items, self.view, (5, 5)), [self.part])
        self.view.excluded.clear()
        self.assertFalse(select(items, self.view, (1, 8)))
        self.assertFalse(select(items, self.view, (1, 1), (3, 3)))
        self.assertEqual(select(items, self.view, (3, 3), (1, 1)), [self.track])
        self.assertFalse(select(items, self.view, (3, 9), (1, 7)))
        self.assertEqual(self.track.context()["net"], "GND")
        self.assertNotIn("paths", self.track.context())

    def test_fill_hole_and_hidden_layer(self):
        edge = [(1, 1), (9, 1), (9, 9), (1, 9)]
        hole = [(4, 4), (6, 4), (6, 6), (4, 6)]
        zone = Item(
            "zone", "zone", [1, 1, 9, 9], ["In1.Cu"], paths=[edge], fills=[edge, hole]
        )
        page = Drawing(
            (0, 0, 10, 10), {}, {}, {}, True, [zone], {"In1.Cu": "GND"}, ["In1.Cu"]
        )
        self.assertFalse(page.initial_hidden())
        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, 200, 200)
        cr = cairo.Context(surface)
        cr.scale(20, 20)

        def pixel(n):
            pos = n * surface.get_stride() + 4 * n
            return bytes(surface.get_data()[pos : pos + 4])

        page.paint(cr, self.view)
        background = pixel(100)
        self.assertNotEqual(pixel(50), background)
        self.assertFalse(select([zone], self.view, (5, 5)))
        self.assertEqual(select([zone], self.view, (3, 3)), [zone])
        self.view.fills = False
        page.paint(cr, self.view)
        self.assertEqual(pixel(50), background)
        self.assertFalse(select([zone], self.view, (3, 3)))
        self.assertEqual(select([zone], self.view, (1, 1)), [zone])
        self.view.hidden.add("In1.Cu")
        page.paint(cr, self.view)
        self.assertEqual(pixel(20), background)
        self.assertFalse(select([zone], self.view, (1, 1)))

    def test_wire_names_do_not_cross(self):
        netlist = {"comps": {}, "nets": {"/DATA": set(), "GND": set()}}
        with TemporaryDirectory() as directory:
            src = Path(directory) / "sheet.kicad_sch"
            src.write_text("""(kicad_sch
                (wire (pts (xy 0 1)(xy 2 1))(uuid h1))
                (wire (pts (xy 2 1)(xy 3 1))(uuid h2))
                (wire (pts (xy 1 0)(xy 1 2))(uuid v))
                (label "DATA" (at 0 1 0)(uuid l))
                (global_label "GND" (at 1 0 0)(uuid g)))""")
            items = sheet_items(src, {}, netlist, "/")
        self.assertEqual([o.net for o in items if o.kind == "label"], ["/DATA", "GND"])
        self.assertEqual(
            [o.net for o in items if o.kind == "wire"], ["/DATA", "/DATA", "GND"]
        )
