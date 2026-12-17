from queue import Queue
from unittest import TestCase
from unittest.mock import patch

import cairo

from review.drawing import Drawing, View
from review.items import Item
from review.render import Renderer, wire_labels


class RenderTest(TestCase):
    def setUp(self):
        self.surface = cairo.ImageSurface(cairo.FORMAT_RGB24, 200, 100)
        self.context = cairo.Context(self.surface)
        self.page = Drawing((0, 0, 20, 10), {}, {}, {}, True)
        self.view = View(show_nets=False)
        self.view.fit(self.page.bounds, 200, 100)
        self.marks = ([], [])
        self.renderer = Renderer(lambda: None)
        self.completed = Queue()
        callback = patch(
            "review.render.GLib.idle_add",
            side_effect=lambda *args: self.completed.put(args),
        )
        callback.start()
        self.addCleanup(callback.stop)
        self.addCleanup(self.renderer.close)
        self.renders = []
        self.page.paint = self.draw_marker

    def draw_marker(self, cr, view):
        self.renders.append((view.scale, view.hidden))
        cr.set_source_rgb(*self.page.background)
        cr.paint()
        if "F.Cu" not in view.hidden:
            cr.set_source_rgb(1, 0, 0)
            cr.rectangle(2, 2, 1, 1)
            cr.fill()

    def draw(self, exact=False):
        self.renderer.draw(
            self.context, self.page, self.view, 200, 100, 1, self.marks, exact
        )

    def deliver(self):
        callback, *args = self.completed.get(timeout=5)
        callback(*args)

    def pixel(self, x, y):
        offset = y * self.surface.get_stride() + x * 4
        return bytes(self.surface.get_data()[offset : offset + 4])

    def test_pan_translates_existing_raster_and_marks(self):
        self.marks = ([Item("via", "via", [2, 2, 3, 3])], [])
        self.draw()
        self.deliver()
        self.deliver()
        self.draw()
        bg = self.pixel(0, 0)
        mark = self.pixel(23, 22)
        self.assertNotEqual(mark, bg)
        for _ in range(40):
            self.view.x += 1
            self.draw()
        self.assertEqual(self.pixel(63, 22), mark)
        self.assertEqual(self.pixel(23, 22), bg)
        self.assertEqual(len(self.renders), 1)
        self.assertIsNone(self.renderer.base.pending)
        self.assertIsNone(self.renderer.marks.pending)

    def test_reject_old_layer_and_coalesce_scroll(self):
        self.draw()
        self.view.hidden.add("F.Cu")
        for _ in range(12):
            self.view.zoom(30, 30, 1.1)
            self.draw()
        self.deliver()
        self.assertIsNone(self.renderer.base.detail)
        self.assertEqual(self.renders, [(9.6, frozenset())])
        self.draw()
        self.deliver()
        self.draw()
        self.deliver()
        self.draw()
        self.assertEqual(len(self.renders), 3)
        self.assertEqual(self.renders[-1], (self.view.scale, {"F.Cu"}))
        self.assertEqual(self.pixel(28, 28), self.pixel(0, 0))
        self.assertIsNone(self.renderer.base.pending)

    def test_schematic_net_height_scales_with_sheet(self):
        page = Drawing(
            (0, 0, 20, 10),
            {},
            {},
            {},
            items=[Item("wire", "wire", [0, 0, 20, 0], net="TEST")],
        )

        def height(scale):
            image = cairo.ImageSurface(cairo.FORMAT_A8, 320, 100)
            cr = cairo.Context(image)
            cr.translate(160, 90)
            cr.scale(scale, scale)
            cr.translate(-10, 0)
            wire_labels(page, cr, (0, -5, 20, 5))
            data = image.get_data()
            stride = image.get_stride()
            rows = [y for y in range(100) if any(data[y * stride : (y + 1) * stride])]
            return max(rows) - min(rows) + 1

        self.assertAlmostEqual(height(10), 12.7, delta=2)
        self.assertAlmostEqual(height(20), 2 * height(10), delta=2)

    def test_focus_fades_other_zones_and_invalidates_cache(self):
        def zone(name, x):
            path = [(x, 2), (x + 5, 2), (x + 5, 7), (x, 7)]
            return Item(name, "zone", [x, 2, x + 5, 7], [name], fills=[path])

        self.page = Drawing(
            (0, 0, 20, 10), {}, {}, {}, True, [zone("F.Cu", 2), zone("B.Cu", 11)]
        )
        self.draw()
        self.deliver()
        self.draw()
        normal = self.pixel(50, 50)
        background = self.pixel(0, 0)
        self.view.focus_layer = "B.Cu"
        self.draw(exact=True)
        dim = self.pixel(50, 50)
        focused_background = self.pixel(0, 0)
        self.assertNotEqual(dim, focused_background)
        self.assertNotEqual(self.pixel(140, 50), focused_background)
        self.assertLess(
            sum(abs(a - b) for a, b in zip(dim, focused_background)),
            sum(abs(a - b) for a, b in zip(normal, background)),
        )
        self.view.hidden.add("F.Cu")
        self.draw(exact=True)
        self.assertEqual(self.pixel(50, 50), self.pixel(0, 0))

    def test_export_after_zoom_and_overscan_reuse(self):
        self.draw()
        self.deliver()
        self.view.zoom(25, 25, 4)
        self.draw(exact=True)
        self.assertEqual(self.renders[-1][0], self.view.scale)
        self.assertNotEqual(self.pixel(25, 25), self.pixel(0, 0))
        self.draw()
        self.deliver()
        self.view.x += 20
        self.draw()
        self.assertIsNone(self.renderer.base.pending)
        self.assertNotEqual(self.pixel(45, 25), self.pixel(0, 0))
        self.view.x += 44
        self.draw()
        self.assertIsNotNone(self.renderer.base.pending)
        self.deliver()
