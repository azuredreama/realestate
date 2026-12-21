"""Look up the properties on the dashboard's watchlist in the PropRadar API, on a strict credit budget.

Usage: python3 -I watch_properties.py <watchlist_jsonl> <current_csv or -> <out_dir>

<watchlist_jsonl> is the dashboard's saved watchlist (collection data/watch/properties), one
JSON object per line with id and data {address, postcode, suburb?, note?}, as db_list as_file gives it.

On the free plan PropRadar gives, for one property, its address, type, bedrooms, bathrooms,
parking, land size, coordinates and whether it is on the market, withdrawn or sold.
Prices, valuations and sale details need a paid plan and are left blank.

Each (weekly) run:
  1. checks the free /v1/health call for the month's credits;
  2. for each NEW address: resolves it with /v1/properties/search (1 credit), then reads the
     property record (2 credits); new addresses go first. PropRadar holds only homes for sale
     or recently sold, so an address it doesn't hold is searched again every RESEARCH_DAYS
     (1 credit), which shows when the home is listed;
  3. re-reads a known property only when its last check is RECHECK_DAYS or more old, to see
     whether it has been listed, withdrawn or sold (2 credits);
  4. never lets the month's balance drop below RESERVE (run this AFTER propradar_suburbs.py).
It checks each property's coordinates against the 2027 Year 7 zones of Balwyn High School and
East Doncaster Secondary College (DataVic, embedded below).

It writes <out_dir>/property_details.csv: one row per property per change in what PropRadar
says, so the history of a listing's status is kept; an unchanged re-check only moves the
latest row's checked_at. Properties taken off the watchlist are dropped. Prints a summary;
exits 0 and writes nothing when there's nothing to do.

API key: on Vercel the key is read from the PROPRADAR_API_KEY setting and sent as X-API-Key. In the
Claude cloud environment that setting is absent and the network proxy adds the key instead. The key is
never printed.
"""
import csv, datetime, json, os, sys, urllib.error, urllib.parse, urllib.request

API = 'https://api.propradar.com.au/v1'
RESERVE = 6
RECHECK_DAYS = 14
DETAIL_COST = 2
SEARCH_COST = 1          # measured 2026-12-20; the real charge is read from /health afterwards
RESEARCH_DAYS = 28       # an address PropRadar doesn't hold (not for sale) is searched again this often
MAX_NEW_PER_RUN = 5

ZONES = json.loads('{"East Doncaster SC zone":[[145.196333,-37.777107],[145.152425,-37.756135],[145.145253,-37.767284],[145.150624,-37.795553],[145.168779,-37.799058],[145.196333,-37.777107]],"Balwyn High School zone":[[145.073613,-37.811897],[145.093289,-37.814253],[145.094921,-37.814448],[145.0962,-37.808098],[145.096356,-37.807247],[145.096483,-37.807072],[145.096607,-37.806868],[145.097033,-37.804034],[145.099808,-37.789855],[145.102822,-37.788732],[145.10062,-37.786244],[145.099299,-37.783032],[145.098899,-37.782062],[145.097837,-37.780964],[145.096348,-37.780147],[145.09428,-37.779726],[145.091523,-37.779755],[145.081561,-37.779862],[145.079959,-37.780185],[145.078612,-37.780971],[145.078369,-37.782457],[145.077955,-37.784301],[145.076572,-37.785918],[145.075518,-37.787109],[145.072781,-37.790126],[145.070462,-37.79261],[145.069919,-37.795351],[145.068964,-37.800303],[145.068612,-37.800295],[145.068347,-37.80156],[145.068496,-37.801573],[145.068104,-37.803568],[145.067715,-37.804389],[145.067092,-37.807565],[145.065979,-37.807432],[145.065905,-37.807628],[145.065752,-37.807812],[145.065513,-37.807971],[145.065358,-37.80818],[145.065279,-37.808365],[145.065209,-37.808738],[145.065107,-37.809315],[145.064401,-37.809232],[145.064112,-37.810759],[145.073613,-37.811897]]}')

COLS = ['watch_id', 'checked_at', 'changed_at', 'address_entered', 'postcode_entered', 'note',
        'status', 'property_id', 'matched_address', 'suburb', 'postcode', 'property_type',
        'bedrooms', 'bathrooms', 'parking', 'land_sqm', 'lat', 'lon', 'school_zone',
        'listing_status', 'propradar_url', 'locked_fields', 'message']
TRACKED = ['status', 'property_id', 'matched_address', 'property_type', 'bedrooms', 'bathrooms',
           'parking', 'land_sqm', 'school_zone', 'listing_status']


def call(path):
    headers = {'User-Agent': 'personal-market-tracker/1.0'}
    if os.environ.get('PROPRADAR_API_KEY'):
        headers['X-API-Key'] = os.environ['PROPRADAR_API_KEY']
    req = urllib.request.Request(API + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {'error': str(e)}


def credits():
    st, h = call('/health')
    if st != 200 or h.get('sandbox') or h.get('plan') in (None, 'sandbox'):
        return None
    q = h.get('quota') or {}
    return (q.get('remaining') or 0) + (q.get('topup_remaining') or 0)


def dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def inside(lon, lat, ring):
    hit = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def zone_of(lon, lat):
    try:
        lon, lat = float(lon), float(lat)
    except (TypeError, ValueError):
        return ''
    names = [z for z, ring in ZONES.items() if inside(lon, lat, ring)]
    return '; '.join(names) if names else 'Outside both zones'


def read_watchlist(path):
    items = []
    for line in open(path, encoding='utf-8'):
        if '{' not in line:
            continue
        try:
            o = json.loads(line[line.index('{'):])
        except ValueError:
            continue
        d = o.get('data') or {}
        addr = str(d.get('address') or '').strip()
        pc = ''.join(ch for ch in str(d.get('postcode') or '') if ch.isdigit())[:4]
        if o.get('id') and addr and len(pc) == 4:
            items.append({'id': str(o['id']), 'address': addr[:120], 'postcode': pc,
                          'suburb': str(d.get('suburb') or '').strip()[:60],
                          'note': str(d.get('note') or '').strip()[:200]})
    return items


def pick(matches, item):
    if not matches:
        return None
    sub = item['suburb'].upper()
    if sub:
        for m in matches:
            if (', ' + sub + ',') in str(m.get('address', '')).upper():
                return m
    street = item['address'].split(',')[0].strip().upper()
    for m in matches:
        if str(m.get('address', '')).upper().startswith(street + ','):
            return m
    return matches[0]


def detail_row(rec, item, stamp):
    attrs = rec.get('attributes') or {}
    geo = rec.get('geo') or {}
    lat = geo.get('lat', geo.get('latitude'))
    lon = geo.get('lng', geo.get('lon', geo.get('longitude')))
    locked = rec.get('locked_fields') or {}
    return {
        'status': 'found', 'property_id': rec.get('property_id', ''),
        'matched_address': dig(rec, 'address', 'full') or '',
        'suburb': dig(rec, 'address', 'suburb') or '', 'postcode': dig(rec, 'address', 'postcode') or '',
        'property_type': attrs.get('property_type') or '', 'bedrooms': attrs.get('bedrooms', ''),
        'bathrooms': attrs.get('bathrooms', ''), 'parking': attrs.get('parking', ''),
        'land_sqm': attrs.get('land_size_sqm', attrs.get('land_sqm', '')),
        'lat': lat if lat is not None else '', 'lon': lon if lon is not None else '',
        'school_zone': zone_of(lon, lat),
        'listing_status': dig(rec, 'listing', 'listing_status') or '',
        'propradar_url': dig(rec, '_links', 'web') or '',
        'locked_fields': len(locked) if isinstance(locked, dict) else '',
        'message': rec.get('locked_fields_note') or '',
    }


def main():
    if len(sys.argv) != 4:
        print(__doc__); sys.exit(2)
    wl_path, cur, out = sys.argv[1:]
    items = read_watchlist(wl_path)
    rows = []
    if cur != '-' and os.path.exists(cur):
        with open(cur, newline='', encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
    ids = {i['id'] for i in items}
    dropped = {r['watch_id'] for r in rows if r['watch_id'] not in ids}
    rows = [r for r in rows if r['watch_id'] in ids]
    last = {}
    for r in rows:
        if r['watch_id'] not in last or r['checked_at'] >= last[r['watch_id']]['checked_at']:
            last[r['watch_id']] = r

    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime('%Y-%m-%dT%H:%M:%SZ')

    def age_days(r):
        try:
            return (now - datetime.datetime.strptime(r['checked_at'], '%Y-%m-%dT%H:%M:%SZ').replace(
                tzinfo=datetime.timezone.utc)).days
        except (KeyError, ValueError):
            return 999

    todo_new, todo_re = [], []
    for it in items:
        r = last.get(it['id'])
        if r is None or r['address_entered'] != it['address'] or r['postcode_entered'] != it['postcode']:
            todo_new.append(it)
        elif r['status'] in ('not_found', 'error') and age_days(r) >= RESEARCH_DAYS:
            todo_new.append(it)
        elif r['status'] == 'found' and r['property_id'] and age_days(r) >= RECHECK_DAYS:
            todo_re.append((it, r))
    remaining = credits()          # the /health check is free: always read the real balance, so the app can show it
    if remaining is not None:
        print(f'CREDITS: {remaining}')
    if not todo_new and not todo_re and not dropped:
        print(f'NOTHING TO DO: {len(items)} watched, none new or due a re-check. No credits used'
              + (f'; {remaining} left this month.' if remaining is not None else '.')); return

    if (todo_new or todo_re) and remaining is None:
        print('SKIP: health check failed or not a live key. No credits used.')
        todo_new, todo_re = [], []
    spent, new_rows, notes = 0, [], []

    def afford(cost):
        return remaining is not None and remaining - spent - cost >= RESERVE

    for it in todo_new[:MAX_NEW_PER_RUN]:
        base = {'watch_id': it['id'], 'checked_at': stamp, 'changed_at': stamp,
                'address_entered': it['address'], 'postcode_entered': it['postcode'], 'note': it['note']}
        if not afford(SEARCH_COST + DETAIL_COST):
            notes.append(f"waiting for credits: {it['address']}"); continue
        street = it['address'].split(',')[0].strip()
        st, res = call('/properties/search?' + urllib.parse.urlencode({'address': street, 'postcode': it['postcode']}))
        spent += SEARCH_COST
        if st != 200 or res.get('sandbox'):
            new_rows.append({**base, 'status': 'error', 'message': f'Address search failed (HTTP {st})'}); continue
        m = pick(res.get('matches') or ([{'property_id': res['property_id'], 'address': ''}] if res.get('found') else []), it)
        if not m:
            prev = last.get(it['id'])
            if prev is not None and prev['status'] == 'not_found' and prev['address_entered'] == it['address']:
                prev['checked_at'] = stamp
                continue
            new_rows.append({**base, 'status': 'not_found',
                             'message': 'Not for sale or recently sold, so PropRadar has no record yet. '
                                        'Searched again every 4 weeks; a listing will show here.'})
            continue
        st, rec = call('/properties/' + urllib.parse.quote(str(m['property_id'])))
        spent += DETAIL_COST
        if st != 200 or rec.get('sandbox'):
            new_rows.append({**base, 'status': 'error', 'property_id': m['property_id'],
                             'matched_address': m.get('address', ''), 'message': f'Property lookup failed (HTTP {st})'})
            continue
        new_rows.append({**base, **detail_row(rec, it, stamp)})
    for it in todo_new[MAX_NEW_PER_RUN:]:
        notes.append(f"next run: {it['address']}")

    for it, r in todo_re:
        if not afford(DETAIL_COST):
            notes.append(f"re-check postponed (credits): {it['address']}"); continue
        st, rec = call('/properties/' + urllib.parse.quote(r['property_id']))
        spent += DETAIL_COST
        if st != 200 or rec.get('sandbox'):
            notes.append(f"re-check failed (HTTP {st}): {it['address']}"); continue
        d = detail_row(rec, it, stamp)
        if all(str(r.get(k, '')) == str(d.get(k, '')) for k in TRACKED):
            r['checked_at'] = stamp
            r['note'] = it['note']
        else:
            new_rows.append({**r, **d, 'checked_at': stamp, 'changed_at': stamp, 'note': it['note']})

    if (todo_new or todo_re) and remaining is not None:
        after = credits()
        if after is not None:
            spent = remaining - after
            print(f'CREDITS: {after}')
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'property_details.csv'), 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=COLS, extrasaction='ignore')
        w.writeheader()
        for r in sorted(rows + new_rows, key=lambda r: (r['watch_id'], r['changed_at'])):
            w.writerow(r)
    print(f'UPDATED: {len(new_rows)} new rows, {len(dropped)} removed properties dropped, '
          f'{spent} credits used' + (f', about {remaining - spent} left this month.' if remaining is not None else
                                     ' (credit balance unknown: the PropRadar health check failed).'))
    for n in notes:
        print('  ' + n)


if __name__ == '__main__':
    main()
