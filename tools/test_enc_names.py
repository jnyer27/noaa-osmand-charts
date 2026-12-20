#!/usr/bin/env python3
"""Geographic-name zoom for ENC labels (tools/build_enc_tiles.py)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from osgeo import ogr

import build_enc_tiles as tiles


def square(lat, lon, dlat, dlon):
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in ((lon, lat), (lon + dlon, lat), (lon + dlon, lat + dlat), (lon, lat + dlat), (lon, lat)):
        ring.AddPoint_2D(x, y)
    poly = ogr.Geometry(ogr.wkbPolygon)
    poly.AddGeometry(ring)
    return poly


class NameMinzoomTest(unittest.TestCase):
    def test_large_island_from_zoom_10(self):
        # About 4 km by 4 km, like a large bay island
        g = square(39.25, -76.38, 0.036, 0.046)
        self.assertEqual(10, tiles.name_minzoom(g, 39.25))

    def test_small_cove_from_zoom_13(self):
        g = square(39.25, -76.38, 0.002, 0.002)
        self.assertEqual(13, tiles.name_minzoom(g, 39.25))

    def test_point_landmark_from_zoom_12(self):
        p = ogr.Geometry(ogr.wkbPoint)
        p.AddPoint_2D(-76.40, 39.25)
        self.assertEqual(12, tiles.name_minzoom(p, 39.25))

    def test_label_point_inside_polygon(self):
        g = square(39.25, -76.38, 0.01, 0.01)
        p = tiles.label_point(g)
        self.assertTrue(g.Contains(p) or g.Distance(p) < 1e-9)

    def test_state_land_names_are_skipped(self):
        self.assertIn("Maryland", tiles.SKIP_LAND_NAMES)
        self.assertNotIn("Hart-Miller Island", tiles.SKIP_LAND_NAMES)
        self.assertNotIn("Kent Island", tiles.SKIP_LAND_NAMES)


if __name__ == "__main__":
    unittest.main()
