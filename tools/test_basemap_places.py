#!/usr/bin/env python3
"""Draw rule for park labels (tools/basemap_places.py)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from basemap_places import WATER_M, draw_park, dist_to_segment_m, point_in_ring


class DrawParkTest(unittest.TestCase):
    def test_national_park_is_drawn(self):
        self.assertTrue(draw_park("national_park", 15, False))

    def test_larger_park_is_drawn(self):
        # Protomaps min_zoom 12 is about 5,000 m2 and up
        self.assertTrue(draw_park("park", 12, False))
        self.assertTrue(draw_park("nature_reserve", 11, False))

    def test_small_inland_park_is_search_only(self):
        self.assertFalse(draw_park("park", 14, False))
        self.assertFalse(draw_park("nature_reserve", 13, False))

    def test_small_waterfront_park_is_drawn(self):
        self.assertTrue(draw_park("park", 14, True))

    def test_waterfront_distance(self):
        # A point 100 m north of a west-east shore is inside the 250 m rule
        d = dist_to_segment_m(39.2509, -76.40, 39.2500, -76.41, 39.2500, -76.39)
        self.assertLess(d, WATER_M)
        far = dist_to_segment_m(39.2600, -76.40, 39.2500, -76.41, 39.2500, -76.39)
        self.assertGreater(far, WATER_M)

    def test_point_in_ring(self):
        ring = [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]
        self.assertTrue(point_in_ring(0.5, 0.5, ring))
        self.assertFalse(point_in_ring(1.5, 0.5, ring))


if __name__ == "__main__":
    unittest.main()
