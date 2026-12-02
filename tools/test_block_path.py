"""Which regions the pack builder rasterizes in blocks.

Region 30's grid is 61440 x 11264 cells (692,060,160), just under the old
0.7e9 dense-build limit. The weekly run of 2026-11-28 lost the runner there
(run 46182300486). Region 14, the next smaller grid, finished on that run.

    python3 -m unittest tools/test_block_path.py
"""

import importlib.util
import json
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("build_route_pack", os.path.join(HERE, "build_route_pack.py"))
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)

# Chart boxes from region_bbox (band 4+ coverage plus 0.1 degree, rounded to
# 0.01 degree) on the ENC catalog fetched 2026-11-30. Grid rounds those out to tiles.
CHART_BOX = {
    "30": (165.67, 51.2, 179.62, 53.2),       # 61440 x 11264 = 692,060,160
    "14": (-97.9, 25.7, -92.46, 30.7),        # 24064 x 28160 = 677,642,240
    "20a": (-124.9, 39.05, -119.6, 44.7),     # 23296 x 31744 = 739,508,224
    "28b": (-162.05, 18.98, -154.94, 23.18),  # 31488 x 23808 = 749,666,304
}


def catalog_area(ncds):
    with open(os.path.join(HERE, "areas.json")) as f:
        areas = json.load(f)["areas"]
    return next(a for a in areas if a.get("ncds") == ncds)


class BlockPathTest(unittest.TestCase):
    def test_ncds_30_selects_the_block_path(self):
        grid = bp.Grid(*CHART_BOX["30"])
        self.assertEqual((grid.w, grid.h), (61440, 11264))
        self.assertEqual(grid.w * grid.h, 692_060_160)
        self.assertGreater(grid.w * grid.h, bp.BLOCK_CELLS)
        self.assertLess(bp.BLOCK_CELLS, 0.7e9)
        self.assertTrue(bp.region_uses_blocks(catalog_area("30"), grid))

    def test_region_14_stays_on_the_dense_path(self):
        # The next grid down finished on the run region 30 did not, so the limit
        # stays above it.
        grid = bp.Grid(*CHART_BOX["14"])
        self.assertEqual((grid.w, grid.h), (24064, 28160))
        self.assertLess(grid.w * grid.h, bp.BLOCK_CELLS)
        self.assertFalse(bp.region_uses_blocks(catalog_area("14"), grid))

    def test_regions_moved_at_0_7e9_still_use_blocks(self):
        for ncds in ("20a", "28b"):
            grid = bp.Grid(*CHART_BOX[ncds])
            self.assertGreater(grid.w * grid.h, 0.7e9, ncds)
            self.assertTrue(bp.region_uses_blocks(catalog_area(ncds), grid), ncds)

    def test_blocks_switch_does_not_cover_a_small_region_or_a_state_set(self):
        small = bp.Grid(-76.40, 39.00, -76.39, 39.01)
        self.assertLess(small.w * small.h, bp.BLOCK_CELLS)
        self.assertFalse(bp.region_uses_blocks(catalog_area("04"), small))
        self.assertTrue(bp.region_uses_blocks(catalog_area("04"), small, force=True))
        huge = bp.Grid.tiles(0, 0, 300, 300)
        self.assertGreater(huge.w * huge.h, bp.BLOCK_CELLS)
        legacy = {"id": "chesapeake", "states": ["MD"]}
        self.assertFalse(bp.region_uses_blocks(legacy, huge))
        self.assertFalse(bp.region_uses_blocks(legacy, huge, force=True))


if __name__ == "__main__":
    unittest.main()
