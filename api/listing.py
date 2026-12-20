"""Save a home's listing details sent by the browser extension (signed in).

POST {address, suburb, postcode, property_type, bedrooms, bathrooms, parking, land_sqm,
      price_text, status, url, site, lat, lon}

Adds the home to the watchlist if it isn't there yet, then records the details in property_details,
the same file PropRadar lookups write, so the watchlist and the home's breakdown show them.
A new row is added only when something tracked changed, so the "for sale since ..." history works.
"""
import csv, io, json, os, re, secrets, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, announce_added, get_rows, get_csv, put_csv, store

WL = 'data/watch/properties'
COLS = ['watch_id', 'checked_at', 'changed_at', 'address_entered', 'postcode_entered', 'note',
        'status', 'property_id', 'matched_address', 'suburb', 'postcode', 'property_type',
        'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'lat', 'lon', 'school_zone',
        'listing_status', 'propradar_url', 'locked_fields', 'message']
TRACKED = ['property_type', 'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'listing_status', 'propradar_url']
STATUS = {'for sale': 'on_market', 'sold': 'sold'}
SITES = ('domain.com.au', 'realestate.com.au', 'realestateview.com.au', 'homely.com.au',
         'onthehouse.com.au', 'allhomes.com.au', 'view.com.au')


def _txt(v, n):
    return re.sub(r'\s+', ' ', str(v or '')).strip()[:n]


def _int(v, lo, hi):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ''
    return str(int(x)) if lo <= x <= hi else ''


def _num(v, lo, hi):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ''
    return f'{x:g}' if lo <= x <= hi else ''


def _key(address):
    """'3/12 Rangeview Grove, Balwyn North VIC 3104' and '3/12 Rangeview Gr' both give '3/12 rangeview'."""
    a = str(address).lower().strip()
    a = re.sub(r'^(?:unit|apartment|apt|flat|villa|townhouse)\s+', '', a)
    a = re.sub(r'^(\d+[a-z]?)\s*,\s*(\d+)', r'\1/\2', a)   # "Unit 3, 12 Rangeview Grove" -> "3/12 rangeview grove"
    a = a.split(',')[0]
    a = re.sub(r'[^a-z0-9/ ]', ' ', a).split()
    return ' '.join(a[:2])


def _zone(lat, lon, previous):
    if previous:
        return previous
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location('wp', os.path.join(os.path.dirname(HERE), 'lib', 'watch_properties.py'))
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        return mod.zone_of(float(lon), float(lat)) if lat and lon else ''
    except Exception:
        return ''


class handler(Base):
    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        b = self.body_json()
        if not isinstance(b, dict):
            return self.send(400, {'error': 'bad request'})
        address = _txt(b.get('address'), 160)
        postcode = re.sub(r'\D', '', str(b.get('postcode') or ''))[:4]
        if not postcode:
            m = re.search(r'\b(3\d{3})\b', address)
            postcode = m.group(1) if m else ''
        if not re.search(r'\d', address) or len(postcode) != 4:
            return self.send(400, {'error': "Couldn't tell this listing's street address and postcode."})
        url = str(b.get('url') or '')
        host = re.sub(r'^www\.', '', (re.match(r'^https://([^/]+)/', url) or [None, ''])[1])
        if not host.endswith(SITES):
            url = ''
        street = re.sub(r'^(?:unit|apartment|apt|flat)\s+(\d+[A-Za-z]?)\s*,\s*(\d+)', r'\1/\2', address, flags=re.I).split(',')[0].strip()
        suburb = _txt(b.get('suburb'), 60)

        # 1. find the home on the watchlist, or add it
        db, now = store(), time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        k = _key(street)
        match = next((r for r in get_rows(WL) if str(r['data'].get('postcode')) == postcode and _key(r['data'].get('address', '')) == k), None)
        added = match is None
        if added:
            wid = 'w' + secrets.token_hex(8)
            data = {'address': street[:120], 'postcode': postcode, 'suburb': suburb, 'note': '', 'added_at': now}
            db.cmd('HSET', 'rows:' + WL, wid, json.dumps(data))
            announce_added(wid, data)
        else:
            wid, data = match['id'], match['data']

        # 2. record the details
        text = get_csv('property_details') or ''
        rows = list(csv.DictReader(io.StringIO(text))) if text else []
        mine = sorted([r for r in rows if r.get('watch_id') == wid and r.get('address_entered') == data['address']],
                      key=lambda r: r.get('changed_at', ''))
        last = next((r for r in reversed(mine) if r.get('status') == 'found'), None)
        lat, lon = _num(b.get('lat'), -45, -9), _num(b.get('lon'), 110, 155)
        new = {
            'watch_id': wid, 'checked_at': now, 'changed_at': now,
            'address_entered': data['address'], 'postcode_entered': data['postcode'], 'note': data.get('note', ''),
            'status': 'found', 'property_id': (last or {}).get('property_id', ''),
            'matched_address': f"{data['address']}, {suburb or data.get('suburb') or (last or {}).get('suburb', '')}, VIC, {postcode}".replace(', , ', ', '), 'suburb': suburb or (last or {}).get('suburb', ''), 'postcode': postcode,
            'property_type': _txt(b.get('property_type'), 30) or (last or {}).get('property_type', ''),
            'bedrooms': _int(b.get('bedrooms'), 0, 30), 'bathrooms': _int(b.get('bathrooms'), 0, 30),
            'parking': _int(b.get('parking'), 0, 30), 'land_sqm': _num(b.get('land_sqm'), 20, 200000),
            'lat': lat or (last or {}).get('lat', ''), 'lon': lon or (last or {}).get('lon', ''),
            'school_zone': _zone(lat, lon, (last or {}).get('school_zone', '')),
            'listing_status': STATUS.get(_txt(b.get('status'), 20).lower(), (last or {}).get('listing_status', '')),
            'propradar_url': url or (last or {}).get('propradar_url', ''),
            'locked_fields': '', 'message': f"Saved from {host or 'a listing'} with the browser extension"
                                             + (f"; price guide {_txt(b.get('price_text'), 60)}" if b.get('price_text') else ''),
        }
        # keep earlier values the page didn't show
        for f in ('bedrooms', 'bathrooms', 'parking', 'land_sqm'):
            if not new[f] and last:
                new[f] = last.get(f, '')
        if last and all(str(last.get(f, '')) == str(new[f]) for f in TRACKED):
            last.update(checked_at=now, message=new['message'])
            changed = False
        else:
            rows.append(new)
            changed = True
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=COLS, extrasaction='ignore', lineterminator='\r\n')
        w.writeheader()
        for r in sorted(rows, key=lambda r: (r.get('watch_id', ''), r.get('changed_at', ''))):
            w.writerow(r)
        put_csv('property_details', out.getvalue())
        self.send(200, {'watch_id': wid, 'added': added, 'changed': changed, 'address': data['address'],
                        'details': {f: new[f] for f in ('property_type', 'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'listing_status')}})
