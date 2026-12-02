"""Download Copernicus DEM GLO-30 and sample a terrain grid in city local metres.

Usage:
  python3 fetch_dem.py city/city.json --out city/terrain.json [--cell 20]
                       [--cache cache/dem] [--source glo30]

Writes terrain.json with a regular grid (local metres, origin = city origin) and
prints elevation range. The grid can be embedded into city.json as "terrain".
"""
from __future__ import annotations

import argparse, json, math, os, urllib.request
import numpy as np

try:
    import rasterio
    from rasterio.windows import from_bounds
except Exception as e:
    raise SystemExit("rasterio is required: pip install rasterio") from e

SOURCES = {
    "glo30": {
        "name": "Copernicus DEM GLO-30",
        "attribution": "Copernicus DEM GLO-30, © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018, provided under COPERNICUS by the European Union and ESA; all rights reserved.",
        "url_tpl": "https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif",
        "tile_deg": 1,
    },
    "glo90": {
        "name": "Copernicus DEM GLO-90",
        "attribution": "Copernicus DEM GLO-90, © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018, provided under COPERNICUS by the European Union and ESA; all rights reserved.",
        "url_tpl": "https://copernicus-dem-90m.s3.amazonaws.com/Copernicus_DSM_COG_30_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/Copernicus_DSM_COG_30_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif",
        "tile_deg": 1,
    },
}


def tile_name(lat, lon, src):
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return src["url_tpl"].format(ns=ns, lat=abs(int(math.floor(lat))), ew=ew, lon=abs(int(math.floor(lon))))


def ensure_tile(lat, lon, src, cache_dir):
    os.makedirs(cache_dir, exist_ok=True)
    url = tile_name(lat, lon, src)
    name = os.path.basename(url)
    path = os.path.join(cache_dir, name)
    if not os.path.exists(path):
        print(f"download {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "city3d-skill/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
            f.write(r.read())
    return path


def bbox_from_city(city, margin_m=100):
    lat0, lon0 = city.get("origin") or city["center"]
    k_lat = 111320.0
    k_lon = 111320.0 * math.cos(math.radians(lat0))
    xs, ys = [], []
    for b in city.get("buildings", []):
        for x, y in b.get("footprint", []):
            xs.append(x); ys.append(y)
    for a in city.get("areas", []):
        for x, y in a.get("polygon", []):
            xs.append(x); ys.append(y)
    for r in city.get("roads", []):
        for x, y in r.get("line", []):
            xs.append(x); ys.append(y)
    for t in city.get("trees", []):
        xs.append(t["x"]); ys.append(t["y"])
    if not xs:
        r = city.get("radius", 300) + margin_m
        return -r, -r, r, r, lat0, lon0, k_lat, k_lon
    return min(xs)-margin_m, min(ys)-margin_m, max(xs)+margin_m, max(ys)+margin_m, lat0, lon0, k_lat, k_lon


def sample_grid(city, src_key="glo30", cell_m=20, cache_dir="cache/dem"):
    src = SOURCES[src_key]
    min_x, min_y, max_x, max_y, lat0, lon0, k_lat, k_lon = bbox_from_city(city)
    # grid in local metres, aligned to cell_m from 0 for stability
    gx0 = math.floor(min_x / cell_m) * cell_m
    gy0 = math.floor(min_y / cell_m) * cell_m
    gx1 = math.ceil(max_x / cell_m) * cell_m
    gy1 = math.ceil(max_y / cell_m) * cell_m
    cols = int(round((gx1 - gx0) / cell_m)) + 1
    rows = int(round((gy1 - gy0) / cell_m)) + 1

    # determine needed tiles
    lats = [lat0 + gy0/k_lat, lat0 + gy1/k_lat]
    lons = [lon0 + gx0/k_lon, lon0 + gx1/k_lon]
    tile_lats = range(int(math.floor(min(lats))), int(math.floor(max(lats))) + 1)
    tile_lons = range(int(math.floor(min(lons))), int(math.floor(max(lons))) + 1)
    paths = [ensure_tile(la, lo, src, cache_dir) for la in tile_lats for lo in tile_lons]

    # sample
    xs = gx0 + np.arange(cols) * cell_m
    ys = gy0 + np.arange(rows) * cell_m
    grid = np.full((rows, cols), np.nan, dtype=np.float32)
    for path in paths:
        with rasterio.open(path) as ds:
            # sample all points that fall in this raster
            lons_s = lon0 + xs / k_lon
            lats_s = lat0 + ys / k_lat
            # rasterio.sample takes (lon,lat)
            pts = [(float(lo), float(la)) for la in lats_s for lo in lons_s]
            vals = np.array([v[0] for v in ds.sample(pts)], dtype=np.float32)
            vals = vals.reshape(rows, cols)
            nodata = ds.nodata
            if nodata is not None:
                vals = np.where(vals == nodata, np.nan, vals)
            # fill where nan
            mask = np.isnan(grid) & ~np.isnan(vals)
            grid[mask] = vals[mask]
    if np.isnan(grid).any():
        # nearest fill simple
        from numpy import nanmean
        m = nanmean(grid)
        grid = np.where(np.isnan(grid), m, grid)

    zmin, zmax = float(np.nanmin(grid)), float(np.nanmax(grid))
    return {
        "source": src["name"],
        "attribution": src["attribution"],
        "crs": "EPSG:4326+EGM2008",
        "cell_m": cell_m,
        "min_x": gx0, "min_y": gy0,
        "cols": cols, "rows": rows,
        "z_min": round(zmin, 2), "z_max": round(zmax, 2),
        "elevations": [[round(float(z), 2) for z in row] for row in grid],
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("city", help="city.json")
    ap.add_argument("--out", default="", help="terrain.json output (default: <city dir>/terrain.json)")
    ap.add_argument("--cell", type=float, default=20)
    ap.add_argument("--cache", default="", help="DEM tile cache dir (default: <city dir>/cache/dem)")
    ap.add_argument("--source", choices=list(SOURCES.keys()), default="glo30")
    args = ap.parse_args()
    city = json.load(open(args.city, encoding="utf-8"))
    city_dir = os.path.dirname(os.path.abspath(args.city))
    out = args.out or os.path.join(city_dir, "terrain.json")
    cache = args.cache or os.path.join(city_dir, "cache", "dem")
    terrain = sample_grid(city, args.source, args.cell, cache)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(terrain, f, ensure_ascii=False)
    print(f"terrain {terrain['cols']}x{terrain['rows']} cell={terrain['cell_m']}m z=[{terrain['z_min']}, {terrain['z_max']}] -> {out}")


if __name__ == "__main__":
    main()
