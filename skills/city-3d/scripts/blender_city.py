"""Build a Blender scene from city.json (made by osm2city.py) and export it.

Run inside Blender:
  blender -b -P blender_city.py -- city.json --out out/

Scene layout (Z up, X east, Y north, metres, origin = district centre):
  Landscape  - ground, roads, parks/water/squares, trees, split into square
               tiles (collections "Tile_<i>_<j>", --tile metres, default
               250) on a grid fixed to the city origin, so a bigger map
               later only adds tiles and never moves the old ones
  Buildings  - one object per building (or building:part), origin on the
               footprint centre at ground level, named "B_<osm id>"

Outputs in --out:
  city.blend                      editable master scene
  landscape_<style>.glb           the whole landscape
  tiles/T_<i>_<j>_<style>.glb     the landscape tile by tile (Unreal World Partition)
  buildings_<style>.glb           every building, placed in world position
  buildings/<name>.glb            each building alone, centred on its origin
  placement.json                  world position of every building origin, with
                                  its geometry source (osm-block | scan | drone)
                                  and shot / invented sides
  sources.json                    the map's source manifest: counts per source,
                                  buildings with invented parts, attribution
  city.usdc                       the whole scene as USD (--usd), for film and
                                  VFX tools (Blender, Houdini, Omniverse, Unreal)

Every building carries its OSM id, name, address, type, levels and height as
custom properties; they go into the .glb files as glTF "extras", so a game,
a guided tour or any app can show what a building is.

Swap a block model for a photogrammetry or hand-made one by replacing the
mesh of its "B_<id>" object in city.blend and exporting again with
--from-blend city.blend.

Or let the script do it for a whole team's work:
  blender -b -P blender_city.py -- city.json --scans buildings/ --out out/
  blender -b -P blender_city.py -- city.json --from-blend out/city.blend --scans buildings/ --out out/
Every building folder "<NN> <name> [<osm id>]" under --scans whose model/
(or модель/) holds a .glb/.gltf/.obj/.fbx replaces that building's block
(and its building:part blocks). The model is expected in metres, Z up,
north = +Y, origin at the footprint centre on the ground: the same frame as
block.obj that house_folders.py writes into each folder. The script still
puts it on the ground, centres it on the footprint and fixes the scale when
it is more than 25 % off (photogrammetry units are arbitrary). A
model/place.json {"rotate_deg": 0, "scale": 1, "offset": [0, 0, 0]}
overrides that.
"""
import argparse
import json
import math
import os
import re
import sys

import bpy  # first: the pip build of bpy provides bmesh/mathutils on import
import bmesh
from mathutils import Vector

PITCHED = {"pyramidal", "hipped", "gabled", "gable", "dome", "onion",
           "skillion", "mansard", "half-hipped", "round", "cone"}

PALETTES = {
    "real": {
        "ground": (0.42, 0.44, 0.41), "road": (0.16, 0.17, 0.18),
        "park": (0.26, 0.38, 0.18), "water": (0.17, 0.28, 0.36),
        "square": (0.58, 0.55, 0.50), "pitch": (0.25, 0.42, 0.22),
        "roof": (0.35, 0.33, 0.32), "trunk": (0.25, 0.18, 0.12),
        "crown": (0.20, 0.33, 0.14),
        "walls": [(0.80, 0.76, 0.69), (0.72, 0.66, 0.58), (0.62, 0.58, 0.55)],
        "roughness": 0.85,
    },
    "toon": {
        "ground": (0.49, 0.79, 0.35), "road": (0.49, 0.50, 0.60),
        "park": (0.42, 0.79, 0.33), "water": (0.31, 0.70, 1.00),
        "square": (1.00, 0.89, 0.66), "pitch": (0.35, 0.76, 0.42),
        "roof": (0.85, 0.35, 0.35), "trunk": (0.55, 0.36, 0.20),
        "crown": (0.30, 0.75, 0.30),
        "walls": [(1.00, 0.56, 0.64), (1.00, 0.77, 0.42), (0.56, 0.83, 1.00),
                  (0.71, 0.61, 1.00), (0.50, 0.88, 0.72), (1.00, 0.63, 0.48)],
        "roughness": 1.0,
    },
}


def args_after_dashes():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser()
    ap.add_argument("city_json", nargs="?")
    ap.add_argument("--out", default="out")
    ap.add_argument("--style", choices=["real", "toon", "both"], default="real",
                    help="real first; other styles are made from the finished real map")
    ap.add_argument("--from-blend", help="re-export an edited city.blend")
    ap.add_argument("--tile", type=float, default=250, help="landscape tile size, metres")
    ap.add_argument("--scans", help="folder of building folders with finished models")
    ap.add_argument("--coverage", help="coverage.json: mark shot and invented sides on each building")
    ap.add_argument("--usd", action="store_true", help="also write city.usdc")
    ap.add_argument("--no-split", action="store_true",
                    help="skip the per-building .glb files")
    return ap.parse_args(argv)


NAMED = {
    "white": (1.0, 1.0, 1.0), "black": (0.0, 0.0, 0.0),
    "red": (0.8, 0.15, 0.15), "green": (0.25, 0.6, 0.25),
    "blue": (0.2, 0.4, 0.8), "yellow": (0.9, 0.8, 0.2),
    "grey": (0.5, 0.5, 0.5), "gray": (0.5, 0.5, 0.5),
    "brown": (0.55, 0.35, 0.2), "beige": (0.85, 0.75, 0.55),
}


def hex_rgb(value):
    v = (value or "").strip().lower()
    if v in NAMED:
        return NAMED[v]
    v = v.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    if len(v) != 6:
        return None
    try:
        return tuple(int(v[i:i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return None


_materials = {}


def material(name, rgb, roughness):
    key = (name, rgb, roughness)
    if key in _materials:
        return _materials[key]
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    bsdf = m.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = (*rgb, 1.0)
    bsdf.inputs["Roughness"].default_value = roughness
    m.diffuse_color = (*rgb, 1.0)
    _materials[key] = m
    return m


def collection(name):
    c = bpy.data.collections.get(name) or bpy.data.collections.new(name)
    if c.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(c)
    return c


def new_object(name, bm, coll):
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(name, me)
    coll.objects.link(ob)
    return ob


def roof_height(b):
    if b["roof"] not in PITCHED:
        return 0.0
    span = math.sqrt(max(b["area_m2"], 1.0))
    return min(6.0, max(1.5, span * 0.25))


def roof_geometry(bm, footprint, cx, cy, z, rh, kind):
    """Add a pitched roof to the bmesh: ridge for gabled/skillion, pyramid otherwise."""
    ring = [(x - cx, y - cy) for x, y in footprint]
    if kind in ("gabled", "gable", "skillion"):
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        if max(xs) - min(xs) >= max(ys) - min(ys):
            ridge = ((min(xs), (min(ys) + max(ys)) / 2),
                     (max(xs), (min(ys) + max(ys)) / 2))
        else:
            ridge = (((min(xs) + max(xs)) / 2, min(ys)),
                     ((min(xs) + max(xs)) / 2, max(ys)))
        tips = [bm.verts.new((p[0], p[1], z + rh)) for p in ridge]
        for i in range(len(ring)):
            p, q = ring[i], ring[(i + 1) % len(ring)]
            mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
            d0 = math.hypot(mid[0] - ridge[0][0], mid[1] - ridge[0][1])
            d1 = math.hypot(mid[0] - ridge[1][0], mid[1] - ridge[1][1])
            tip = tips[0] if d0 <= d1 else tips[1]
            f = bm.faces.new((bm.verts.new((p[0], p[1], z)),
                              bm.verts.new((q[0], q[1], z)), tip))
            f.material_index = 1
    else:
        tip = bm.verts.new((0.0, 0.0, z + rh))
        for i in range(len(ring)):
            p, q = ring[i], ring[(i + 1) % len(ring)]
            f = bm.faces.new((bm.verts.new((p[0], p[1], z)),
                              bm.verts.new((q[0], q[1], z)), tip))
            f.material_index = 1


def cut_holes(ob, cx, cy, holes, base, top):
    """Cut courtyards out of the block with Boolean difference.

    The cutter sticks out above and below the block: faces that sit exactly
    in the same plane as the block's own faces make the solver leave the hole
    closed."""
    coll = ob.users_collection[0] if ob.users_collection else collection("Buildings")
    mats = list(ob.data.materials)
    for ring in holes:
        bm = bmesh.new()
        lo, hi = base - 1.0, top + 1.0
        verts = [bm.verts.new((x - cx, y - cy, lo)) for x, y in ring]
        try:
            face = bm.faces.new(verts)
        except ValueError:
            bm.free()
            continue
        res = bmesh.ops.extrude_face_region(bm, geom=[face])
        up = [e for e in res["geom"] if isinstance(e, bmesh.types.BMVert)]
        bmesh.ops.translate(bm, verts=up, vec=(0, 0, hi - lo))
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
        cutter = new_object("cut_hole", bm, coll)
        cutter.location = (cx, cy, 0)
        mod = ob.modifiers.new("hole", "BOOLEAN")
        mod.operation = "DIFFERENCE"
        mod.object = cutter
        solvers = [i.identifier for i in mod.bl_rna.properties["solver"].enum_items]
        if "EXACT" in solvers:
            mod.solver = "EXACT"
        bpy.context.view_layer.update()
        ev = ob.evaluated_get(bpy.context.evaluated_depsgraph_get())
        cut = bpy.data.meshes.new_from_object(ev) if ev else None
        ob.modifiers.remove(mod)
        bpy.data.objects.remove(cutter)
        if cut is None or not cut.polygons:
            continue
        cut.materials.clear()
        for m in mats:
            cut.materials.append(m)
        old, ob.data = ob.data, cut
        bpy.data.meshes.remove(old)


def building_mesh(b, wall_mat, roof_mat):
    """Extrude the footprint; pitched roofs become a raised centre point."""
    cx, cy = b["x"], b["y"]
    gz = float(b.get("ground_z", 0.0))
    base, top = b.get("base", 0.0), b["height"]
    rh = roof_height(b)
    wall_top = max(base + 0.5, top - rh)
    bm = bmesh.new()
    verts = [bm.verts.new((x - cx, y - cy, base)) for x, y in b["footprint"]]
    try:
        face = bm.faces.new(verts)
    except ValueError:
        bm.free()
        return None
    bm.normal_update()
    if face.normal.z > 0:
        face.normal_flip()  # bottom faces down so the extrusion faces out
    res = bmesh.ops.extrude_face_region(bm, geom=[face])
    top_verts = [e for e in res["geom"] if isinstance(e, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, verts=top_verts, vec=(0, 0, wall_top - base))
    top_faces = [e for e in res["geom"] if isinstance(e, bmesh.types.BMFace)]
    bm.normal_update()
    for f in bm.faces:
        f.material_index = 0
    if rh > 0 and top_faces:
        bmesh.ops.delete(bm, geom=top_faces, context="FACES")
        roof_geometry(bm, b["footprint"], cx, cy, wall_top, rh, b["roof"])
    elif top_faces:
        for f in top_faces:
            f.material_index = 1
    ob = new_object(f"B_{abs(b['id'])}" + ("r" if b["id"] < 0 else ""), bm,
                    collection("Buildings"))
    ob.location = (cx, cy, gz)
    ob.data.materials.append(wall_mat)
    ob.data.materials.append(roof_mat)
    if b.get("holes"):
        cut_holes(ob, cx, cy, b["holes"], base, top + 0.5)
    for k in ("name", "address", "type", "levels", "height", "roof"):
        ob[k] = b.get(k) or ""
    ob["osm_id"] = b["id"]
    ob["geometry"] = "osm-block"
    return ob


def flat_polygon(name, pts, z, mat, coll, z_fn=None):
    bm = bmesh.new()
    verts = [bm.verts.new((x, y, (z_fn(x, y) if z_fn else 0.0) + z)) for x, y in pts]
    try:
        f = bm.faces.new(verts)
    except ValueError:
        bm.free()
        return None
    bm.normal_update()
    if f.normal.z < 0:
        f.normal_flip()
    if z_fn:
        bmesh.ops.triangulate(bm, faces=bm.faces)
    ob = new_object(name, bm, coll)
    ob.data.materials.append(mat)
    return ob


def holed_polygon(name, pts, z, mat, coll, holes):
    """An area with a pond or an island in it. A single flat face cannot hold
    a hole, so the area is a thin slab and the holes are cut with Booleans."""
    bm = bmesh.new()
    verts = [bm.verts.new((x, y, z - 0.02)) for x, y in pts]
    try:
        face = bm.faces.new(verts)
    except ValueError:
        bm.free()
        return None
    res = bmesh.ops.extrude_face_region(bm, geom=[face])
    up = [e for e in res["geom"] if isinstance(e, bmesh.types.BMVert)]
    bmesh.ops.translate(bm, verts=up, vec=(0, 0, 0.02))
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    ob = new_object(name, bm, coll)
    ob.data.materials.append(mat)
    cut_holes(ob, 0, 0, holes, z - 0.02, z)
    return ob


def road_mesh(roads, mat, coll, name="Roads", keep=lambda x, y: True, z_fn=None):
    bm = bmesh.new()
    for r in roads:
        line, w = r["line"], r["width"] / 2
        for (x1, y1), (x2, y2) in zip(line, line[1:]):
            mx, my = (x1 + x2) / 2, (y1 + y2) / 2
            if not keep(mx, my):
                continue
            dx, dy = x2 - x1, y2 - y1
            ln = math.hypot(dx, dy) or 1
            nx, ny = -dy / ln * w, dx / ln * w
            off = 0.06 if r["kind"] in ("footway", "path", "cycleway") else 0.05
            step = 15.0
            nseg = max(1, int(math.ceil(ln / step)))
            for i in range(nseg):
                t0, t1 = i / nseg, (i + 1) / nseg
                ax, ay = x1 + dx*t0, y1 + dy*t0
                bx, by = x1 + dx*t1, y1 + dy*t1
                z0 = (z_fn(ax, ay) if z_fn else 0.0) + off
                z1 = (z_fn(bx, by) if z_fn else 0.0) + off
                vs = [bm.verts.new(p) for p in ((ax - nx, ay - ny, z0), (bx - nx, by - ny, z1),
                                                (bx + nx, by + ny, z1), (ax + nx, ay + ny, z0))]
                bm.faces.new(vs)
    if not bm.faces:
        bm.free()
        return None
    ob = new_object(name, bm, coll)
    ob.data.materials.append(mat)
    return ob


def trees(points, pal, coll, prefix="Tree"):
    if not points:
        return
    trunk = material("trunk", pal["trunk"], pal["roughness"])
    crown = material("crown", pal["crown"], pal["roughness"])
    bm = bmesh.new()
    bmesh.ops.create_cone(bm, cap_ends=True, segments=6, radius1=0.25,
                          radius2=0.2, depth=2.5)
    bmesh.ops.translate(bm, verts=bm.verts, vec=(0, 0, 1.25))
    ico = bmesh.ops.create_icosphere(bm, subdivisions=1, radius=2.2)
    for v in ico["verts"]:
        v.co.z += 4.2
    for f in bm.faces:
        f.material_index = 1 if f.calc_center_median().z > 2.6 else 0
    me = bpy.data.meshes.new("Tree")
    bm.to_mesh(me)
    bm.free()
    me.materials.append(trunk)
    me.materials.append(crown)
    for i, t in enumerate(points):
        ob = bpy.data.objects.new(f"{prefix}_{i}", me)
        ob.location = (t["x"], t["y"], float(t.get("ground_z", 0.0)))
        s = t["height"] / 8.0
        ob.scale = (s, s, s)
        coll.objects.link(ob)


def terrain_sampler(terrain):
    if not terrain:
        return lambda x, y: 0.0
    tz = terrain["elevations"]
    tcell = float(terrain["cell_m"])
    tx0, ty0 = float(terrain["min_x"]), float(terrain["min_y"])
    tcols, trows = int(terrain["cols"]), int(terrain["rows"])
    def sample(x, y):
        fx = (x - tx0) / tcell
        fy = (y - ty0) / tcell
        x0i = max(0, min(tcols - 2, int(math.floor(fx))))
        y0i = max(0, min(trows - 2, int(math.floor(fy))))
        txr = max(0.0, min(1.0, fx - x0i))
        tyr = max(0.0, min(1.0, fy - y0i))
        z00 = tz[y0i][x0i]; z10 = tz[y0i][x0i+1]
        z01 = tz[y0i+1][x0i]; z11 = tz[y0i+1][x0i+1]
        return (z00 + (z10-z00)*txr) * (1-tyr) + (z01 + (z11-z01)*txr) * tyr
    return sample


def terrain_tile_mesh(name, i, j, T, cell, sample, mat, coll):
    """A ground tile subdivided to the terrain grid."""
    x0, x1 = i*T, (i+1)*T
    y0, y1 = j*T, (j+1)*T
    # grid lines aligned to global cell so tile edges match
    xs = [x0]
    gx = math.ceil(x0 / cell) * cell
    while gx < x1 - 1e-6:
        xs.append(gx); gx += cell
    xs.append(x1)
    ys = [y0]
    gy = math.ceil(y0 / cell) * cell
    while gy < y1 - 1e-6:
        ys.append(gy); gy += cell
    ys.append(y1)
    bm = bmesh.new()
    grid = {}
    for yi, y in enumerate(ys):
        for xi, x in enumerate(xs):
            grid[(xi, yi)] = bm.verts.new((x, y, sample(x, y)))
    for yi in range(len(ys)-1):
        for xi in range(len(xs)-1):
            v00 = grid[(xi, yi)]; v10 = grid[(xi+1, yi)]
            v01 = grid[(xi, yi+1)]; v11 = grid[(xi+1, yi+1)]
            try:
                bm.faces.new((v00, v10, v11, v01))
            except ValueError:
                pass
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    ob = new_object(name, bm, coll)
    ob.data.materials.append(mat)
    return ob


def build(data, pal, tile=250.0):
    land = collection("Landscape")
    T = tile
    terrain = data.get("terrain")
    tsample = terrain_sampler(terrain)
    tcell = float(terrain.get("cell_m", tile)) if terrain else tile
    key = lambda x, y: (math.floor(x / T), math.floor(y / T))
    centroid = lambda pts: (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    # every tile that holds something gets a ground square
    used = set()
    for b in data["buildings"]:
        for x, y in b["footprint"]:
            used.add(key(x, y))
    for a in data["areas"]:
        for x, y in a["polygon"]:
            used.add(key(x, y))
    for r in data["roads"]:
        for x, y in r["line"]:
            used.add(key(x, y))
    for t in data.get("trees", []):
        used.add(key(t["x"], t["y"]))
    ground = material("ground", pal["ground"], pal["roughness"])
    road = material("road", pal["road"], pal["roughness"])
    for i, j in sorted(used):
        name = f"Tile_{i}_{j}"
        tc = bpy.data.collections.get(name) or bpy.data.collections.new(name)
        if tc.name not in land.children:
            land.children.link(tc)
        if terrain:
            terrain_tile_mesh(f"Ground_{i}_{j}", i, j, T, tcell, tsample, ground, tc)
        else:
            flat_polygon(f"Ground_{i}_{j}", [(i * T, j * T), ((i + 1) * T, j * T),
                                             ((i + 1) * T, (j + 1) * T), (i * T, (j + 1) * T)],
                         0.0, ground, tc)
        for n, a in enumerate(data["areas"]):
            if len(a["polygon"]) >= 3 and key(*centroid(a["polygon"])) == (i, j):
                cxp, cyp = centroid(a["polygon"])
                gz = tsample(cxp, cyp) if terrain else 0.0
                off = {"water": 0.02, "park": 0.03}.get(a["kind"], 0.04)
                mat = material(a["kind"], pal.get(a["kind"], pal["park"]), pal["roughness"])
                if a.get("holes"):
                    # keep holed areas flat for MVP (draping holes is complex)
                    holed_polygon(f"Area_{a['kind']}_{n}", a["polygon"], gz + off, mat, tc,
                                  a["holes"])
                else:
                    # water stays flat; other areas drape to terrain
                    if a["kind"] == "water":
                        flat_polygon(f"Area_{a['kind']}_{n}", a["polygon"], gz + off, mat, tc)
                    else:
                        flat_polygon(f"Area_{a['kind']}_{n}", a["polygon"], off, mat, tc,
                                     z_fn=tsample if terrain else None)
        road_mesh(data["roads"], road, tc, f"Roads_{i}_{j}",
                  keep=lambda x, y, ij=(i, j): key(x, y) == ij,
                  z_fn=tsample if terrain else None)
        trees([t for t in data.get("trees", []) if key(t["x"], t["y"]) == (i, j)],
              pal, tc, f"Tree_{i}_{j}")

    roof = material("roof", pal["roof"], pal["roughness"])
    for b in data["buildings"]:
        if b.get("has_parts"):
            continue
        rgb = hex_rgb(b.get("colour"))
        if pal is PALETTES["toon"] or rgb is None:
            rgb = pal["walls"][abs(b["id"]) % len(pal["walls"])]
        wall = material("wall", tuple(round(c, 3) for c in rgb), pal["roughness"])
        rrgb = hex_rgb(b.get("roof_colour")) if pal is PALETTES["real"] else None
        building_mesh(b, wall, material("roof", rrgb, pal["roughness"]) if rrgb else roof)


def select_only(objs):
    bpy.ops.object.select_all(action="DESELECT")
    for o in objs:
        o.select_set(True)
    if objs:
        bpy.context.view_layer.objects.active = objs[0]


def export_glb(path, objs):
    select_only(objs)
    bpy.ops.export_scene.gltf(filepath=path, export_format="GLB",
                              use_selection=True, export_apply=True,
                              export_yup=True, export_extras=True)


def recolour(pal):
    """Repaint an existing scene with another palette, keeping geometry."""
    for ob in bpy.data.objects:
        if ob.type != "MESH" or "scan" in ob:
            continue  # scanned models keep their own textures
        for slot in ob.material_slots:
            m = slot.material
            if not m:
                continue
            kind = m.name.split(".")[0]
            if kind == "wall":
                rgb = pal["walls"][abs(int(ob.get("osm_id", 0))) % len(pal["walls"])]
            else:
                rgb = pal.get(kind)
            if rgb:
                slot.material = material(kind, tuple(rgb), pal["roughness"])


MODEL_DIRS = ("model", "модель")
MODEL_EXT = (".glb", ".gltf", ".obj", ".fbx")


def point_in(pt, ring):
    x, y = pt
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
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


def obj_name(i):
    return f"B_{abs(i)}" + ("r" if i < 0 else "")


def find_models(root):
    """osm id -> newest model file in the folder's model/ (or модель/)."""
    out = {}
    for d in sorted(os.listdir(root)):
        m = re.search(r"\[(-?\d+)\]\s*$", d)
        if not m:
            continue
        # no glob here: "[123]" in the folder name is a glob pattern
        dirs = [os.path.join(root, d, sub) for sub in MODEL_DIRS]
        files = [os.path.join(p, f) for p in dirs if os.path.isdir(p)
                 for f in os.listdir(p) if f.lower().endswith(MODEL_EXT)]
        # a walk-round scan beats the drone cut (odm_split.py writes drone.*)
        own = [f for f in files if not os.path.basename(f).lower().startswith("drone.")]
        if own or files:
            out[int(m.group(1))] = max(own or files, key=os.path.getmtime)
    return out


def import_model(path):
    before = set(bpy.data.objects)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    else:
        bpy.ops.import_scene.fbx(filepath=path)
    meshes = [o for o in set(bpy.data.objects) - before if o.type == "MESH"]
    for o in set(bpy.data.objects) - before:
        if o.type != "MESH":
            bpy.data.objects.remove(o)
    if not meshes:
        return None
    select_only(meshes)
    for o in meshes:  # bake parents and transforms before joining
        o.matrix_world = o.matrix_world.copy()
        o.parent = None
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    if len(meshes) > 1:
        bpy.ops.object.join()
    return bpy.context.view_layer.objects.active


def diameter(points):
    """Largest distance between two points: does not depend on rotation."""
    pts = points if len(points) <= 400 else points[::len(points) // 400]
    return max((math.dist(p, q) for p in pts for q in pts), default=0.0)


def place_scans(data, root):
    """Replace blocks with the finished models found under root."""
    blds = collection("Buildings")
    by_id = {b["id"]: b for b in data["buildings"]}
    placed = []
    for bid, path in find_models(root).items():
        b = by_id.get(bid)
        if not b:
            print(f"city3d: {path}: building {bid} is not in city.json, skipped")
            continue
        ob = import_model(path)
        if not ob:
            print(f"city3d: {path}: no mesh inside, skipped")
            continue
        cfg_path = os.path.join(os.path.dirname(path), "place.json")
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
        me = ob.data
        if "rotate_deg" in cfg:
            a = math.radians(cfg["rotate_deg"])
            for v in me.vertices:
                x, y = v.co.x, v.co.y
                v.co.x, v.co.y = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
        foot = [(x - b["x"], y - b["y"]) for x, y in b["footprint"]]
        if "scale" in cfg:
            k = cfg["scale"]
        else:
            want, have = diameter(foot), diameter([(v.co.x, v.co.y) for v in me.vertices])
            k = want / have if have and not 0.8 < want / have < 1.25 else 1.0
        xs = [v.co.x for v in me.vertices]
        ys = [v.co.y for v in me.vertices]
        zmin = min(v.co.z for v in me.vertices)
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        # land the model's box centre on the footprint's box centre
        fx = (min(p[0] for p in foot) + max(p[0] for p in foot)) / 2
        fy = (min(p[1] for p in foot) + max(p[1] for p in foot)) / 2
        off = cfg.get("offset", [0, 0, 0])
        gz = float(b.get("ground_z", 0.0))
        for v in me.vertices:
            v.co = Vector(((v.co.x - cx) * k + fx + off[0], (v.co.y - cy) * k + fy + off[1],
                           (v.co.z - zmin) * k + off[2] + gz))
        # the old block and any building:part blocks standing inside it
        ring = b["footprint"]
        for p in data["buildings"]:
            if p["id"] == bid or (p.get("part") and
                                  all(point_in((x, y), ring) or on_boundary((x, y), ring)
                                      for x, y in p["footprint"])):
                old = bpy.data.objects.get(obj_name(p["id"]))
                if old:
                    bpy.data.objects.remove(old)
        for c in list(ob.users_collection):
            c.objects.unlink(ob)
        blds.objects.link(ob)
        ob.name = me.name = obj_name(bid)
        ob.location = (b["x"], b["y"], 0)
        for key in ("name", "address", "type", "levels", "height", "roof"):
            ob[key] = b.get(key) or ""
        ob["osm_id"] = bid
        ob["scan"] = os.path.relpath(path, root)
        ob["geometry"] = "drone" if os.path.basename(path).lower().startswith("drone.") else "scan"
        placed.append(f"{ob.name} <- {ob['scan']} (scale {k:.3g})")
    for line in placed:
        print("city3d: placed", line)
    return placed


def mark_sources(city_json, coverage):
    """Write what is real and what is guessed onto each building object:
    shot_sides, invented_sides (sides or "roof" filled in by guess, at the
    user's choice), coverage status. They travel into the .glb as extras."""
    with open(city_json, encoding="utf-8") as f:
        data = json.load(f)
    with open(coverage, encoding="utf-8") as f:
        cov = json.load(f)
    whole = [b for b in data["buildings"] if not b.get("part")]
    for b in data["buildings"]:
        owner = b
        if b.get("part"):  # parts share the record of the building they stand in
            owner = next((w for w in whole
                          if all(point_in((x, y), w["footprint"]) or on_boundary((x, y), w["footprint"])
                                 for x, y in b["footprint"])), b)
        c = cov.get(str(owner["id"]))
        ob = bpy.data.objects.get(obj_name(b["id"]))
        if not (c and ob):
            continue
        ob["coverage"] = c.get("status", "none")
        ob["shot_sides"] = ",".join(c.get("sides", []))
        ob["invented_sides"] = ",".join(c.get("invented", []))


def main():
    a = args_after_dashes()
    os.makedirs(os.path.join(a.out, "buildings"), exist_ok=True)
    styles = ["real", "toon"] if a.style == "both" else [a.style]
    if a.from_blend:
        bpy.ops.wm.open_mainfile(filepath=a.from_blend)
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        with open(a.city_json, encoding="utf-8") as f:
            data = json.load(f)
        build(data, PALETTES[styles[0]], a.tile)
        bpy.context.scene["city3d_attribution"] = data.get("attribution", "")
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(
            os.path.join(a.out, "city.blend")))
    if a.scans:
        if not a.city_json:
            sys.exit("--scans needs city.json too (footprints and ids)")
        with open(a.city_json, encoding="utf-8") as f:
            data = json.load(f)
        if place_scans(data, a.scans):
            bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(
                os.path.join(a.out, "city.blend")))

    if a.coverage and a.city_json:
        mark_sources(a.city_json, a.coverage)
    blds = [o for o in bpy.data.collections["Buildings"].all_objects]
    land = [o for o in bpy.data.collections["Landscape"].all_objects]
    keys = ("geometry", "scan", "coverage", "shot_sides", "invented_sides")
    placement = [{"object": o.name, "osm_id": o.get("osm_id"),
                  "name": o.get("name", ""), "x": round(o.location.x, 2),
                  "y": round(o.location.y, 2), "z": round(o.location.z, 2),
                  **{k: o[k] for k in keys if k in o}}
                 for o in blds]
    with open(os.path.join(a.out, "placement.json"), "w", encoding="utf-8") as f:
        json.dump(placement, f, ensure_ascii=False, indent=1)
    # the source manifest: what in this map is real, from OSM, or invented
    count = lambda key, val: sum(p.get(key) == val for p in placement)
    manifest = {
        "attribution": bpy.context.scene.get("city3d_attribution")
        or "© OpenStreetMap contributors (ODbL)",
        "buildings": len(placement),
        "geometry": {g: count("geometry", g) for g in ("osm-block", "scan", "drone")},
        "with_invented_parts": [p["object"] for p in placement if p.get("invented_sides")],
        "landscape": "OpenStreetMap (roads, areas, trees), flat ground tiles",
        "rule": "Only the user's own photos/video/drone flights and open data; "
                "invented parts only with the user's consent, listed here.",
    }
    with open(os.path.join(a.out, "sources.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)

    for i, style in enumerate(styles):
        if i or a.from_blend:
            recolour(PALETTES[style])
        export_glb(os.path.join(a.out, f"landscape_{style}.glb"), land)
        os.makedirs(os.path.join(a.out, "tiles"), exist_ok=True)
        for tc in bpy.data.collections["Landscape"].children:
            export_glb(os.path.join(a.out, "tiles", f"T{tc.name[4:]}_{style}.glb"),
                       list(tc.all_objects))
        export_glb(os.path.join(a.out, f"buildings_{style}.glb"), blds)
        if not a.no_split:
            for o in blds:
                loc = o.location.copy()
                o.location = Vector((0, 0, 0))
                export_glb(os.path.join(a.out, "buildings", f"{o.name}_{style}.glb"), [o])
                o.location = loc
    if a.usd:
        bpy.ops.wm.usd_export(filepath=os.path.abspath(os.path.join(a.out, "city.usdc")),
                              selected_objects_only=False, export_custom_properties=True)
    print(f"city3d: {len(blds)} buildings, {len(land)} landscape objects -> {a.out}")


if __name__ == "__main__":
    main()
