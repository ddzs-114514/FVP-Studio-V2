"""Unavailable registered games do not prevent the listener from starting."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fvp_studio.performance_install import _safe
from fvp_studio.gui_scene_export import SceneExporter, ExportError
from fvp_studio.gui_native_scene_export import NativeSceneExporter


class UnavailableSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='fvp-unavailable-source-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.output, self.copies = self.root/'exports', self.root/'copies'
        self.output.mkdir()
        self.copies.mkdir()

    def test_missing_unrelated_registration_does_not_block_exporters(self):
        missing = self.root/'offline-game'
        runtime = SimpleNamespace(sources={'offline':SimpleNamespace(root=missing)})
        for factory in (SceneExporter, NativeSceneExporter):
            with self.subTest(factory=factory.__name__):
                factory(runtime, self.output, test_parent=self.copies)
                self.assertFalse(missing.exists())

    def test_missing_registration_under_output_is_still_rejected(self):
        for destination in (self.output, self.copies):
            runtime = SimpleNamespace(sources={'offline':SimpleNamespace(root=destination/'missing-game')})
            for factory in (SceneExporter, NativeSceneExporter):
                with self.subTest(destination=destination, factory=factory.__name__):
                    with self.assertRaises((ValueError, ExportError)):
                        factory(runtime, self.output, test_parent=self.copies)

    def test_actual_reads_and_file_checks_still_require_existing_paths(self):
        missing = self.root/'missing-game'
        self.assertEqual(_safe(missing, allow_missing=True), missing)
        with self.assertRaises(ValueError):
            _safe(missing)
        with self.assertRaises(ValueError):
            _safe(missing/'game.exe', file=True, allow_missing=True)


if __name__ == '__main__':
    unittest.main()
