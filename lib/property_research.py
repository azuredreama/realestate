"""Free background research on each watched property from Victoria's official open map data.

Usage: python3 -I property_research.py <watchlist_jsonl> <current_csv or -> <out_dir>

<watchlist_jsonl> is the dashboard's saved watchlist (collection data/watch/properties), one JSON
object per line with id and data {address, postcode, suburb?, note?}, as db_list as_file gives it.

For each watched address, from the Vicmap open data service (opendata.maps.vic.gov.au, free, no key):
  - the official address match and its location (Vicmap Address)
  - the land parcel's outline and area (Vicmap Property)
  - planning zone and every planning overlay on the block, with flood-related overlays
    (SBO, LSIO, FO, UFZ) called out, and the distance to the nearest one within 500 m
  - recorded historic flood extents, bushfire prone area and Victorian Heritage Register sites on the block
  - the 2027 Year 7 school zone (Balwyn High School or East Doncaster Secondary College, from DataVic)
  - the nearest schools, childcare, parks, hospitals and libraries (Vicmap Features of Interest)
  - the streets around it, for the map (Vicmap Transport)
Writes <out_dir>/property_research.csv: one row per watched address (the newest research).
An address already researched is looked up again after REFRESH_DAYS. Needs shapely (pip install shapely).
"""
import csv, datetime, json, math, os, re, sys, urllib.parse, urllib.request
from shapely.geometry import shape, Point
from shapely.ops import unary_union
import shapely

WFS = 'https://opendata.maps.vic.gov.au/geoserver/wfs?'
REFRESH_DAYS = 28
FLOOD = ('SBO', 'LSIO', 'FO', 'UFZ', 'RFO')
ZONES = json.loads('{"East Doncaster SC zone":[[145.196333,-37.777107],[145.152425,-37.756135],[145.145253,-37.767284],[145.150624,-37.795553],[145.168779,-37.799058],[145.196333,-37.777107]],"Balwyn High School zone":[[145.073613,-37.811897],[145.093289,-37.814253],[145.094921,-37.814448],[145.0962,-37.808098],[145.096356,-37.807247],[145.096483,-37.807072],[145.096607,-37.806868],[145.097033,-37.804034],[145.099808,-37.789855],[145.102822,-37.788732],[145.10062,-37.786244],[145.099299,-37.783032],[145.098899,-37.782062],[145.097837,-37.780964],[145.096348,-37.780147],[145.09428,-37.779726],[145.091523,-37.779755],[145.081561,-37.779862],[145.079959,-37.780185],[145.078612,-37.780971],[145.078369,-37.782457],[145.077955,-37.784301],[145.076572,-37.785918],[145.075518,-37.787109],[145.072781,-37.790126],[145.070462,-37.79261],[145.069919,-37.795351],[145.068964,-37.800303],[145.068612,-37.800295],[145.068347,-37.80156],[145.068496,-37.801573],[145.068104,-37.803568],[145.067715,-37.804389],[145.067092,-37.807565],[145.065979,-37.807432],[145.065905,-37.807628],[145.065752,-37.807812],[145.065513,-37.807971],[145.065358,-37.80818],[145.065279,-37.808365],[145.065209,-37.808738],[145.065107,-37.809315],[145.064401,-37.809232],[145.064112,-37.810759],[145.073613,-37.811897]]}')
ROAD_TYPES = {'ST': 'STREET', 'RD': 'ROAD', 'AVE': 'AVENUE', 'AV': 'AVENUE', 'CT': 'COURT', 'CRES': 'CRESCENT',
              'CR': 'CRESCENT', 'DR': 'DRIVE', 'PDE': 'PARADE', 'PL': 'PLACE', 'GR': 'GROVE', 'GRV': 'GROVE',
              'CL': 'CLOSE', 'TCE': 'TERRACE', 'HWY': 'HIGHWAY', 'BVD': 'BOULEVARD', 'BLVD': 'BOULEVARD',
              'LA': 'LANE', 'LN': 'LANE', 'WY': 'WAY', 'SQ': 'SQUARE', 'CIRC': 'CIRCUIT', 'CCT': 'CIRCUIT',
              'ESP': 'ESPLANADE', 'RISE': 'RISE', 'WALK': 'WALK', 'MEWS': 'MEWS'}
ALL_TYPES = set(ROAD_TYPES.values())
NEARBY = [  # label, feature_type, feature_subtype or None, how many
    ('Primary school', 'education centre', 'primary school', 3),
    ('Secondary school', 'education centre', 'secondary school', 3),
    ('Childcare / kinder', 'care facility', 'child care', 2),
    ('Playground', 'recreational resource', 'playground', 1),
    ('Library', 'cultural centre', 'library', 1),
    ('Hospital', 'hospital', None, 1),
]
COLS = ['watch_id', 'checked_at', 'address_entered', 'postcode_entered', 'status', 'vicmap_address',
        'other_addresses', 'lat', 'lon', 'council', 'land_sqm', 'lot_coords', 'zone_code', 'zone_description',
        'overlays', 'flood_overlay_on_lot', 'nearest_flood_overlay', 'nearest_flood_overlay_m',
        'flood_history_on_lot', 'bushfire_prone', 'heritage_register', 'school_zone', 'nearby',
        'nearby_flood_coords', 'roads', 'message']


def wfs(layer, cql, count=200, props=None):
    q = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'outputFormat': 'application/json',
         'srsName': 'EPSG:4326', 'typeNames': 'open-data-platform:' + layer, 'count': count, 'cql_filter': cql}
    req = urllib.request.Request(WFS + urllib.parse.urlencode(q), headers={'User-Agent': 'personal-market-tracker/1.0'})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.load(r).get('features', [])


def q(s):
    return "'" + re.sub(r"[^A-Z0-9 \-']", '', s.upper()).replace("'", "''") + "'"


def parse_address(addr):
    """'1/8 Bristol Rd, Pascoe Vale' -> unit, number, suffix, road name, road type."""
    a = addr.split(',')[0].upper().strip()
    a = re.sub(r'^(UNIT|APT|APARTMENT|FLAT|SHOP)\s+', '', a)
    m = re.match(r'^(?:(\d+)[A-Z]?\s*/\s*)?(\d+)([A-Z]?)\s+(.+)$', a)
    if not m:
        return None
    unit, num, suf, rest = m.groups()
    words = re.sub(r'[^A-Z \-\']', ' ', rest).split()
    rtype = None
    if words and (words[-1] in ROAD_TYPES or words[-1] in ALL_TYPES):
        rtype = ROAD_TYPES.get(words[-1], words[-1]); words = words[:-1]
    if not words:
        return None
    return {'unit': int(unit) if unit else None, 'num': int(num), 'suffix': suf or '', 'road': ' '.join(words), 'type': rtype}


def metres(lat0):
    kx, ky = 111320 * math.cos(math.radians(lat0)), 110574
    return (lambda g: shapely.transform(g, lambda c: c * [kx, ky])), (lambda g: shapely.transform(g, lambda c: c / [kx, ky]))


def zone_of(pt):
    names = [z for z, ring in ZONES.items() if shape({'type': 'Polygon', 'coordinates': [ring]}).contains(pt)]
    return '; '.join(names) if names else 'Outside both zones'


def as_point(geom):
    g = shape(geom)
    return g if g.geom_type == 'Point' else g.representative_point()


def coords_text(geom, nd=6):
    polys = [geom] if geom.geom_type == 'Polygon' else list(getattr(geom, 'geoms', []))
    return '|'.join(';'.join(f'{x:.{nd}f} {y:.{nd}f}' for x, y in p.exterior.coords) for p in polys if p.geom_type == 'Polygon')


def research(it):
    p = parse_address(it['address'])
    if not p:
        return {'status': 'not_found', 'message': 'Could not read a street number and street name from the address.'}
    cql = f"postcode={q(it['postcode'])} AND road_name={q(p['road'])} AND house_number_1={p['num']}"
    if p['type']:
        cql += f" AND road_type={q(p['type'])}"
    found = wfs('address', cql, 50)
    exact = [f for f in found if (f['properties'].get('house_suffix_1') or '') == p['suffix']
             and (p['unit'] is None or f['properties'].get('blg_unit_id_1') == p['unit'])]
    if p['unit'] is None:
        exact = [f for f in exact if not f['properties'].get('blg_unit_id_1')] or exact
    exact.sort(key=lambda f: f['properties'].get('is_primary') != 'Y')
    if not exact:
        return {'status': 'not_found', 'message': 'No match on the Victorian address register. Check the street number, street name and postcode.'}
    a = exact[0]; ap = a['properties']
    others = sorted({f['properties']['ezi_address'] for f in found} - {ap['ezi_address']})
    pt = as_point(a['geometry']); lon, lat = pt.x, pt.y
    toM, toD = metres(lat)
    out = {'status': 'found', 'vicmap_address': ap.get('ezi_address', ''), 'other_addresses': '; '.join(others[:6]),
           'lat': f'{lat:.6f}', 'lon': f'{lon:.6f}', 'school_zone': zone_of(pt)}
    lots = wfs('v_property_mp', f"prop_pfi={q(str(ap.get('property_pfi') or ''))}", 10) if ap.get('property_pfi') else []
    if not lots:
        lots = wfs('v_property_mp', f'INTERSECTS(geom,SRID=4326;{pt.wkt})', 5)
    lot = unary_union([shape(f['geometry']) for f in lots]) if lots else pt.buffer(0.00005)
    if lots:
        out['land_sqm'] = round(toM(lot).area)
        out['lot_coords'] = coords_text(lot)
    inner = toD(toM(lot).buffer(-1.0)) if lots else pt
    if inner.is_empty:
        inner = pt
    w = f'INTERSECTS(geom,SRID=4326;{shapely.set_precision(inner, 1e-7).wkt})'
    zs = wfs('plan_zone', w, 10)
    if zs:
        out['zone_code'] = '; '.join(sorted({z['properties']['zone_code'] for z in zs}))
        out['zone_description'] = '; '.join(sorted({z['properties']['zone_description'].capitalize() for z in zs}))
        out['council'] = (zs[0]['properties'].get('lga') or '').title()
    ov = wfs('plan_overlay', w, 50)
    codes = sorted({(o['properties']['zone_code'], o['properties']['zone_description'].capitalize()) for o in ov})
    out['overlays'] = '; '.join(f'{c}|{d}' for c, d in codes)
    out['flood_overlay_on_lot'] = '; '.join(c for c, _ in codes if c.startswith(FLOOD)) or 'None'
    d = 0.006  # about 500 m
    bb = f"BBOX(geom,{lon - d},{lat - d},{lon + d},{lat + d},'EPSG:4326')"
    near = [f for f in wfs('plan_overlay', bb, 300) if str(f['properties'].get('zone_code', '')).startswith(FLOOD)]
    lotM = toM(lot)
    best = None
    for f in near:
        g = shape(f['geometry']); dist = lotM.distance(toM(g))
        if best is None or dist < best[0]:
            best = (dist, f['properties']['zone_code'], g)
    if best:
        out['nearest_flood_overlay'] = best[1]; out['nearest_flood_overlay_m'] = round(best[0])
        clip = best[2].intersection(Point(lon, lat).buffer(d)).simplify(0.00002)
        out['nearby_flood_coords'] = coords_text(clip, 5)[:20000]
    else:
        out['nearest_flood_overlay'] = 'None within 500 m'
    out['flood_history_on_lot'] = len(wfs('vic_flood_history_public', w, 20))
    out['bushfire_prone'] = 'Yes' if wfs('bushfire_prone_area', w, 1) else 'No'
    out['heritage_register'] = '; '.join(sorted({h['properties'].get('site_name') or h['properties'].get('vhr_num') or '' for h in wfs('heritage_register', w, 10)})) or 'None'
    rd = 0.0035  # streets for the map, about 300 m around
    roads = {}
    for f in wfs('tr_road', f"BBOX(geom,{lon - rd},{lat - rd},{lon + rd},{lat + rd},'EPSG:4326')", 400):
        g = shape(f['geometry']).intersection(Point(lon, lat).buffer(rd * 1.2)).simplify(0.00003)
        lines = [g] if g.geom_type == 'LineString' else [x for x in getattr(g, 'geoms', []) if x.geom_type == 'LineString']
        nm = f['properties'].get('ezi_road_name_label') or ''
        for ln in lines:
            if len(ln.coords) > 1:
                roads.setdefault(nm, []).append(';'.join(f'{x:.5f} {y:.5f}' for x, y in ln.coords))
    out['roads'] = '#'.join(f"{nm}~{'|'.join(ls)}" for nm, ls in roads.items())[:30000]
    d2 = 0.03  # about 2.5 km
    pois = wfs('foi_point', f"BBOX(geom,{lon - d2},{lat - d2},{lon + d2},{lat + d2},'EPSG:4326')", 3000)
    nearby = []
    ptM = toM(pt)
    for label, ft, sub, n in NEARBY:
        c = [f for f in pois if f['properties'].get('feature_type') == ft and (sub is None or f['properties'].get('feature_subtype') == sub) and f.get('geometry')]
        seen, rows = set(), []
        for f in sorted(c, key=lambda f: ptM.distance(toM(as_point(f['geometry'])))):
            nm = (f['properties'].get('name') or '').title()
            if nm in seen:
                continue
            seen.add(nm); g = as_point(f['geometry'])
            rows.append({'kind': label, 'name': nm, 'm': round(ptM.distance(toM(g))), 'lon': round(g.x, 5), 'lat': round(g.y, 5)})
            if len(rows) == n:
                break
        nearby += rows
    out['nearby'] = json.dumps(nearby, separators=(',', ':'))
    return out


def read_watchlist(path):
    items = []
    for line in open(path, encoding='utf-8'):
        if '{' not in line:
            continue
        try:
            o = json.loads(line[line.index('{'):])
        except ValueError:
            continue
        dd = o.get('data') or {}
        addr = str(dd.get('address') or '').strip()
        pc = ''.join(ch for ch in str(dd.get('postcode') or '') if ch.isdigit())[:4]
        if o.get('id') and addr and len(pc) == 4:
            items.append({'id': str(o['id']), 'address': addr[:120], 'postcode': pc})
    return items


def main():
    if len(sys.argv) != 4:
        print(__doc__); sys.exit(2)
    wl, cur, out = sys.argv[1:]
    items = read_watchlist(wl)
    old = {}
    if cur != '-' and os.path.exists(cur):
        with open(cur, newline='', encoding='utf-8') as f:
            old = {r['watch_id']: r for r in csv.DictReader(f)}
    now = datetime.datetime.now(datetime.timezone.utc); stamp = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    rows, done, failed = [], 0, 0
    for it in items:
        r = old.get(it['id'])
        fresh = r and r['address_entered'] == it['address'] and r['postcode_entered'] == it['postcode'] and r['status'] == 'found'
        if fresh:
            try:
                age = (now - datetime.datetime.strptime(r['checked_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)).days
            except ValueError:
                age = 999
            if age < REFRESH_DAYS:
                rows.append(r); continue
        base = {'watch_id': it['id'], 'checked_at': stamp, 'address_entered': it['address'], 'postcode_entered': it['postcode']}
        try:
            rows.append({**base, **research(it)}); done += 1
        except Exception as e:
            failed += 1
            rows.append(r if r else {**base, 'status': 'error', 'message': f'Lookup failed: {type(e).__name__}'})
            print(f"  FAILED {it['address']}: {e}")
    if not done and len(rows) == len(old) and not failed:
        print(f'NOTHING TO DO: {len(items)} watched, all researched in the last {REFRESH_DAYS} days.'); return
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'property_research.csv'), 'w', newline='', encoding='utf-8') as f:
        wr = csv.DictWriter(f, fieldnames=COLS, extrasaction='ignore'); wr.writeheader()
        for r in rows:
            wr.writerow(r)
    print(f'UPDATED: {done} researched, {failed} failed, {len(rows)} watched.')


if __name__ == '__main__':
    main()
