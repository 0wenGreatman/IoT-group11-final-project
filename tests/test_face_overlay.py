"""Overlay drawing test: no camera, no models, no Raspberry Pi.

  python -m unittest tests/test_face_overlay.py      (from the repo root)

Needs numpy and OpenCV (already on the Pi; on a laptop: pip install opencv-python-headless).
"""

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pi"))

try:
    import cv2  # noqa: F401
    import numpy as np
except ModuleNotFoundError:  # pragma: no cover
    np = None

if np is not None:
    from face_overlay import FaceOverlay, draw_overlay, label_for
    from owner_face import FaceBox


@unittest.skipIf(np is None, "numpy / OpenCV not installed")
class DrawOverlayTest(unittest.TestCase):
    def frame(self):
        return np.full((480, 640, 3), 40, dtype=np.uint8)

    def test_no_faces(self):
        out = draw_overlay(self.frame(), [], 0.65, "overlay 4.8/s")
        self.assertEqual(out.shape, (480, 640, 3))

    def test_one_and_several_faces(self):
        boxes = [
            FaceBox(100, 120, 120, 140, 0.93, 0.82),  # owner
            FaceBox(380, 100, 110, 130, 0.88, 0.41),  # visitor
            FaceBox(250, 300, 90, 100, 0.85, None),   # not compared yet
        ]
        before = self.frame()
        out = draw_overlay(before.copy(), boxes, 0.65)
        self.assertEqual(out.shape, before.shape)
        self.assertTrue((out != before).any(), "nothing was drawn")

    def test_box_at_the_edge(self):
        out = draw_overlay(self.frame(), [FaceBox(-20, -10, 700, 500, 0.9, 0.7)], 0.65)
        self.assertEqual(out.shape, (480, 640, 3))

    def test_labels(self):
        self.assertTrue(label_for(FaceBox(0, 0, 1, 1, 0.9, 0.82), 0.65)[0].startswith("Owner 0.82"))
        self.assertTrue(label_for(FaceBox(0, 0, 1, 1, 0.9, 0.41), 0.65)[0].startswith("Visitor 0.41"))
        self.assertTrue(label_for(FaceBox(0, 0, 1, 1, 0.9, None), 0.65)[0].startswith("Face"))


class FakeModels:
    """Two faces, the left one is the owner."""

    def detect_rows(self, image, width):
        row = np.zeros(15, dtype=np.float32)
        a, b = row.copy(), row.copy()
        a[:4], a[14] = (100, 120, 120, 140), 0.93
        b[:4], b[14] = (380, 100, 110, 130), 0.88
        return [a, b]

    def similarity(self, image, row, refs):
        return 0.82 if row[0] < 300 else 0.41


@unittest.skipIf(np is None, "numpy / OpenCV not installed")
class FaceOverlayThreadTest(unittest.TestCase):
    def test_detects_compares_and_pauses(self):
        overlay = FaceOverlay(FakeModels(), references=None, threshold=0.65, detect_hz=20, compare_hz=20)
        try:
            frame = np.zeros((480, 640, 3), dtype=np.uint8)
            deadline = time.time() + 3
            while time.time() < deadline and not overlay._boxes:
                overlay.submit(frame)
                time.sleep(0.05)
            sims = sorted(b.similarity for b in overlay._boxes)
            self.assertEqual(sims, [0.41, 0.82])
            drawn = overlay.draw(frame.copy())
            self.assertTrue(drawn.any())
            overlay.pause()
            overlay._frame = None
            overlay.submit(frame)  # ignored while paused
            self.assertIsNone(overlay._frame)
        finally:
            overlay.close()


if __name__ == "__main__":
    unittest.main()
