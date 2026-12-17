"""Proposal links must identify the intended geometry in both versions."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from review.comparison import compare
from review.drawing import Drawing, View
from review.items import Item


def targets(before, after, page="基板"):
    def pages(items):
        return {page: Drawing((0, 0, 30, 30), {}, {}, {}, page == "基板", items)}

    return compare(pages(before), pages(after))[1]


class ChangeTargetTest(TestCase):
    def test_pad_and_footprint_form_one_link_but_trace_is_independent(self):
        tp = Item("tp", "footprint", [1, 2, 3, 4], ["F.Silkscreen", "F.Cu"], ref="TP1")
        pad = Item("p", "pad", tp.bounds, ["F.Cu"], ref="TP1", pin="1", net="GND")
        text = Item("t", "text", [2, 5, 3, 6], ["F.Silkscreen"], ref="TP1", text="TP1")
        wire = Item("w", "track", [2, 3, 7, 3], ["F.Cu"], net="GND", width=0.3)
        parts = [tp, pad, text, wire]
        point, trace = targets([], parts)
        self.assertTrue(point.title.startswith("＋ TP1"))
        self.assertIn("GND", point.title)
        self.assertEqual(point.points, ([1, 2], [3, 4]))
        self.assertIn("GND 配線", trace.title)
        self.assertIn("0.3 mm", trace.title)
        self.assertIn("F.Cu", trace.title)
        view = View(focus_layer="F.Silkscreen", hidden={"B.Cu", "F.Cu"})
        self.assertEqual(point.reveal(view), point.points)
        self.assertIsNone(view.focus_layer)
        self.assertEqual(view.hidden, {"B.Cu"})
        point, trace = targets(parts, [])
        self.assertTrue(point.title.startswith("− TP1"))
        self.assertTrue(trace.title.startswith("− GND 配線"))
        self.assertEqual(trace.reveal(view), ([2, 3], [7, 3]))

    def test_moved_pad_is_grouped_but_net_edit_keeps_its_own_link(self):
        fp = Item("fp", "footprint", [0, 0, 2, 2], ["F.Cu"], ref="R1")
        pad = Item("p", "pad", [1, 1, 2, 2], ["F.Cu"], ref="R1", net="VCC", pin="1")
        original = [fp, pad]
        moved = [replace(fp, bounds=[3, 4, 5, 6]), replace(pad, bounds=[4, 5, 5, 6])]
        (part,) = targets(original, moved)
        self.assertIn("移動", part.title)
        self.assertEqual(part.points, ([0, 0], [2, 2], [3, 4], [5, 6]))
        moved[1].net = "GND"
        _, net_edit = targets(original, moved)
        self.assertIn("R1.1", net_edit.title)
        self.assertIn("VCC → GND", net_edit.title)

    def test_renumber_does_not_list_each_pad_as_a_separate_rename(self):
        fp = Item("fp", "footprint", [0, 0, 2, 2], ["F.Cu"], ref="R1")
        pad = Item("p", "pad", [1, 1, 2, 2], ["F.Cu"], ref="R1", net="VCC", pin="1")
        original = [fp, pad]
        (part,) = targets(original, [replace(o, ref="R3") for o in original])
        self.assertIn("R1 → R3", part.title)

    def test_implicit_field_ids_do_not_look_like_extra_edits(self):
        text = Item("old", "text", [1, 2, 3, 4], ["F.Silkscreen"], ref="R1", text="R1")
        regenerated = replace(text, uid="new")
        self.assertEqual(targets([text], [regenerated]), [])
        self.assertEqual(len(targets([text, text], [regenerated])), 1)
        actual = replace(regenerated, text="R2")
        removed, added = targets([text], [actual])
        self.assertIs(removed.before, text)
        self.assertIs(added.after, actual)

    def test_layer_change_reveals_both_sides_without_losing_draft_or_filters(self):
        old = Item("t", "track", [1, 1, 4, 1], ["F.Cu"], net="GND", width=0.3)
        new = replace(old, layers=["B.Cu"], width=0.4)
        (change,) = targets([old], [new])
        self.assertIn("0.3 → 0.4 mm", change.title)
        self.assertIn("F.Cu → B.Cu", change.title)
        view = View(
            strokes=[[(1, 2)]],
            hidden={"F.Cu", "B.Cu", "F.Mask"},
            excluded={"track"},
            focus_layer="F.Cu",
            selection={("other", "")},
            region=((2, 3), (4, 5)),
            net="VCC",
        )
        expected = replace(deepcopy(view), focus_layer=None, hidden={"F.Mask"})
        self.assertEqual(change.reveal(view), change.points)
        self.assertEqual(view, expected)

    def test_sheet_link_and_display_name(self):
        old = Item("s", "symbol", [0, 1, 2, 3], ref="C2", text="10u")
        new = replace(old, text="22u")
        (change,) = targets([old], [new], "回路図  /Power/")
        self.assertEqual(change.page, "回路図  /Power/")
        self.assertIn("C2", change.title)
        self.assertIn("10u → 22u", change.title)
        self.assertEqual(change.reveal(View()), change.points)

    def test_repeated_ids_do_not_overwrite_or_invent_moves(self):
        item = Item("same", "via", [0, 0, 1, 1], ["F.Cu", "B.Cu"], net="GND")
        other = replace(item, bounds=[9, 9, 10, 10])
        self.assertEqual(targets([item, other], [other, item]), [])
        (removed,) = targets([item, other], [other])
        self.assertIs(removed.before, item)
        self.assertIsNone(removed.after)
        first, second = targets([], [item, other])
        self.assertNotEqual(first.title, second.title)
        view = View(focus_layer="B.Cu", hidden={"F.Cu"})
        first.reveal(view)
        self.assertEqual(view.focus_layer, "B.Cu")
        self.assertEqual(view.hidden, {"F.Cu"})

    def test_zone_fill_on_hidden_layer(self):
        old = Item("same", "zone", [0, 0, 10, 10], ["F.Cu"])
        back = replace(old, layers=["B.Cu"])
        filled = replace(back, fills=[[(1, 1), (1, 3), (4, 1)]])
        (change,) = targets([old, back], [filled, old])
        self.assertIn("塗りつぶし", change.title)
        view = View(hidden={"B.Cu"}, fills=False)
        change.reveal(view)
        self.assertTrue(view.fills)
        self.assertNotIn("B.Cu", view.hidden)
