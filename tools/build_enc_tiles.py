#!/usr/bin/env python3
"""build_enc_tiles.py
Offline vector tiles of NOAA ENC charts for the in-app map.

  python3 tools/build_enc_tiles.py
  python3 tools/build_enc_tiles.py -b -76.48,39.27,-76.32,39.36 -o android/app/src/main/assets/middle_river.mbtiles
  python3 tools/build_enc_tiles.py -r 04 -o Ncds_04.mbtiles

With no -r and no -b, the box is Middle River, MD (the chart bundled in the app).
-r reads an NCDS region from tools/areas.json the same way tools/enc_to_osm.py does:
the part of the region rectangle that has approach and harbor charts, plus a margin
(build_route_pack.region_bbox). GDAL applies the update files, so Notice to Mariners
corrections are in. Each object is kept from the most detailed chart that covers it
(same rule as tools/enc_to_osm.py). One MBTiles file of Mapbox Vector Tiles.
Depths are whole feet, the way US charts print them (NOAA stores 6 ft as 1.8 m).

A region is far larger than the Middle River box, so each usage band stops at a zoom
that matches its chart scale (see BAND_MAXZOOM). Finer charts still go to zoom 15
(harbor) or 16 (berthing). Each feature carries that zoom as `z`. Inside the file's
zoom range MapLibre draws a missing tile as blank, it does not enlarge the parent, so
the app opens the file a second time per cap below the file's max zoom (11, 13, 15)
with that max zoom, and draws only the features of that cap from it past the cap
(ChartTiles.style). Writing every band to zoom 15 instead made the files five times
larger (948 MB to 5.1 GB for all regions), mostly open ocean.

Layers: depare, drgare, lndare, depcnt, coalne, fairwy, slcons, slcons_area, bridge,
bridge_area, soundg, buoy, beacon, lights, wreck, wreck_area, rock, rock_area, obstrn,
obstrn_line, obstrn_area, lndare_name, lndrgn, seaare.

Named land areas, land regions and sea areas (LNDARE, LNDRGN, SEAARE) are stored as
label points so islands, points and coves show on the chart. Large names appear from
zoom 11; smaller ones from zoom 13.

Not in this proof of concept: cardinal / safe-water / special-purpose marks, daymark
topmarks (the daybeacon itself is BCNLAT), light sectors, restricted areas, overhead
cables, recommended tracks, seabed areas, piles drawn as points. The app's planner is
unchanged and still uses the route packs.

The default box is Middle River, MD, from Sue Creek and Maryland Marina out to the bay
off Hart-Miller Island. Re-run when you want the bundled chart brought up to date, then
replace the file in android/app/src/main/assets/.
"""

import argparse
import importlib.util
import json
import math
import os
import sqlite3
import sys
import time

from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()
gdal.SetConfigOption("OGR_S57_OPTIONS",
                     "RETURN_PRIMITIVES=OFF,RETURN_LINKAGES=OFF,LNAM_REFS=OFF,"
                     "UPDATES=APPLY,SPLIT_MULTIPOINT=ON,ADD_SOUNDG_DEPTH=ON")

FT = 0.3048
# Maryland Marina (39.32371, -76.39998) sits inside this box.
DEFAULT_BBOX = (-76.48, 39.27, -76.32, 39.36)
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "..", "android", "app", "src", "main", "assets", "middle_river.mbtiles")

# What each zoom of the tile file bothers to store. The style shows the same cutoffs.
MINZOOM = {
    "depare": 8, "drgare": 8, "lndare": 8, "coalne": 8,
    "depcnt": 11, "fairwy": 12,
    "bridge": 12, "bridge_area": 12,
    "slcons": 13, "slcons_area": 13,
    # Marks from zoom 11 (about 2 nm across a phone screen), drawn smaller below 13
    "buoy": 11, "beacon": 11, "lights": 11,
    "soundg": 14, "wreck": 14, "wreck_area": 14, "rock": 14, "rock_area": 14,
    "obstrn": 14, "obstrn_line": 14, "obstrn_area": 14,
    # Geographic names: large islands and bays from 11, the rest from 13 (see name_minzoom)
    "lndare_name": 11, "lndrgn": 11, "seaare": 11,
}
POLY_LAYERS = {"depare", "drgare", "lndare", "slcons_area", "bridge_area", "wreck_area", "rock_area", "obstrn_area"}
LINE_LAYERS = {"depcnt", "coalne", "fairwy", "slcons", "bridge", "obstrn_line"}
POINT_LAYERS = {"soundg", "buoy", "beacon", "lights", "wreck", "rock", "obstrn",
                "lndare_name", "lndrgn", "seaare"}

# Highest zoom stored for each ENC usage band, for a whole region. Web-mercator scale
# near 39 N is about 1:1,800,000 at z8, 1:900,000 at z9, 1:230,000 at z11, 1:57,000 at
# z13, 1:14,000 at z15 and 1:7,000 at z16. That lines up with NOAA's reschemed scales
# (overview 1:3,500,000, general 1:700,000, coastal 1:180,000, approach 1:45,000,
# harbor 1:12,000, berthing 1:4,000). Legacy cells run a step larger in scale; the next
# finer band covers those, and the rest is overzoomed. Overview and general charts go
# on to zoom 11 with coastal ones, so the app needs one enlarged copy per cap (11, 13,
# 15), not five; past zoom 9 their tiles hold the same geometry, unsimplified. The
# Middle River box does not use this table: every layer there is stored through zoom
# 16, as before.
BAND_MAXZOOM = {1: 11, 2: 11, 3: 11, 4: 13, 5: 15, 6: 16}
# Above this, a same-depth group is written as separate polygons. UnionCascaded of a
# whole bay's depth areas is the step that runs out of memory; depare has no outline
# in the style, so the cell edges do not show.
MAX_UNION = 4000

SIDES = {"1": "port", "2": "starboard", "3": "pref_stbd", "4": "pref_port"}
LIGHT_COL = {"1": "W", "2": "Bk", "3": "R", "4": "G", "5": "Bu", "6": "Y", "7": "Gy",
             "8": "Br", "9": "Am", "10": "Vi", "11": "Or", "12": "Mg", "13": "Pk"}
OBS_CAT = {"1": "Snag", "2": "Well", "5": "Fish haven", "6": "Foul", "7": "Foul"}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_enc_to_osm():
    path = os.path.join(HERE, "enc_to_osm.py")
    spec = importlib.util.spec_from_file_location("enc_to_osm", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["enc_to_osm"] = mod
    spec.loader.exec_module(mod)
    return mod


def feet(m):
    """Whole feet, as the chart prints them. 1.8 m (NOAA's 6 ft) comes back as 6."""
    if m is None:
        return None
    f = float(m) / FT
    if abs(f) < 0.5:
        return 0
    return int(round(f))


def ascii_text(s, limit=48):
    if s is None:
        return None
    t = "".join(c if 32 <= ord(c) < 127 else " " for c in str(s))
    t = " ".join(t.split())
    return t[:limit] or None


def num(f, name, eto):
    v = eto.val(f, name)
    if v is None or isinstance(v, str):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def make_box(w, s, e, n):
    return ogr.CreateGeometryFromWkt(f"POLYGON(({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))")


def clean(geom):
    if geom is None or geom.IsEmpty():
        return None
    if not geom.IsValid():
        geom = geom.MakeValid()
    if geom is None or geom.IsEmpty():
        return None
    return geom


def explode(geom):
    if geom is None or geom.IsEmpty():
        return
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if gt in (ogr.wkbPoint, ogr.wkbLineString, ogr.wkbPolygon):
        yield geom
        return
    if gt in (ogr.wkbMultiPoint, ogr.wkbMultiLineString, ogr.wkbMultiPolygon, ogr.wkbGeometryCollection):
        for i in range(geom.GetGeometryCount()):
            yield from explode(geom.GetGeometryRef(i).Clone())


def clip_keep(geom, band, box, cov):
    geom = geom.Clone()
    geom.FlattenTo2D()
    if geom.IsEmpty() or not geom.Intersects(box):
        return None
    geom = clean(geom.Intersection(box))
    if geom is None:
        return None
    kept = cov.keep(geom, band)
    return clean(kept)


def point_z(geom):
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if gt == ogr.wkbPoint and geom.Is3D():
        return geom.GetZ()
    return None


def light_colour(f, eto):
    """First exhibited colour. S-57 COLOUR is a list (3 red, 4 green, 1 white, 6 yellow)."""
    cols = [LIGHT_COL[x] for x in eto.codes(f, "COLOUR") if x in LIGHT_COL]
    return cols[0] if cols else None


def light_label(f, eto):
    ch = [eto.LITCHR[x] for x in eto.codes(f, "LITCHR") if x in eto.LITCHR]
    cols = [LIGHT_COL[x] for x in eto.codes(f, "COLOUR") if x in LIGHT_COL]
    grp = eto.val(f, "SIGGRP")
    per = eto.val(f, "SIGPER")
    parts = []
    if ch:
        g = ""
        if grp and str(grp).strip("()"):
            g = str(grp).strip()
            if not g.startswith("("):
                g = f"({g})"
        parts.append(ch[0] + g)
    if cols:
        parts.append(cols[0])
    if per:
        parts.append(f"{float(per):g}s")
    name = ascii_text(eto.val(f, "OBJNAM"), 24)
    label = " ".join(parts)
    if name and label:
        return f"{name} {label}"[:48]
    return ascii_text(label or name)


def bridge_label(f, eto):
    name = ascii_text(eto.val(f, "OBJNAM"), 32)
    clr = feet(num(f, "VERCLR", eto))
    if clr is None:
        clr = feet(num(f, "VERCSA", eto))
    kind = [eto.CATBRG[x] for x in eto.codes(f, "CATBRG") if x in eto.CATBRG]
    bits = []
    if name:
        bits.append(name)
    if clr is not None:
        bits.append(f"{clr} ft")
    elif kind and kind[0] in ("opening", "swing", "lifting", "bascule", "draw", "transporter"):
        bits.append(kind[0])
    return " ".join(bits) or None


def side_of(f, eto):
    for c in eto.codes(f, "CATLAM"):
        if c in SIDES:
            return SIDES[c]
    return None


def depth_pair(f, eto):
    """Shoal and deep limits in feet. A missing deep limit means the shoal limit is the depth
    (a dredged channel charted as '10 ft', or the deepest depth area)."""
    d1 = feet(num(f, "DRVAL1", eto))
    if d1 is None:
        return None
    d2 = feet(num(f, "DRVAL2", eto))
    if d2 is None:
        d2 = d1
    if d2 < d1:
        d1, d2 = d2, d1
    return d1, d2


def hazard_label(kind, ft, cat):
    word = cat or kind
    if ft is None:
        return word
    return f"{word} {ft}"


class Collector:
    """Features grouped for the GeoPackage. zoom is None for the Middle River box
    (one layer, zooms 8-16). A region build stores an int zoom: the band cap, so
    coarser charts are not written into harbour tiles."""

    def __init__(self):
        self.polys = {}   # (layer, zoom) -> props tuple -> [geom]
        self.lines = {}
        self.points = []  # (layer, zoom, props, x, y)
        self.seen_pts = set()
        self.counts = {}
        # Named objects for the app's search: (name, kind, lat 3 dp, lon 3 dp) -> row
        self.search = {}

    def _bump(self, layer):
        self.counts[layer] = self.counts.get(layer, 0) + 1

    def add_poly(self, layer, props, geom, zoom):
        if geom.GetArea() < 1e-12:
            return
        key = tuple(sorted(props.items()))
        self.polys.setdefault((layer, zoom), {}).setdefault(key, []).append(geom)
        self._bump(layer)

    def add_line(self, layer, props, geom, zoom):
        if geom.Length() < 1e-7:
            return
        key = tuple(sorted(props.items()))
        self.lines.setdefault((layer, zoom), {}).setdefault(key, []).append(geom)
        self._bump(layer)

    def add_point(self, layer, props, geom, zoom):
        x, y = round(geom.GetX(), 6), round(geom.GetY(), 6)
        key = (layer, zoom, x, y, tuple(sorted(props.items())))
        if key in self.seen_pts:
            return
        self.seen_pts.add(key)
        self.points.append((layer, zoom, props, x, y))
        self._bump(layer)


def props_of(cls, feat, geom, eto, z=None):
    """(layer, props) for one exploded geometry, or None when this object is not drawn.
    z is a sounding's depth in meters, read before the geometry was flattened."""
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if cls == "DEPARE":
        d = depth_pair(feat, eto)
        if d is None or gt != ogr.wkbPolygon:
            return None
        return "depare", {"d1": d[0], "d2": d[1]}
    if cls == "DRGARE":
        d = depth_pair(feat, eto)
        if d is None or gt != ogr.wkbPolygon:
            return None
        p = {"d1": d[0], "d2": d[1]}
        name = ascii_text(eto.val(feat, "OBJNAM"))
        if name:
            p["name"] = name
        return "drgare", p
    if cls == "LNDARE":
        return ("lndare", {}) if gt == ogr.wkbPolygon else None
    if cls == "DEPCNT":
        ft = feet(num(feat, "VALDCO", eto))
        if ft is None or gt != ogr.wkbLineString:
            return None
        return "depcnt", {"ft": ft}
    if cls == "COALNE":
        return ("coalne", {}) if gt == ogr.wkbLineString else None
    if cls == "FAIRWY":
        if gt == ogr.wkbPolygon:
            ring = geom.GetGeometryRef(0)
            if ring is None:
                return None
            line = ogr.Geometry(ogr.wkbLineString)
            for x, y, *_ in (ring.GetPoints() or []):
                line.AddPoint_2D(x, y)
            geom = line  # boundary, so the fairway reads as a magenta edge
            gt = ogr.wkbLineString
        if gt != ogr.wkbLineString:
            return None
        p = {}
        name = ascii_text(eto.val(feat, "OBJNAM"))
        if name:
            p["name"] = name
        return "fairwy", p, geom
    if cls == "SLCONS":
        cat = [eto.CATSLC[x] for x in eto.codes(feat, "CATSLC") if x in eto.CATSLC]
        p = {"cat": cat[0]} if cat else {}
        if gt == ogr.wkbPolygon:
            return "slcons_area", p
        if gt == ogr.wkbLineString:
            return "slcons", p
        return None
    if cls == "BRIDGE":
        p = {}
        label = bridge_label(feat, eto)
        if label:
            p["label"] = label
        if gt == ogr.wkbPolygon:
            return "bridge_area", p
        if gt == ogr.wkbLineString:
            return "bridge", p
        return None
    if cls == "SOUNDG":
        depth_m = z if z is not None else num(feat, "DEPTH", eto)
        ft = feet(depth_m)
        if ft is None or gt != ogr.wkbPoint:
            return None
        return "soundg", {"ft": ft}
    if cls in ("BOYLAT", "BCNLAT"):
        if gt != ogr.wkbPoint:
            return None
        side = side_of(feat, eto)
        if side is None:
            return None
        p = {"side": side}
        name = ascii_text(eto.val(feat, "OBJNAM"), 24)
        if name:
            p["name"] = name
        return ("buoy" if cls == "BOYLAT" else "beacon"), p
    if cls == "LIGHTS":
        if gt != ogr.wkbPoint:
            return None
        p = {}
        label = light_label(feat, eto)
        if label:
            p["label"] = label
        # The dot uses this, not a single magenta. Lateral marks keep their own CATLAM colour.
        col = light_colour(feat, eto)
        if col:
            p["col"] = col
        return "lights", p
    if cls in ("WRECKS", "UWTROC", "OBSTRN"):
        ft = feet(num(feat, "VALSOU", eto))
        if cls == "WRECKS":
            kind, base = "Wk", "wreck"
        elif cls == "UWTROC":
            kind, base = "Rk", "rock"
        else:
            cat = [OBS_CAT[x] for x in eto.codes(feat, "CATOBS") if x in OBS_CAT]
            kind, base = "Obst", "obstrn"
            word = hazard_label(kind, ft, cat[0] if cat else None)
            p = {"label": word}
            if ft is not None:
                p["ft"] = ft
            if gt == ogr.wkbPoint:
                return base, p
            if gt == ogr.wkbLineString:
                return base + "_line", p
            if gt == ogr.wkbPolygon:
                return base + "_area", p
            return None
        p = {"label": hazard_label(kind, ft, None)}
        if ft is not None:
            p["ft"] = ft
        if gt == ogr.wkbPoint:
            return base, p
        if gt == ogr.wkbPolygon:
            return base + "_area", p
        return None
    return None


def gpkg_layer(layer, zoom):
    """Source layer name. Region builds suffix the zoom; the MVT target name stays `layer`."""
    if zoom is None:
        return layer
    return f"{layer}_z{zoom}"


def public_layer(name):
    head, sep, tail = name.rpartition("_z")
    if sep and tail.isdigit():
        return head
    return name


def emit(col, layer, props, geom, zoom):
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if layer in POLY_LAYERS and gt == ogr.wkbPolygon:
        col.add_poly(layer, props, geom, zoom)
    elif layer in LINE_LAYERS and gt == ogr.wkbLineString:
        col.add_line(layer, props, geom, zoom)
    elif layer in POINT_LAYERS and gt == ogr.wkbPoint:
        col.add_point(layer, props, geom, zoom)


# Chart objects the app's search lists, by S-57 class, with the word it shows
SEARCH_KINDS = {"BOYLAT": "buoy", "BCNLAT": "beacon", "LIGHTS": "light", "BRIDGE": "bridge",
                "DRGARE": "channel", "FAIRWY": "fairway", "WRECKS": "wreck",
                "LNDARE": "land", "LNDRGN": "landmark", "SEAARE": "sea"}
# Geographic names are added to search from the kept label points, not from every piece.

# Label layers for named land and water. Search uses SEARCH_KINDS; the chart draws these points.
GEO_LABELS = {"LNDARE": "lndare_name", "LNDRGN": "lndrgn", "SEAARE": "seaare"}
# Coarse charts name the mainland after the state. Those labels cover the whole landmass
# and hide the island and point names a boat needs.
SKIP_LAND_NAMES = {"Maryland", "Delaware", "Virginia", "New Jersey", "Pennsylvania",
                   "District of Columbia", "West Virginia", "New York"}


def add_search(col, cls, feat, geom, eto):
    """One search row per named object, once per ~100 m (the same object comes from
    several cells and bands). Lines and areas use their centroid."""
    kind = SEARCH_KINDS.get(cls)
    if kind is None or cls in GEO_LABELS:
        return
    name = ascii_text(eto.val(feat, "OBJNAM"), 64)
    if not name:
        return
    try:
        c = geom if ogr.GT_Flatten(geom.GetGeometryType()) == ogr.wkbPoint else geom.Centroid()
        lon, lat = c.GetX(), c.GetY()
    except Exception:
        return
    key = (name, kind, round(lat, 3), round(lon, 3))
    if key in col.search:
        return
    row = [name, kind, round(lat, 5), round(lon, 5)]
    if cls == "LIGHTS":
        label = light_label(feat, eto)
        if label:
            row.append(label)
    col.search[key] = row


def write_search(mbtiles, col):
    """The search rows go into the MBTiles metadata table as `search` (a JSON array)."""
    # A lateral mark's light is its own LIGHTS object at the same spot: its characteristic
    # goes on the mark's row ("Middle River Light 3", "Fl G 4s")
    lights = {}
    for layer, _zoom, props, x, y in col.points:
        if layer == "lights" and props.get("label"):
            lights.setdefault((round(y, 4), round(x, 4)), props["label"])
    # Channels, fairways and bridges come in pieces (reaches, quarters, spans): a row is
    # kept only when no kept row of the same name is within ~5 km
    rows, kept = [], {}
    for row in sorted(col.search.values()):
        name, kind, lat, lon = row[:4]
        if kind in ("channel", "fairway", "bridge", "land", "landmark", "sea"):
            near = kept.setdefault((name, kind), [])
            kx = math.cos(math.radians(lat))
            if any(math.hypot(lat - a, (lon - b) * kx) < 0.045 for a, b in near):
                continue
            near.append((lat, lon))
        if kind in ("buoy", "beacon") and len(row) == 4:
            label = lights.get((round(lat, 4), round(lon, 4)))
            if label:
                row = row + [label]
        rows.append(row)
    db = sqlite3.connect(mbtiles)
    try:
        db.execute("DELETE FROM metadata WHERE name = 'search'")
        db.execute("INSERT INTO metadata (name, value) VALUES ('search', ?)",
                   (json.dumps(rows, separators=(",", ":")),))
        db.commit()
    finally:
        db.close()
    log(f"search: {len(rows)} named chart objects")


def label_point(geom):
    """A point inside the geometry, for a name label."""
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if gt == ogr.wkbPoint:
        return geom
    if gt == ogr.wkbPolygon:
        try:
            p = geom.PointOnSurface()
            if p is not None and not p.IsEmpty():
                return p
        except RuntimeError:
            pass
    try:
        return geom.Centroid()
    except RuntimeError:
        return None


def area_m2(geom, lat):
    """Approximate area in square meters. OGR area is square degrees."""
    return geom.GetArea() * (111320.0 ** 2) * max(0.2, math.cos(math.radians(lat)))


def name_minzoom(geom, lat):
    """Zoom a geographic name appears from. Large islands and bays at 11, the rest at 13."""
    gt = ogr.GT_Flatten(geom.GetGeometryType())
    if gt == ogr.wkbPoint:
        return 12
    area = area_m2(geom, lat) if gt in (ogr.wkbPolygon, ogr.wkbMultiPolygon) else 0.0
    if area >= 2.0e6:
        return 10
    if area >= 4.0e5:
        return 11
    if area >= 8.0e4:
        return 12
    return 13


def add_geo_name(col, cls, feat, geom, eto, zoom):
    """One label point for a named LNDARE, LNDRGN or SEAARE."""
    layer = GEO_LABELS.get(cls)
    if layer is None:
        return
    name = ascii_text(eto.val(feat, "OBJNAM"), 48)
    if not name:
        return
    if cls == "LNDARE" and name in SKIP_LAND_NAMES:
        return
    if cls == "SEAARE" and name.endswith(" Ocean"):
        return
    pt = label_point(geom)
    if pt is None:
        return
    try:
        lon, lat = pt.GetX(), pt.GetY()
    except Exception:
        return
    mz = name_minzoom(geom, lat)
    # The same name from overlapping cells and pieces: keep one label. Large bays
    # and islands collapse over a wider gap than a small cove or point.
    gap = {10: 0.18, 11: 0.07, 12: 0.03}.get(mz, 0.02)
    kept = getattr(col, "geo_kept", None)
    if kept is None:
        col.geo_kept = []
        kept = col.geo_kept
    kx = math.cos(math.radians(lat))
    for other, ola, olo, olay in kept:
        if other == name and olay == layer and math.hypot(lat - ola, (lon - olo) * kx) < gap:
            return
    kept.append((name, lat, lon, layer))
    col.add_point(layer, {"name": name, "mz": mz}, pt, zoom)
    kind = SEARCH_KINDS[cls]
    skey = (name, kind, round(lat, 3), round(lon, 3))
    if skey not in col.search:
        col.search[skey] = [name, kind, round(lat, 5), round(lon, 5)]


def add_object(col, cls, feat, geom, eto, z=None, zoom=None):
    add_geo_name(col, cls, feat, geom, eto, zoom)
    got = props_of(cls, feat, geom, eto, z)
    if got is None:
        return
    add_search(col, cls, feat, geom, eto)
    if len(got) == 3:
        layer, props, geom = got
    else:
        layer, props = got
    emit(col, layer, props, geom, zoom)


def union_polys(geoms):
    if len(geoms) == 1:
        return geoms[0]
    multi = ogr.Geometry(ogr.wkbMultiPolygon)
    for g in geoms:
        gt = ogr.GT_Flatten(g.GetGeometryType())
        if gt == ogr.wkbPolygon:
            multi.AddGeometry(g)
        elif gt == ogr.wkbMultiPolygon:
            for i in range(g.GetGeometryCount()):
                multi.AddGeometry(g.GetGeometryRef(i))
    try:
        return multi.UnionCascaded()
    except RuntimeError as ex:
        log(f"union failed ({ex}); keeping {len(geoms)} polygons")
        return multi


def srs4326():
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def field_defs(layer):
    if layer in ("depare", "drgare"):
        fields = [("d1", ogr.OFTInteger), ("d2", ogr.OFTInteger)]
        if layer == "drgare":
            fields.append(("name", ogr.OFTString))
        return fields
    if layer == "depcnt" or layer == "soundg":
        return [("ft", ogr.OFTInteger)]
    if layer in ("buoy", "beacon"):
        return [("side", ogr.OFTString), ("name", ogr.OFTString)]
    if layer in ("bridge", "bridge_area"):
        return [("label", ogr.OFTString)]
    if layer == "lights":
        return [("label", ogr.OFTString), ("col", ogr.OFTString)]
    if layer in ("slcons", "slcons_area"):
        return [("cat", ogr.OFTString)]
    if layer == "fairwy":
        return [("name", ogr.OFTString)]
    if layer in ("wreck", "wreck_area", "rock", "rock_area", "obstrn", "obstrn_line", "obstrn_area"):
        return [("ft", ogr.OFTInteger), ("label", ogr.OFTString)]
    if layer in ("lndare_name", "lndrgn", "seaare"):
        return [("name", ogr.OFTString), ("mz", ogr.OFTInteger)]
    return []


def wkb_of(layer):
    if layer in POLY_LAYERS:
        return ogr.wkbMultiPolygon
    if layer in LINE_LAYERS:
        return ogr.wkbMultiLineString
    return ogr.wkbPoint


def merge_group(geoms):
    """One geometry for a same-property group. A very large group is left unmerged:
    UnionCascaded of a whole bay runs out of memory, and depth areas have no outline."""
    if len(geoms) == 1:
        return geoms[0]
    if len(geoms) > MAX_UNION:
        log(f"{len(geoms)} polygons left unmerged")
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        for g in geoms:
            gt = ogr.GT_Flatten(g.GetGeometryType())
            if gt == ogr.wkbPolygon:
                multi.AddGeometry(g)
            elif gt == ogr.wkbMultiPolygon:
                for i in range(g.GetGeometryCount()):
                    multi.AddGeometry(g.GetGeometryRef(i))
        return multi
    return union_polys(geoms)


def chop_geom(geom, step):
    """Split a geometry whose envelope is wider than `step` degrees.

    GDAL clips each feature into every tile its envelope touches. One coastline
    or depth area merged across a bay is clipped into tens of thousands of tiles
    at harbour zoom. Pieces about four tiles across avoid that.
    """
    minx, maxx, miny, maxy = geom.GetEnvelope()
    if maxx - minx <= step and maxy - miny <= step:
        return [geom]
    x0 = math.floor(minx / step) * step
    y0 = math.floor(miny / step) * step
    out = []
    x = x0
    while x < maxx - 1e-12:
        y = y0
        while y < maxy - 1e-12:
            box = make_box(x, y, x + step, y + step)
            try:
                if geom.Intersects(box):
                    part = clean(geom.Intersection(box))
                else:
                    part = None
            except RuntimeError:
                part = None
            if part is not None:
                out.extend(explode(part))
            y += step
        x += step
    return out or [geom]


def write_gpkg(col, path, region=False):
    drv = ogr.GetDriverByName("GPKG")
    if os.path.exists(path):
        drv.DeleteDataSource(path)
    ds = drv.CreateDataSource(path)
    srs = srs4326()
    layers = {}

    def layer_for(name):
        if name in layers:
            return layers[name]
        public = public_layer(name)
        ly = ds.CreateLayer(name, srs, wkb_of(public), options=["SPATIAL_INDEX=NO"])
        for fname, ftype in field_defs(public):
            ly.CreateField(ogr.FieldDefn(fname, ftype))
        if region:
            # The band cap: the app draws a feature from the copy of the file that stops at it
            ly.CreateField(ogr.FieldDefn("z", ogr.OFTInteger))
        layers[name] = ly
        return ly

    def write(name, geom, props):
        ly = layer_for(name)
        feat = ogr.Feature(ly.GetLayerDefn())
        feat.SetGeometry(geom)
        for k, v in props.items():
            if v is not None:
                feat.SetField(k, v)
        if region:
            _head, sep, tail = name.rpartition("_z")
            if sep and tail.isdigit():
                feat.SetField("z", int(tail))
        ly.CreateFeature(feat)

    merged = {}
    for (layer, zoom), groups in col.polys.items():
        for key, geoms in groups.items():
            g = clean(merge_group(geoms))
            if g is not None:
                merged[(layer, zoom, key)] = g

    def pieces(geom, zoom):
        if not region or zoom is None:
            return [geom]
        # Four tiles at this band's max zoom. Finer zooms overzoom these pieces.
        return chop_geom(geom, 4.0 * 360.0 / (1 << zoom))

    ds.StartTransaction()
    for (layer, zoom, key), geom in merged.items():
        props = dict(key)
        name = gpkg_layer(layer, zoom)
        for part in explode(geom):
            for piece in pieces(part, zoom):
                if ogr.GT_Flatten(piece.GetGeometryType()) == ogr.wkbPolygon and piece.GetArea() >= 1e-12:
                    write(name, piece, props)
    for (layer, zoom), groups in col.lines.items():
        name = gpkg_layer(layer, zoom)
        for key, geoms in groups.items():
            props = dict(key)
            if region:
                for g in geoms:
                    for piece in pieces(g, zoom):
                        if ogr.GT_Flatten(piece.GetGeometryType()) == ogr.wkbLineString and piece.Length() >= 1e-7:
                            write(name, piece, props)
                continue
            if len(geoms) == 1:
                write(name, geoms[0], props)
                continue
            multi = ogr.Geometry(ogr.wkbMultiLineString)
            for g in geoms:
                multi.AddGeometry(g)
            write(name, multi, props)
    for layer, zoom, props, x, y in col.points:
        pt = ogr.Geometry(ogr.wkbPoint)
        pt.AddPoint_2D(x, y)
        write(gpkg_layer(layer, zoom), pt, props)
    ds.CommitTransaction()
    names = [layers[n].GetName() for n in layers]
    counts = {n: layers[n].GetFeatureCount() for n in layers}
    ds = None
    return names, counts


def write_mbtiles(gpkg, out, layer_names, bounds, title, description, region):
    """Returns (conf path, file max zoom). Region layers map back to the same MVT
    names the Middle River chart uses (depare, soundg, lights, ...)."""
    w, s, e, n = bounds
    if region:
        # Layer settings sit at the root of the CONF. GDAL looks up the OGR layer
        # name there (not under a "layers" key) and writes target_name into the tile.
        # Several source layers (depare_z13, depare_z15) become one MVT layer.
        file_max = 8
        conf = {}
        for name in layer_names:
            public = public_layer(name)
            _head, sep, tail = name.rpartition("_z")
            z = int(tail) if sep and tail.isdigit() else 16
            file_max = max(file_max, z)
            # A band whose cap is below the style's minzoom (approach soundings stop
            # at 13, the style draws them from 14) is stored at its cap and overzoomed.
            conf[name] = {
                "target_name": public,
                "minzoom": min(MINZOOM.get(public, 8), z),
                "maxzoom": z,
            }
        # 4 tile units below a layer's own max zoom; that max zoom stays unsmoothed.
        simplify = ["SIMPLIFICATION=4", "SIMPLIFICATION_MAX_ZOOM=0"]
        center_z = 9
    else:
        file_max = 16
        # The box build keeps this shape. Per-layer zooms match the dataset zooms,
        # and the MVT layer name is already the source name.
        conf = {
            "minzoom": 8,
            "maxzoom": 16,
            "layers": {name: {"minzoom": MINZOOM.get(name, 8), "maxzoom": 16} for name in layer_names},
        }
        simplify = ["SIMPLIFICATION_MAX_ZOOM=0"]
        center_z = 12
    conf_path = gpkg + ".conf.json"
    with open(conf_path, "w") as f:
        json.dump(conf, f)
    if os.path.exists(out):
        os.remove(out)
    log(f"tiling zooms 8-{file_max}" + (" (simplified below each band's max zoom)" if region else ""))
    gdal.VectorTranslate(out, gpkg, format="MVT", datasetCreationOptions=[
        "FORMAT=MBTILES",
        "MINZOOM=8",
        f"MAXZOOM={file_max}",
        f"NAME={title}",
        f"DESCRIPTION={description}",
        "COMPRESS=YES",
        "MAX_SIZE=2000000",
        *simplify,
        f"CONF={conf_path}",
        f"BOUNDS={w},{s},{e},{n}",
        f"CENTER={(w + e) / 2},{(s + n) / 2},{center_z}",
    ])
    return conf_path, file_max


def summarize(path):
    db = sqlite3.connect(path)
    meta = dict(db.execute("select name, value from metadata"))
    zooms = db.execute("select zoom_level, count(*) from tiles group by 1 order by 1").fetchall()
    sample = db.execute("select tile_data from tiles order by zoom_level desc limit 1").fetchone()
    db.close()
    gzipped = bool(sample and sample[0][:2] == b"\x1f\x8b")
    size = os.path.getsize(path)
    log(f"wrote {path} ({size / 1e6:.2f} MB), gzip tiles: {gzipped}")
    log("metadata: " + ", ".join(f"{k}={v[:80]}" for k, v in meta.items() if k != "json"))
    log("tiles per zoom: " + ", ".join(f"z{z}={n}" for z, n in zooms))
    # Counting features walks every tile. Fine for the Middle River file, slow for a region.
    if size <= 8_000_000:
        ds = ogr.Open(path)
        layers = []
        for i in range(ds.GetLayerCount()):
            ly = ds.GetLayer(i)
            layers.append(f"{ly.GetName()}={ly.GetFeatureCount()}")
        ds = None
        log("mvt layers: " + ", ".join(layers))
    else:
        try:
            names = [ly["id"] for ly in json.loads(meta.get("json", "{}")).get("vector_layers", [])]
        except (ValueError, TypeError, KeyError):
            names = []
        log("mvt layers: " + ", ".join(names))
    return size, meta, zooms


def main():
    ap = argparse.ArgumentParser(description="Build NOAA ENC vector tiles (MBTiles) for the in-app map.")
    ap.add_argument("-r", "--region", help="NCDS region code from tools/areas.json, e.g. 04")
    ap.add_argument("-b", "--bbox", help="W,S,E,N instead of a region (default with no -r: Middle River, MD)")
    ap.add_argument("-o", "--out", help="output .mbtiles (default: Ncds_<region>.mbtiles, or the bundled Middle River file)")
    ap.add_argument("-w", "--work", default=os.path.expanduser("~/.cache/noaa-route/enc-work"))
    a = ap.parse_args()
    if a.region and a.bbox:
        raise SystemExit("Give -r or -b, not both")
    os.makedirs(a.work, exist_ok=True)

    eto = load_enc_to_osm()
    brp = eto.brp
    t0 = time.time()
    enc = brp.enc_catalog(a.work)
    title = "Middle River ENC"
    description = "NOAA ENC charts for Middle River, MD. Depths in whole feet. Public domain."
    region_mode = False
    if a.region:
        areas = json.load(open(os.path.join(HERE, "areas.json")))["areas"]
        area = next((x for x in areas if x.get("ncds") == a.region), None)
        if area is None:
            raise SystemExit(f"No region {a.region} in areas.json")
        w, s, e, n = brp.region_bbox(area, enc)
        region_mode = True
        title = area["name"]
        description = f"NOAA ENC charts for {area['name']}. Depths in whole feet. Public domain."
        out = a.out or f"Ncds_{a.region}.mbtiles"
    elif a.bbox:
        w, s, e, n = (float(x) for x in a.bbox.split(","))
        out = a.out or DEFAULT_OUT
    else:
        w, s, e, n = DEFAULT_BBOX
        out = a.out or DEFAULT_OUT
    out = os.path.abspath(out)
    os.makedirs(os.path.dirname(out), exist_ok=True)

    metas = [c for c in enc if brp.meets(c["bbox"], w, s, e, n)]
    bands = {}
    for m in metas:
        bands[m["band"]] = bands.get(m["band"], 0) + 1
    where = f"region {a.region}" if region_mode else "box"
    names_txt = ""
    if len(metas) <= 15:
        names_txt = " (" + ", ".join(sorted(m["name"] for m in metas)) + ")"
    log(f"{where} {[round(x, 3) for x in (w, s, e, n)]}: {len(metas)} cells, bands {dict(sorted(bands.items()))}{names_txt}")
    if region_mode:
        log("band max zoom: " + ", ".join(f"{b}->z{z}" for b, z in sorted(BAND_MAXZOOM.items())))
    cells = brp.fetch_cells(metas, a.work)
    cov = eto.Coverage(os.path.join(a.work, "ENCProdCat.xml"), set(cells))
    box = make_box(w, s, e, n)
    classes = ["DEPARE", "DRGARE", "LNDARE", "LNDRGN", "SEAARE", "DEPCNT", "COALNE", "FAIRWY", "SLCONS", "BRIDGE",
               "SOUNDG", "BOYLAT", "BCNLAT", "LIGHTS", "WRECKS", "UWTROC", "OBSTRN"]
    col = Collector()
    ordered = sorted(cells, key=lambda nm: (-int(nm[2]), nm))
    for i, name in enumerate(ordered, 1):
        band = int(name[2])
        src = ogr.Open(cells[name])
        if src is None:
            raise SystemExit(f"{name}: GDAL could not open the cell")
        t1 = time.time()
        before = sum(col.counts.values())
        zoom = BAND_MAXZOOM.get(band, 16) if region_mode else None
        for cls in classes:
            layer = src.GetLayerByName(cls)
            if layer is None:
                continue
            layer.SetSpatialFilter(box)
            layer.ResetReading()
            while True:
                feat = layer.GetNextFeature()
                if feat is None:
                    break
                geom = feat.GetGeometryRef()
                if geom is None:
                    continue
                # A sounding multipoint that the driver did not split still has one depth per point.
                gt0 = ogr.GT_Flatten(geom.GetGeometryType())
                if gt0 == ogr.wkbMultiPoint:
                    pieces = [geom.GetGeometryRef(i).Clone() for i in range(geom.GetGeometryCount())]
                else:
                    pieces = [geom]
                for g in pieces:
                    z = point_z(g)
                    piece = clip_keep(g, band, box, cov)
                    if piece is None:
                        continue
                    for part in explode(piece):
                        add_object(col, cls, feat, part, eto, z, zoom)
        src = None
        took = time.time() - t1
        if len(ordered) <= 30 or i % 25 == 0 or i == len(ordered) or took >= 5:
            log(f"{name} band {band}: {sum(col.counts.values()) - before} objects in {took:.1f}s ({i}/{len(ordered)})")

    log("kept: " + ", ".join(f"{k}={v}" for k, v in sorted(col.counts.items())))
    for required in ("depare", "lndare", "soundg"):
        if col.counts.get(required, 0) == 0:
            raise SystemExit(f"no {required} features inside the area; the chart would be empty")

    stem = f"Ncds_{a.region}" if region_mode else "middle_river"
    # Next to the output, not in the cell cache: a half-written GeoPackage must not
    # be saved with the chart cells (vector-maps.yml caches that directory).
    gpkg = os.path.join(os.path.dirname(out) or ".", stem + ".gpkg")
    if not out.endswith(".mbtiles"):
        raise SystemExit(f"{out} must end in .mbtiles")
    # GDAL's MVT driver refuses to write MBTiles unless the name ends in .mbtiles.
    part = out[:-len(".mbtiles")] + ".partial.mbtiles"
    try:
        names, counts = write_gpkg(col, gpkg, region_mode)
        log("gpkg: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        write_mbtiles(gpkg, part, names, (w, s, e, n), title, description, region_mode)
        write_search(part, col)
        size, _, _ = summarize(part)
        os.replace(part, out)
        log(f"done in {time.time() - t0:.0f}s, {size} bytes")
    finally:
        for p in (gpkg, gpkg + ".conf.json", part, part + ".temp.db", out + ".temp.db"):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


if __name__ == "__main__":
    main()
