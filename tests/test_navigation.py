import unittest

from review.drawing import Drawing, View
from review.items import Item
from review.navigation import Target, counterparts, locate, search, targets


class NavigationTest(unittest.TestCase):
    def setUp(self):
        bounds = (0, 0, 100, 100)
        part = Item("fp", "footprint", [2, 2, 8, 8], ["F.Cu"], ref="R2")
        wire = Item("w", "wire", [10, 10, 30, 20], net="/DATA")
        board = Drawing(
            bounds,
            {},
            {"R2": part.bounds, "R20": []},
            {},
            True,
            [
                part,
                Item("pad", "pad", [3, 3, 4, 4], ["F.Cu"], ref="R2", net="/DATA"),
                Item("track", "track", [4, 3, 16, 6], ["F.Cu"], net="/DATA"),
                Item("back", "track", [40, 3, 80, 6], ["B.Cu"], net="/DATA"),
            ],
        )
        sheet = Drawing(bounds, {}, {"R2": [10, 10, 15, 20]}, {}, items=[wire])
        self.pages = {"pcb": board, "sheet": sheet}

    def test_search_rank_and_cross_probe(self):
        index = list(targets(self.pages))
        self.assertEqual(
            search(index, " r2 ", "sheet"),
            [
                Target("sheet", "ref", "R2"),
                Target("pcb", "ref", "R2"),
                Target("pcb", "ref", "R20"),
            ],
        )
        self.assertEqual(
            search(index, "dat", "pcb"),
            [Target("pcb", "net", "/DATA"), Target("sheet", "net", "/DATA")],
        )
        self.assertEqual(
            counterparts(self.pages, "pcb", ["R2"], "/DATA"),
            [Target("sheet", "ref", "R2"), Target("sheet", "net", "/DATA")],
        )
        self.assertEqual(
            counterparts(self.pages, "sheet", [], "/DATA"),
            [Target("pcb", "net", "/DATA")],
        )
        self.assertEqual(search(index, "", "pcb"), [])

    def test_jump_to_hidden_part_then_net(self):
        view = View(
            hidden={"F.Cu", "B.Cu"},
            excluded={"track", "footprint"},
            region=((0, 0), (2, 2)),
            strokes=[[(1, 1), (2, 2)]],
        )
        board = self.pages["pcb"]
        self.assertTrue(locate(board, view, Target("pcb", "ref", "R2"), 800, 600))
        self.assertEqual(view.mm(400, 300), (5, 5))
        self.assertIsNone(view.region)
        self.assertEqual(view.selection, {("fp", "")})
        self.assertEqual(view.hidden, {"B.Cu"})
        self.assertEqual(view.excluded, {"track"})
        self.assertTrue(locate(board, view, Target("pcb", "net", "/DATA"), 800, 600))
        self.assertEqual(view.net, "/DATA")
        self.assertFalse(view.selection)
        self.assertEqual(view.mm(400, 300), (9.5, 4.5))
        self.assertFalse(locate(board, view, Target("pcb", "ref", "U99"), 800, 600))
        self.assertEqual(len(view.strokes), 1)
