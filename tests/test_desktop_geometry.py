import unittest

from desktop_geometry import Rect
from desktop_tour import card_position


class DesktopGeometryTests(unittest.TestCase):
    def test_secondary_monitor_and_taskbar_are_respected(self):
        area = Rect(-1366, 117, 1366, 720)
        host = Rect(-1350, 130, 950, 670)
        target = Rect(-1250, 740, 500, 48)
        card = card_position(area, host, target, 400, 290, "below")
        self.assertTrue(area.contains(card))
        self.assertTrue(host.contains(card))
        self.assertLessEqual(card.bottom, target.y)

    def test_oversize_frame_fits_offset_work_area(self):
        area = Rect(200, -780, 1280, 740)
        fitted = area.fit(Rect(0, -100, 1400, 820))
        self.assertEqual(fitted, area)
        self.assertEqual(card_position(area, fitted, None, 400, 300, "right"),
                         Rect(640, -560, 400, 300))


if __name__ == "__main__":
    unittest.main()
