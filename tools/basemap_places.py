#!/usr/bin/env python3
"""Island and park labels for the OpenStreetMap base map (tools/build_basemap.sh).

Reads the full Protomaps extract and writes two GeoJSONL files of label points:
  <stem>_islands.geojsonl  named place=island points from the earth layer
  <stem>_parks.geojsonl    named park, nature_reserve and national_park POIs

Park drawing rule (property draw=1), so the chart stays readable:
  a park is drawn when it is a national park, or Protomaps min_zoom is 12 or
  lower (about 5,000 m2 and larger), or the label point is within 250 m of
  mapped water (waterfront). Smaller inland parks stay in the file with draw=0
  so search can still find them. The app honors min_zoom, so smaller drawn
  parks appear only when zoomed in.

OSM land, shoreline and water fills are not kept: the NOAA chart paints those.

    python3 tools/basemap_places.py Ncds_04_basemap_full.pmtiles 14 out/Ncds_04
"""
import json
import math
import subprocess
import sys

WATER_M = 250.0
PARK_KINDS = {"park", "nature_reserve", "national_park"}
# ~0.01 deg is about 1.1 km north-south; used to bucket water for the 250 m test
CELL = 0.01


def decode(path, maxzoom, layers, zoom=None):
    """Features from tippecanoe-decode. zoom None reads every zoom."""
    cmd = ["tippecanoe-decode", path]
    if zoom is not None:
        cmd[1:1] = ["-Z", str(zoom), "-z", str(zoom)]
    else:
        cmd[1:1] = ["-Z", "0", "-z", str(maxzoom)]
    for layer in layers:
        cmd.extend(["-l", layer])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    layer = None
    assert proc.stdout is not None
    for line in proc.stdout:
        s = line.strip().lstrip(",").strip().rstrip(",")
        if s.startswith('{ "type": "FeatureCollection", "properties": { "layer"'):
            try:
                layer = json.loads(s + "]}")["properties"]["layer"]
            except Exception:
                layer = s.split('"layer": "', 1)[1].split('"', 1)[0]
            continue
        if not s.startswith('{ "type": "Feature"'):
            continue
        try:
            feat = json.loads(s)
        except ValueError:
            continue
        yield layer, feat
    proc.wait()
    if proc.returncode:
        raise SystemExit(f"tippecanoe-decode failed ({proc.returncode})")


def first_point(geom):
    c = geom.get("coordinates")
    while isinstance(c, list) and c and isinstance(c[0], list):
        c = c[len(c) // 2]
    if isinstance(c, list) and len(c) >= 2 and all(isinstance(x, (int, float)) for x in c[:2]):
        return float(c[0]), float(c[1])
    return None


def meters(lat1, lon1, lat2, lon2):
    kx = math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot((lat2 - lat1) * 111320.0, (lon2 - lon1) * 111320.0 * kx)


def rings_of(geom):
    t = geom.get("type")
    c = geom.get("coordinates") or []
    if t == "Polygon":
        return c
    if t == "MultiPolygon":
        out = []
        for poly in c:
            out.extend(poly)
        return out
    return []


def point_in_ring(lon, lat, ring):
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and (lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-15) + xi):
            inside = not inside
        j = i
    return inside


class WaterIndex:
    """Water polygons bucketed by CELL so a park only tests nearby water."""

    def __init__(self):
        self.cells = {}

    def add(self, geom):
        rings = rings_of(geom)
        if not rings:
            return
        xs, ys = [], []
        for ring in rings:
            for p in ring:
                if len(p) >= 2:
                    xs.append(p[0])
                    ys.append(p[1])
        if not xs:
            return
        pad = WATER_M / 111320.0 + CELL
        x0 = int(math.floor((min(xs) - pad) / CELL))
        x1 = int(math.floor((max(xs) + pad) / CELL))
        y0 = int(math.floor((min(ys) - pad) / CELL))
        y1 = int(math.floor((max(ys) + pad) / CELL))
        item = rings
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                self.cells.setdefault((x, y), []).append(item)

    def near(self, lon, lat, limit_m=WATER_M):
        key = (int(math.floor(lon / CELL)), int(math.floor(lat / CELL)))
        seen = set()
        for rings in self.cells.get(key, []):
            ident = id(rings)
            if ident in seen:
                continue
            seen.add(ident)
            if rings and point_in_ring(lon, lat, rings[0]):
                return True
            for ring in rings:
                for i in range(1, len(ring)):
                    x1, y1 = ring[i - 1][0], ring[i - 1][1]
                    x2, y2 = ring[i][0], ring[i][1]
                    if dist_to_segment_m(lat, lon, y1, x1, y2, x2) <= limit_m:
                        return True
        return False


def dist_to_segment_m(lat, lon, lat1, lon1, lat2, lon2):
    # Local meters around the park point
    kx = math.cos(math.radians(lat)) * 111320.0
    ky = 111320.0
    px, py = 0.0, 0.0
    ax, ay = (lon1 - lon) * kx, (lat1 - lat) * ky
    bx, by = (lon2 - lon) * kx, (lat2 - lat) * ky
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= 1e-6:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / len2))
    return math.hypot(ax + t * dx, ay + t * dy)


def draw_park(kind, min_zoom, waterfront):
    """Whether a named park POI is drawn. Search keeps every named park."""
    if kind == "national_park":
        return True
    if min_zoom is not None and min_zoom <= 12:
        return True
    return bool(waterfront)


def feature(lon, lat, props):
    return {
        "type": "Feature",
        "properties": props,
        "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
    }


def main():
    if len(sys.argv) != 4:
        raise SystemExit("usage: basemap_places.py <full.pmtiles> <maxzoom> <stem>")
    src, maxzoom, stem = sys.argv[1], int(sys.argv[2]), sys.argv[3]

    water = WaterIndex()
    # z12 water is enough for a 250 m test and far smaller than z14
    water_zoom = min(12, maxzoom)
    n_water = 0
    for layer, feat in decode(src, maxzoom, ["water"], zoom=water_zoom):
        if layer != "water":
            continue
        water.add(feat.get("geometry") or {})
        n_water += 1

    islands = {}
    parks = {}
    for layer, feat in decode(src, maxzoom, ["earth", "pois"], zoom=maxzoom):
        props = feat.get("properties") or {}
        name = (props.get("name") or "").strip()
        if not name:
            continue
        pt = first_point(feat.get("geometry") or {})
        if pt is None:
            continue
        lon, lat = pt
        if layer == "earth" and props.get("kind") == "island":
            key = (name, round(lat, 2), round(lon, 2))
            mz = props.get("min_zoom")
            row = {"name": name, "kind": "island"}
            if isinstance(mz, (int, float)):
                row["min_zoom"] = int(mz)
            islands.setdefault(key, (lon, lat, row))
        elif layer == "pois" and props.get("kind") in PARK_KINDS:
            kind = props["kind"]
            key = (name, kind, round(lat, 3), round(lon, 3))
            mz = props.get("min_zoom")
            min_zoom = int(mz) if isinstance(mz, (int, float)) else None
            waterfront = water.near(lon, lat)
            row = {
                "name": name,
                "kind": kind,
                "draw": 1 if draw_park(kind, min_zoom, waterfront) else 0,
            }
            if min_zoom is not None:
                row["min_zoom"] = min_zoom
            parks.setdefault(key, (lon, lat, row))

    with open(stem + "_islands.geojsonl", "w", encoding="utf-8") as out:
        for lon, lat, props in islands.values():
            out.write(json.dumps(feature(lon, lat, props), ensure_ascii=False) + "\n")
    drawn = 0
    with open(stem + "_parks.geojsonl", "w", encoding="utf-8") as out:
        for lon, lat, props in parks.values():
            if props["draw"]:
                drawn += 1
            out.write(json.dumps(feature(lon, lat, props), ensure_ascii=False) + "\n")
    print(
        f"places: {len(islands)} islands, {len(parks)} parks ({drawn} drawn, "
        f"{len(parks) - drawn} search only), {n_water} water polygons at z{water_zoom}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
