"""Exercise saved-file polling on disposable design copies."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from review import drawing, watch
from review.history import fingerprint
from review.project import Project


class WatchTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "demo.kicad_pcb"
        self.path.write_text("first")
        self.source = Project.read(self.path)
        self.known = watch.signature(self.source)
        self.pages = {"基板": drawing.Drawing((0, 0, 10, 10), {}, {}, {}, True)}
        self.load = self.enterContext(
            patch.object(drawing, "load", return_value=self.pages)
        )

    def sample(self, pending=None):
        return watch.observe(
            self.source, self.path, self.known, pending, {"基板": None}
        )

    def test_atomic_save_repeated_writes_and_new_settings(self):
        self.assertIsNone(self.sample().update)
        replacement = self.root / "saved"
        replacement.write_text("other")
        replacement.replace(self.path)
        pending = self.sample()
        self.assertTrue(pending.pending)
        self.path.with_suffix(".kicad_pro").write_text("{}")
        second = self.sample(pending.stamp)
        self.assertTrue(second.pending)
        self.load.assert_not_called()
        fresh, pages, key = self.sample(second.stamp).update
        self.assertIs(pages, self.pages)
        self.assertEqual(fresh.files[Path(self.path.name)], b"other")
        self.assertEqual(key, fingerprint(fresh))
        self.load.assert_called_once()

    def test_locks_and_no_content_change_do_not_trigger_reload(self):
        (self.root / "~demo.kicad_pcb.lck").touch()
        self.path.write_text("first")
        result = self.sample()
        self.assertEqual(result.locks, (Path(self.path.name),))
        self.assertFalse(result.pending)
        self.assertIsNone(result.update)
        self.load.assert_not_called()

    def test_transient_failure_and_save_during_export_never_install_stale_pages(self):
        self.path.rename(self.root / "saving")
        missing = self.sample()
        with self.assertRaises(ValueError):
            self.sample(missing.stamp)
        self.path.write_text("second")
        pending = self.sample(missing.stamp)
        self.assertTrue(pending.pending)

        def export(_):
            self.path.write_text("third")
            return self.pages

        self.load.side_effect = export
        with self.assertRaisesRegex(ValueError, "原本が更新"):
            self.sample(pending.stamp)
        self.load.side_effect = None
        retry = self.sample(pending.stamp)
        self.assertTrue(retry.pending)
        fresh, _, _ = self.sample(retry.stamp).update
        self.assertEqual(fresh.files[Path(self.path.name)], b"third")

    def test_child_sheet_save_and_replaced_sheet(self):
        path = self.path.with_suffix(".kicad_sch")
        path.write_text('(kicad_sch (sheet (property "Sheetfile" "sub.kicad_sch")))')
        sub = self.root / "sub.kicad_sch"
        sub.write_text("(kicad_sch)")
        self.source = Project.read(path)
        self.known = watch.signature(self.source)
        sub.write_text("(kicad_sch (version 1))")
        pending = self.sample()
        self.assertTrue(pending.pending)
        self.assertIsNotNone(self.sample(pending.stamp).update)
        with self.assertRaisesRegex(ValueError, "図面の構成"):
            watch.observe(
                self.source,
                path,
                self.known,
                pending.stamp,
                {"回路図  /sub/": sub.name},
            )
