"""Add a home by its listing link, or save a home's listing details sent by the browser extension (signed in).

POST {url, note?, link_only: true}
     Watch a home by its Domain, realestate.com.au or Homely link. The street address, suburb and
     postcode are read from the link's own text (the page itself is never fetched). Domain and Homely
     links include the address; realestate.com.au listing links only give the suburb, so the address
     is filled in later, when the home is saved with the browser extension.

POST {address, suburb, postcode, property_type, bedrooms, bathrooms, parking, land_sqm,
      price_text, status, url, site, lat, lon}

Adds the home to the watchlist if it isn't there yet, then records the details in property_details,
the same file PropRadar lookups write, so the watchlist and the home's breakdown show them.
A new row is added only when something tracked changed, so the "for sale since ..." history works.
"""
import csv, io, json, os, re, secrets, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, announce_added, get_rows, get_csv, put_csv, store, touch

WL = 'data/watch/properties'
COLS = ['watch_id', 'checked_at', 'changed_at', 'address_entered', 'postcode_entered', 'note',
        'status', 'property_id', 'matched_address', 'suburb', 'postcode', 'property_type',
        'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'lat', 'lon', 'school_zone',
        'listing_status', 'propradar_url', 'locked_fields', 'message']
TRACKED = ['property_type', 'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'listing_status', 'propradar_url']
STATUS = {'for sale': 'on_market', 'under offer': 'under_offer', 'sold': 'sold'}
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


LINK_SITES = ('domain.com.au', 'realestate.com.au', 'homely.com.au')
# Words that end a street name. Words that are also common in suburb names (Hill, Park, Glen, Vale...) are left
# out, so "12 Park Street Box Hill" splits after "Street".
STREET_TYPES = set('''street st road rd avenue ave av court ct crescent cres cr drive dr place pl parade pde lane ln
    way close cl boulevard boulevarde bvd blvd terrace tce highway hwy circuit cct rise grove gr gve square sq walk
    track mews esplanade esp glade gardens gdns chase loop crest vista link mall retreat outlook promenade prom
    grange circle cir cove pathway quay wynd alley arcade bend brace brow concourse crossing dell entrance
    junction landing lookout meander nook pocket ramble reach ridgeway spur trail'''.split())


def _site(host):
    return next((d for d in LINK_SITES if host == d or host.endswith('.' + d)), '')


def parse_link(url):
    """What a listing link's own text says: {url, site, listing_key, address, suburb, postcode}, or None."""
    m = re.match(r'^https?://([^/?#]+)(/[^?#]*)?', str(url or '').strip(), re.I)
    if not m:
        return None
    host, path = m.group(1).lower(), (m.group(2) or '/').rstrip('/')
    site = _site(host)
    # listing paths only use letters, digits and - _ . + / ; anything else (quotes, &, |, %) is refused,
    # so the link is safe to hand to a command on the PC
    if not site or len(path) < 3 or not re.fullmatch(r'[A-Za-z0-9/_.+-]+', path) or not re.fullmatch(r'[a-z0-9.-]+', host):
        return None
    clean = f'https://{host}{path}'
    segs = [x for x in path.lower().split('/') if x]
    out = {'url': clean, 'site': site, 'listing_key': f'{site}:{path.lower()}', 'address': '', 'suburb': '', 'postcode': ''}
    ids = [x for x in re.findall(r'(?:^|-)(\d{5,})$', segs[-1])] if segs else []
    if site == 'homely.com.au' and segs and segs[-1].isdigit():
        ids = [segs[-1]]
    if ids:
        out['listing_key'] = f'{site}:{ids[0]}'
    # an address slug: "3-12-smith-street-richmond-vic-3121" (Domain and Homely)
    slug = next((x for x in segs if re.search(r'-vic-\d{4}(?:-\d+)?$', x)), '')
    if slug:
        mm = re.match(r'^(.*)-vic-(\d{4})', slug)
        words, out['postcode'] = mm.group(1).split('-'), mm.group(2)
        if words and words[0] in ('unit', 'apartment', 'apt', 'flat', 'shop', 'villa'):
            words = words[1:]
        nums = []
        while words and re.match(r'^\d+[a-z]?$', words[0]) and len(nums) < 2:
            nums.append(words.pop(0))
        cut = next((i for i, w in enumerate(words) if w in STREET_TYPES and i > 0), None)
        if nums and cut is not None:
            street = ' '.join(words[:cut + 1]).title()
            out['address'] = ('/'.join(nums) + ' ' + street)[:120]
            out['suburb'] = ' '.join(words[cut + 1:]).title()[:60]
        else:
            out['suburb'] = ' '.join(words).title()[:60] if not nums else ''
    # realestate.com.au listings: "property-house-vic-richmond-143456789" gives only the suburb
    mm = re.match(r'^property-[a-z+]+-vic-([a-z+-]+?)-\d{5,}$', segs[-1]) if segs else None
    if mm and not out['suburb']:
        out['suburb'] = re.sub(r'[-+]', ' ', mm.group(1)).title()[:60]
    return out


def _key(address):
    """'3/12 Rangeview Grove, Balwyn North VIC 3104' and '3/12 Rangeview Gr' both give '3/12 rangeview'."""
    a = str(address).lower().strip()
    a = re.sub(r'^(?:unit|apartment|apt|flat|villa|townhouse)\s+', '', a)
    a = re.sub(r'^(\d+[a-z]?)\s*,\s*(\d+)', r'\1/\2', a)   # "Unit 3, 12 Rangeview Grove" -> "3/12 rangeview grove"
    a = a.split(',')[0]
    a = re.sub(r'[^a-z0-9/ ]', ' ', a).split()
    return ' '.join(a[:2])


_WP = []


def _zone(lat, lon, previous):
    """Which school zone a map point is in (the app's zone boundaries), or '' when it isn't known."""
    if previous:
        return previous
    if not (lat and lon):
        return ''
    try:
        if not _WP:
            import importlib.util
            spec = importlib.util.spec_from_file_location('wp', os.path.join(os.path.dirname(HERE), 'lib', 'watch_properties.py'))
            mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
            _WP.append(mod)
        return _WP[0].zone_of(float(lon), float(lat))
    except Exception:
        return ''


def load_details():
    text = get_csv('property_details') or ''
    return list(csv.DictReader(io.StringIO(text))) if text else []


def save_details(rows):
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=COLS, extrasaction='ignore', lineterminator='\r\n')
    w.writeheader()
    for r in sorted(rows, key=lambda r: (r.get('watch_id', ''), r.get('changed_at', ''))):
        w.writerow(r)
    put_csv('property_details', out.getvalue())


def record_details(rows, wid, data, b, url, message, now, suburb='', postcode=''):
    """Add a property_details row for watched home `wid` (or just refresh the last one if nothing tracked
    changed). `b` holds property_type, bedrooms, bathrooms, parking, land_sqm, status, lat, lon."""
    postcode = postcode or data.get('postcode', '')
    mine = sorted([r for r in rows if r.get('watch_id') == wid and r.get('address_entered') == data['address']],
                  key=lambda r: r.get('changed_at', ''))
    last = next((r for r in reversed(mine) if r.get('status') == 'found'), None)
    lat, lon = _num(b.get('lat'), -45, -9), _num(b.get('lon'), 110, 155)
    new = {
        'watch_id': wid, 'checked_at': now, 'changed_at': now,
        'address_entered': data['address'], 'postcode_entered': data['postcode'], 'note': data.get('note', ''),
        'status': 'found', 'property_id': (last or {}).get('property_id', ''),
        'matched_address': f"{data['address']}, {suburb or data.get('suburb') or (last or {}).get('suburb', '')}, VIC, {postcode}".replace(', , ', ', '),
        'suburb': suburb or data.get('suburb') or (last or {}).get('suburb', ''), 'postcode': postcode,
        'property_type': _txt(b.get('property_type'), 30) or (last or {}).get('property_type', ''),
        'bedrooms': _int(b.get('bedrooms'), 0, 30), 'bathrooms': _int(b.get('bathrooms'), 0, 30),
        'parking': _int(b.get('parking'), 0, 30), 'land_sqm': _num(b.get('land_sqm'), 20, 200000),
        'lat': lat or (last or {}).get('lat', ''), 'lon': lon or (last or {}).get('lon', ''),
        'school_zone': _zone(lat, lon, (last or {}).get('school_zone', '')),
        'listing_status': STATUS.get(_txt(b.get('status'), 20).lower(), (last or {}).get('listing_status', '')),
        'propradar_url': url or (last or {}).get('propradar_url', ''),
        'locked_fields': '', 'message': _txt(message, 300),
    }
    for f in ('bedrooms', 'bathrooms', 'parking', 'land_sqm'):   # keep earlier values the page didn't show
        if not new[f] and last:
            new[f] = last.get(f, '')
    if last and all(str(last.get(f, '')) == str(new[f]) for f in TRACKED):
        last.update(checked_at=now, message=new['message'])
        for f in ('lat', 'lon', 'school_zone'):          # fill in what's newly known
            if not last.get(f) and new[f]:
                last[f] = new[f]
        return False, new
    rows.append(new)
    return True, new


def merge_dupes(db, rows_wl, keep, keys):
    """A home added by a link that had no street address, then found to be one already on the watchlist:
    fold that row into `keep` (it takes the link and note) and remove it. Returns the ids removed."""
    keys = {k for k in keys if k}
    gone = []
    for r in rows_wl:
        d = r['data']
        if r['id'] == keep['id'] or d.get('address') or d.get('listing_key') not in keys:
            continue
        kd = keep['data']
        if not kd.get('listing_key'):
            kd.update(url=d.get('url', ''), site=d.get('site', ''), listing_key=d['listing_key'])
        if d.get('note') and d['note'] not in kd.get('note', ''):
            kd['note'] = (kd.get('note', '') + ' ' + d['note']).strip()[:200]
        db.cmd('HSET', 'rows:' + WL, keep['id'], json.dumps(kd))
        db.cmd('HDEL', 'rows:' + WL, r['id'])
        gone.append(r['id'])
    if gone:
        rows_wl[:] = [r for r in rows_wl if r['id'] not in gone]
        rows = load_details()
        if any(x.get('watch_id') in gone for x in rows):
            save_details([x for x in rows if x.get('watch_id') not in gone])
    return gone


class handler(Base):
    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        b = self.body_json()
        if not isinstance(b, dict):
            return self.send(400, {'error': 'bad request'})
        if b.get('link_only'):
            return self.watch_link(b)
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
        rows_wl = get_rows(WL)
        link = parse_link(url) if url else None
        match = next((r for r in rows_wl if str(r['data'].get('postcode')) == postcode and _key(r['data'].get('address', '')) == k), None)
        if match is None and link:
            match = next((r for r in rows_wl if r['data'].get('listing_key') == link['listing_key']), None)
            if match and not match['data'].get('address'):   # added by link without a street address: fill it in
                match['data'].update(address=street[:120], postcode=postcode, suburb=suburb or match['data'].get('suburb', ''))
                db.cmd('HSET', 'rows:' + WL, match['id'], json.dumps(match['data']))
        elif link:   # already watched by address: fold in a copy added earlier by this listing's link
            merge_dupes(db, rows_wl, match, [link['listing_key']])
        added = match is None
        if added:
            wid = 'w' + secrets.token_hex(8)
            data = {'address': street[:120], 'postcode': postcode, 'suburb': suburb, 'note': '', 'added_at': now}
            if link:
                data.update(url=link['url'], site=link['site'], listing_key=link['listing_key'])
            db.cmd('HSET', 'rows:' + WL, wid, json.dumps(data))
            announce_added(wid, data)
        else:
            wid, data = match['id'], match['data']

        # 2. record the details
        rows = load_details()
        msg = f"Saved from {host or 'a listing'} with the browser extension" + (
            f"; price guide {_txt(b.get('price_text'), 60)}" if b.get('price_text') else '')
        changed, new = record_details(rows, wid, data, b, url, msg, now, suburb=suburb, postcode=postcode)
        save_details(rows)
        touch()
        self.send(200, {'watch_id': wid, 'added': added, 'changed': changed, 'address': data['address'],
                        'details': {f: new[f] for f in ('property_type', 'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'listing_status')}})

    def watch_link(self, b):
        link = parse_link(b.get('url'))
        if not link:
            return self.send(400, {'error': 'Paste a link to a home on Domain, realestate.com.au or Homely.'})
        rows = get_rows(WL)
        k = _key(link['address']) if link['address'] else None
        same = next((r for r in rows if r['data'].get('listing_key') == link['listing_key']
                     or (k and str(r['data'].get('postcode')) == link['postcode'] and _key(r['data'].get('address', '')) == k)), None)
        if same:
            return self.send(200, {'watch_id': same['id'], 'added': False, **link})
        wid = 'w' + secrets.token_hex(8)
        data = {**link, 'note': _txt(b.get('note'), 200), 'added_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
        store().cmd('HSET', 'rows:' + WL, wid, json.dumps(data))
        announce_added(wid, data)
        touch()
        self.send(200, {'watch_id': wid, 'added': True, **link})
