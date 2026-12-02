#!/usr/bin/env python3
"""Turn an OpenStreetMap export (.osm XML or Overpass JSON) into a city kit:

  buildings.csv  - one row per building: the work list for per-house modelling
  city.json      - footprints/roads/areas in local metres, used by preview.html
  city.obj       - extruded block model (Blender, Godot, Unity, Unreal import it)

Usage:
  python3 osm2city.py map.osm --lat 56.63 --lon 47.89 --radius 300 --out out/

Without --lat/--lon the centre of the data is used. Data (c) OpenStreetMap
contributors, ODbL.

Growing the map later: pass the same --origin (one fixed point for the whole
city, e.g. a landmark) every time, and all the .osm exports made so far plus
the new one. Coordinates are then measured from that point, so buildings,
scans and landscape tiles of earlier districts keep exactly their place, and
the new area just adds to them. city.json stores the origin; it is reused
automatically when --out already holds a city.json.
"""
import argparse
import csv
import json
import math
import os
import re
import shutil
import xml.etree.ElementTree as ET

LEVEL_HEIGHT = 3.0
DEFAULT_LEVELS = {
    "house": 2, "detached": 2, "garage": 1, "garages": 1, "shed": 1,
    "kiosk": 1, "service": 1, "roof": 1, "church": 3, "cathedral": 4,
    "apartments": 5, "commercial": 3, "retail": 2, "school": 3,
}
ROAD_WIDTH = {
    "motorway": 14, "trunk": 12, "primary": 12, "secondary": 10,
    "tertiary": 8, "residential": 6, "unclassified": 6, "living_street": 5,
    "service": 4, "pedestrian": 6, "footway": 2, "path": 1.5, "cycleway": 2,
}
AREA_KINDS = {
    ("leisure", "park"): "park", ("landuse", "grass"): "park",
    ("leisure", "garden"): "park", ("landuse", "forest"): "park",
    ("natural", "wood"): "park", ("natural", "water"): "water",
    ("waterway", "riverbank"): "water", ("leisure", "pitch"): "pitch",
    ("place", "square"): "square", ("highway", "pedestrian"): "square",
}


def load(path):
    """Return nodes {id: (lat, lon)}, ways [(id, [node ids], tags)] and
    point features [(lat, lon, tags)] such as trees.

    Multipolygon relations are flattened into extra closed ways (outer rings)
    carrying the relation's tags; inner rings are returned separately as holes."""
    with open(path, "rb") as f:
        head = f.read(64).lstrip()
    if head.startswith(b"{"):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        nodes, ways, rels, points = {}, [], [], []
        for el in data.get("elements", []):
            if el["type"] == "node":
                nodes[el["id"]] = (el["lat"], el["lon"])
                if el.get("tags"):
                    points.append((el["lat"], el["lon"], el["tags"]))
            elif el["type"] == "way":
                ways.append((el["id"], el.get("nodes", []), el.get("tags", {})))
            elif el["type"] == "relation":
                rels.append((el["id"], [(m["type"], m["ref"], m.get("role", ""))
                                        for m in el.get("members", [])],
                             el.get("tags", {})))
        outer, holes = relation_rings(ways, rels)
        return nodes, ways + outer, points, holes
    root = ET.parse(path).getroot()
    nodes, points = {}, []
    for n in root.iter("node"):
        lat, lon = float(n.get("lat")), float(n.get("lon"))
        nodes[int(n.get("id"))] = (lat, lon)
        tags = {t.get("k"): t.get("v") for t in n.iter("tag")}
        if tags:
            points.append((lat, lon, tags))
    ways = []
    for w in root.iter("way"):
        refs = [int(nd.get("ref")) for nd in w.iter("nd")]
        tags = {t.get("k"): t.get("v") for t in w.iter("tag")}
        ways.append((int(w.get("id")), refs, tags))
    rels = []
    for r in root.iter("relation"):
        members = [(m.get("type"), int(m.get("ref")), m.get("role", ""))
                   for m in r.iter("member")]
        tags = {t.get("k"): t.get("v") for t in r.iter("tag")}
        rels.append((int(r.get("id")), members, tags))
    outer, holes = relation_rings(ways, rels)
    return nodes, ways + outer, points, holes


def join_rings(segs, tags, close_water=True):
    """Join member ways into closed rings."""
    segs = [list(s) for s in segs]
    out = []
    while segs:
        ring = segs.pop(0)
        joined = True
        while ring[0] != ring[-1] and joined:
            joined = False
            for i, sg in enumerate(segs):
                if sg[0] == ring[-1]:
                    ring += sg[1:]
                elif sg[-1] == ring[-1]:
                    ring += sg[-2::-1]
                else:
                    continue
                segs.pop(i)
                joined = True
                break
        # A box export cuts big water bodies (a river) into open pieces;
        # close them across the cut so the water still shows.
        if close_water and ring[0] != ring[-1] and tags.get("natural") == "water" and len(ring) > 3:
            ring.append(ring[0])
        if ring[0] == ring[-1] and len(ring) > 3:
            out.append(ring)
    return out


def relation_rings(ways, rels):
    """Join the outer and inner member ways of multipolygons.
    Returns (outer rings, {relation id: [inner rings]})."""
    by_id = {wid: refs for wid, refs, _ in ways}
    out, holes = [], {}
    for rid, members, tags in rels:
        if tags.get("type") != "multipolygon":
            continue
        outer_segs = [list(by_id[ref]) for typ, ref, role in members
                      if typ == "way" and role in ("outer", "") and ref in by_id]
        inner_segs = [list(by_id[ref]) for typ, ref, role in members
                      if typ == "way" and role == "inner" and ref in by_id]
        for n, ring in enumerate(join_rings(outer_segs, tags)):
            out.append((-(rid * 100 + n), ring, tags))  # negative id = relation
        if inner_segs:
            inner = join_rings(inner_segs, tags, close_water=False)
            if inner:
                holes[rid] = inner
    return out, holes


def num(value):
    if not value:
        return None
    m = re.match(r"\s*([0-9]+(?:[.,][0-9]+)?)", value)
    return float(m.group(1).replace(",", ".")) if m else None


def building_height(tags):
    """Top and base height in metres plus levels, from tags or defaults."""
    levels = num(tags.get("building:levels"))
    height = num(tags.get("height"))
    if levels is None:
        kind = tags.get("building") or tags.get("building:part")
        levels = DEFAULT_LEVELS.get(kind, 3)
        if height is not None:
            levels = max(1, round(height / LEVEL_HEIGHT))
    if height is None:
        min_level = num(tags.get("building:min_level")) or 0
        height = (levels + min_level) * LEVEL_HEIGHT + (1.0 if levels > 1 else 0.5)
    base = num(tags.get("min_height"))
    if base is None:
        base = (num(tags.get("building:min_level")) or 0) * LEVEL_HEIGHT
    return round(height, 1), round(base, 1), int(levels)


def point_in(pt, ring):
    x, y = pt
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def on_boundary(pt, ring):
    x, y = pt
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        cross = (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)
        if abs(cross) < 1e-9 and min(x1, x2) - 1e-9 <= x <= max(x1, x2) + 1e-9 \
           and min(y1, y2) - 1e-9 <= y <= max(y1, y2) + 1e-9:
            return True
    return False


def polygon_area(pts):
    return 0.5 * sum(x1 * y2 - x2 * y1
                     for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]))


def triangulate(pts):
    """Ear clipping for a simple polygon (CCW). Returns index triples."""
    idx = list(range(len(pts)))
    tris = []

    def inside(p, a, b, c):
        if any(p == q for q in (a, b, c)):
            return False  # the same corner seen the other way round a slit
        def s(p1, p2, p3):
            return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])
        d1, d2, d3 = s(p, a, b), s(p, b, c), s(p, c, a)
        return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))

    guard = 0
    while len(idx) > 3 and guard < 10000:
        guard += 1
        for k in range(len(idx)):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % len(idx)]
            a, b, c = pts[i0], pts[i1], pts[i2]
            if (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]) <= 0:
                continue
            if any(inside(pts[j], a, b, c) for j in idx if j not in (i0, i1, i2)):
                continue
            tris.append((i0, i1, i2))
            idx.pop(k)
            break
        else:
            break  # degenerate polygon: fan the rest
    for k in range(1, len(idx) - 1):
        tris.append((idx[0], idx[k], idx[k + 1]))
    return tris


def cross(a, b, c, d):
    """Do the segments a-b and c-d cross each other?"""
    def side(p, q, r):
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return (v > 1e-9) - (v < -1e-9)
    return (side(a, b, c) != side(a, b, d)
            and side(c, d, a) != side(c, d, b))


def bridge_hole(outer, hole):
    """Join one hole into the outer ring with a two-way slit: ear clipping
    cannot eat a ring with a hole inside, but it can eat this."""
    outer = [tuple(p) for p in outer]
    hole = [tuple(p) for p in hole]
    hi = max(range(len(hole)), key=lambda i: hole[i][0])  # the right-most corner
    p = hole[hi]
    qi, qd = None, None
    for i, q in enumerate(outer):
        d = math.hypot(q[0] - p[0], q[1] - p[1])
        if qd is not None and d >= qd:
            continue
        if any(cross(p, q, outer[k], outer[(k + 1) % len(outer)])
               for k in range(len(outer)) if k not in (i, (i - 1) % len(outer))):
            continue
        qi, qd = i, d
    if qi is None:
        return outer
    step = -1 if polygon_area(hole) * polygon_area(outer) > 0 else 1
    walk = [hole[(hi + step * k) % len(hole)] for k in range(len(hole) + 1)]
    return outer[:qi + 1] + walk + [outer[qi]] + outer[qi + 1:]


def obj_block(f, ring, holes, h0, h, base):
    """One block as an OBJ shell: walls outside and in, roof on top.
    Returns the next vertex index."""
    if polygon_area(ring) < 0:
        ring = list(reversed(ring))  # ear clipping wants the ring anti-clockwise
    n = len(ring)
    for x, y in ring:
        f.write(f"v {x} {h0} {-y}\n")
    for x, y in ring:
        f.write(f"v {x} {h} {-y}\n")
    for i in range(n):
        j = (i + 1) % n
        f.write(f"f {base + i} {base + j} {base + n + j} {base + n + i}\n")
    base += 2 * n
    roof = list(ring)
    for hole in holes:
        if polygon_area(hole) * polygon_area(ring) < 0:
            hole = list(reversed(hole))  # walk the courtyard the other way round
        m = len(hole)
        for x, y in hole:
            f.write(f"v {x} {h0} {-y}\n")
        for x, y in hole:
            f.write(f"v {x} {h} {-y}\n")
        for i in range(m):  # the courtyard walls face in, so the ring is reversed
            j = (i - 1) % m
            f.write(f"f {base + i} {base + j} {base + m + j} {base + m + i}\n")
        base += 2 * m
        roof = bridge_hole(roof, hole)
    pts = [tuple(p) for p in roof]
    rb = base
    for x, y in pts:
        f.write(f"v {x} {h} {-y}\n")
    for a, b, c in triangulate(pts):
        f.write(f"f {rb + a} {rb + b} {rb + c}\n")
    return base + len(pts)


def osm_url(i):
    if i < 0:
        return f"https://www.openstreetmap.org/relation/{-i // 100}"
    return f"https://www.openstreetmap.org/way/{i}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input", nargs="+",
                    help="one or more .osm/.json files; pieces of a big area are merged")
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--radius", type=float, default=300,
                    help="metres; 0 keeps everything in the files (a box export)")
    ap.add_argument("--out", default="out")
    ap.add_argument("--name", default="")
    ap.add_argument("--lang", choices=["en", "ru"], help="preview language (default: the browser's)")
    ap.add_argument("--origin", help="LAT,LON of the fixed city origin (default: "
                    "the one in an existing <out>/city.json, else the district centre)")
    ap.add_argument("--focus", default="", help="name of the building the preview opens on")
    ap.add_argument("--terrain", default="",
                    help="terrain.json from fetch_dem.py; adds ground_z and terrain grid")
    args = ap.parse_args()

    nodes, ways, points, holes = {}, {}, [], {}
    for path in args.input:
        n, w, p, h = load(path)
        nodes.update(n)
        for way in w:  # the same way can sit in two overlapping exports
            ways[way[0]] = way
        points += p
        holes.update(h)
    ways = list(ways.values())
    points = list({(la, lo): (la, lo, t) for la, lo, t in points}.values())
    if args.lat is None or args.lon is None:
        lats = [p[0] for p in nodes.values()]
        lons = [p[1] for p in nodes.values()]
        args.lat = (min(lats) + max(lats)) / 2
        args.lon = (min(lons) + max(lons)) / 2
    old = os.path.join(args.out, "city.json")
    if args.origin:
        lat0, lon0 = map(float, args.origin.split(","))
    elif os.path.exists(old):
        with open(old, encoding="utf-8") as f:
            prev = json.load(f)  # older files: the origin was their centre
            lat0, lon0 = prev.get("origin") or prev["center"]
    else:
        lat0, lon0 = args.lat, args.lon
    k_lat = 111_320.0
    k_lon = 111_320.0 * math.cos(math.radians(lat0))
    # district centre in the city frame: the radius and walking order use it
    ox, oy = (args.lon - lon0) * k_lon, (args.lat - lat0) * k_lat

    terrain = None
    if args.terrain:
        with open(args.terrain, encoding="utf-8") as f:
            terrain = json.load(f)
        tmin = float(terrain.get("z_min", 0))
        # normalize elevations to local ground reference (z_min -> 0)
        terrain["z_ref"] = tmin
        terrain["elevations"] = [[round(float(z) - tmin, 2) for z in row]
                                 for row in terrain["elevations"]]
        terrain["z_max"] = round(float(terrain.get("z_max", tmin)) - tmin, 2)
        terrain["z_min"] = 0.0
        tz = terrain["elevations"]
        tcell = float(terrain["cell_m"])
        tx0, ty0 = float(terrain["min_x"]), float(terrain["min_y"])
        tcols, trows = int(terrain["cols"]), int(terrain["rows"])

        def sample_terrain(x, y):
            fx = (x - tx0) / tcell
            fy = (y - ty0) / tcell
            x0i = max(0, min(tcols - 2, int(math.floor(fx))))
            y0i = max(0, min(trows - 2, int(math.floor(fy))))
            txr = max(0.0, min(1.0, fx - x0i))
            tyr = max(0.0, min(1.0, fy - y0i))
            z00 = tz[y0i][x0i]; z10 = tz[y0i][x0i+1]
            z01 = tz[y0i+1][x0i]; z11 = tz[y0i+1][x0i+1]
            z0 = z00 + (z10 - z00) * txr
            z1 = z01 + (z11 - z01) * txr
            return z0 + (z1 - z0) * tyr
    else:
        def sample_terrain(x, y):
            return 0.0

    def xy(nid):
        lat, lon = nodes[nid]
        return ((lon - lon0) * k_lon, (lat - lat0) * k_lat)

    buildings, roads, areas, trees = [], [], [], []
    for lat, lon, tags in points:
        if tags.get("natural") != "tree":
            continue
        x, y = (lon - lon0) * k_lon, (lat - lat0) * k_lat
        if not args.radius or math.hypot(x - ox, y - oy) <= args.radius:
            trees.append({"x": round(x, 2), "y": round(y, 2),
                          "height": num(tags.get("height")) or 8.0,
                          "ground_z": round(sample_terrain(x, y), 2)})
    for wid, refs, tags in ways:
        if any(r not in nodes for r in refs) or len(refs) < 2:
            continue
        pts = [xy(r) for r in refs]
        closed = refs[0] == refs[-1] and len(refs) >= 4
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        if args.radius and all(math.hypot(x - ox, y - oy) > args.radius for x, y in pts):
            continue
        rounded = [[round(x, 2), round(y, 2)] for x, y in pts]
        if closed and ("building" in tags or "building:part" in tags):
            ring = pts[:-1]
            if polygon_area(ring) < 0:
                ring.reverse()
            height, base, levels = building_height(tags)
            addr = " ".join(filter(None, [tags.get("addr:street"),
                                          tags.get("addr:housenumber")]))
            b_holes = []
            if wid < 0:
                rid = -wid // 100
                for hring in holes.get(rid, []):
                    refs = hring[:-1] if hring[0] == hring[-1] else hring
                    b_holes.append([[round(xy(r)[0], 2), round(xy(r)[1], 2)] for r in refs])
            buildings.append({
                "id": wid, "name": tags.get("name", ""), "address": addr,
                "type": tags.get("building") or tags.get("building:part"),
                "part": "building:part" in tags and "building" not in tags,
                "levels": levels, "height": height, "base": base,
                "levels_known": "building:levels" in tags or "height" in tags,
                "roof": tags.get("roof:shape", "flat"),
                "colour": tags.get("building:colour") or tags.get("colour", ""),
                "roof_colour": tags.get("roof:colour", ""),
                "material": tags.get("building:material", ""),
                "area_m2": round(abs(polygon_area(ring)), 1),
                "x": round(cx, 1), "y": round(cy, 1),
                "dist_m": round(math.hypot(cx - ox, cy - oy)),
                "ground_z": round(sample_terrain(cx, cy), 2),
                "footprint": [[round(x, 2), round(y, 2)] for x, y in ring],
                "holes": b_holes,
            })
            continue
        kind = next((v for (k, val), v in AREA_KINDS.items()
                     if tags.get(k) == val), None)
        if closed and kind and not (kind == "square" and tags.get("area") != "yes"
                                    and "highway" in tags):
            a_holes = []
            if wid < 0:
                rid = -wid // 100
                for hring in holes.get(rid, []):
                    refs = hring[:-1] if hring[0] == hring[-1] else hring
                    a_holes.append([[round(xy(r)[0], 2), round(xy(r)[1], 2)] for r in refs])
            areas.append({"kind": kind, "name": tags.get("name", ""),
                          "polygon": rounded[:-1], "holes": a_holes})
        elif tags.get("highway") in ROAD_WIDTH:
            roads.append({"kind": tags["highway"], "name": tags.get("name", ""),
                          "width": ROAD_WIDTH[tags["highway"]], "line": rounded})

    # A building outline that has building:part pieces inside is drawn by
    # those parts; keep it in the list but drop it from the 3D scene.
    parts = [b for b in buildings if b["part"]]
    for b in buildings:
        b["has_parts"] = False
        if b["part"]:
            continue
        inner = [p for p in parts
                 if all(point_in((x, y), b["footprint"]) or on_boundary((x, y), b["footprint"])
                        for x, y in p["footprint"])]
        b["has_parts"] = bool(inner)
        for p in inner:  # parts inherit name, address and colours of their building
            for k in ("name", "address", "colour", "material"):
                p[k] = p[k] or b[k]
    buildings.sort(key=lambda b: b["dist_m"])
    os.makedirs(args.out, exist_ok=True)

    fields = ["id", "name", "address", "type", "part", "has_parts", "levels",
              "height", "base", "levels_known", "roof", "colour", "material",
              "area_m2",
              "dist_m", "x", "y"]
    with open(os.path.join(args.out, "buildings.csv"), "w", newline="",
              encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields + ["osm_url"],
                           extrasaction="ignore")
        w.writeheader()
        for b in buildings:
            w.writerow({**b, "osm_url": osm_url(b["id"])})

    extent = [math.hypot(x - ox, y - oy)
              for b in buildings for x, y in b["footprint"]]
    extent += [math.hypot(p[0] - ox, p[1] - oy) for a in areas for p in a["polygon"]]
    extent += [math.hypot(x - ox, y - oy) for r in roads for x, y in r["line"]]
    extent += [math.hypot(t["x"] - ox, t["y"] - oy) for t in trees]
    city = {"name": args.name, "center": [args.lat, args.lon],
            "origin": [lat0, lon0], "center_xy": [round(ox, 2), round(oy, 2)],
            # box exports: the extent of what was kept
            "radius": round(args.radius or (max(extent) if extent else 0) + 30, 1),
            "attribution": "© OpenStreetMap contributors (ODbL)",
            "buildings": buildings, "roads": roads, "areas": areas,
            "trees": trees}
    if terrain:
        city["terrain"] = terrain
    if args.lang:
        city["lang"] = args.lang
    if args.focus:
        city["focus"] = args.focus
    with open(os.path.join(args.out, "city.json"), "w", encoding="utf-8") as f:
        json.dump(city, f, ensure_ascii=False)
    # Same data as a script, so preview.html also works when opened from disk.
    with open(os.path.join(args.out, "city.js"), "w", encoding="utf-8") as f:
        f.write("window.CITY_DATA = ")
        json.dump(city, f, ensure_ascii=False)
        f.write(";\n")
    preview = os.path.join(os.path.dirname(os.path.abspath(__file__)), "preview.html")
    if os.path.exists(preview):
        shutil.copy(preview, os.path.join(args.out, "index.html"))
        vendor = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
        if os.path.isdir(vendor):
            shutil.copytree(vendor, os.path.join(args.out, "vendor"), dirs_exist_ok=True)
        # the preview reads these two; house_folders.py fills them in later
        for stub, var in (("folders.js", "CITY_FOLDERS"), ("coverage.js", "CITY_COVERAGE")):
            path = os.path.join(args.out, stub)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(f"window.{var} = {{}};\n")

    # OBJ: Y-up, X east, Z south (so it looks right in Blender/Godot).
    with open(os.path.join(args.out, "city.obj"), "w", encoding="utf-8") as f:
        f.write("# (c) OpenStreetMap contributors, ODbL\n")
        base = 1
        for b in buildings:
            if b["has_parts"]:
                continue
            f.write(f"o building_{abs(b['id'])}\n")
            base = obj_block(f, b["footprint"], b.get("holes", []),
                             b["base"], b["height"], base)

    known = sum(b["levels_known"] for b in buildings if not b["part"])
    whole = sum(not b["part"] for b in buildings)
    print(f"buildings: {whole} + parts: {len(buildings) - whole} "
          f"(levels from OSM: {known}), "
          f"roads: {len(roads)}, areas: {len(areas)}, trees: {len(trees)} "
          f"-> {args.out}/")


if __name__ == "__main__":
    main()
