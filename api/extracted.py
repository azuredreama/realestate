"""POST /api/extracted: import data extracted from listing pages you saved (collated.json from your HTML extractor). Signed in.

POST the collated JSON: {sources: [...], suburbs: {...}, properties: [{address, suburb, postcode, property_type,
bedrooms, bathrooms, car_spaces, land_size, land_unit, events: [{channel, status, url, price_text, price_min,
price_max, sold_date, source_file, ...}]}]}

  1. every sold result and for-sale listing goes into "Sales you've collected" (data/sales/rows)
  2. a home that's on your watchlist (same street address and postcode, or the same listing link) gets its
     type, rooms, land size, sale status, listing link and latest price guide or sold price recorded, the same
     way as saving it with the browser extension
  3. suburb figures (medians, days to sell, sales, rents, yields; Domain's clearance rates, entry and luxury prices,
     sales by year and who lives there) are kept in the rea_suburb_stats dataset

Only the fields listed here are kept; descriptions, agents and anything else are ignored.
"""
import csv, io, json, os, re, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, get_csv, get_rows, put_csv, store, touch
from listing import (WL, _int, _key, _zone, _num, _txt, load_details, merge_dupes, parse_link, record_details, save_details)

SALES = 'data/sales/rows'
MONTHS = {m: i for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'], 1)}
NO_OWN_LAND = ('unit', 'apartment', 'flat', 'studio')     # their land size is usually the whole block's
SUBURB_COLS = ['suburb_key', 'suburb', 'postcode', 'site', 'source', 'channel', 'property_type', 'bedrooms', 'year',
               'median_price', 'price_period', 'data_period', 'growth_12m_pct', 'available_past_month', 'sold_12m',
               'sales_12m', 'median_days_on_market', 'interested', 'rental_yield_pct', 'leased_12m',
               'demand_change_12m_pct', 'auction_clearance_pct', 'median_rent_weekly', 'entry_level_price',
               'luxury_level_price', 'population', 'owners_pct', 'renters_pct', 'families_pct', 'avg_age_band',
               'region', 'council_area', 'page_saved_at', 'imported_at']
SALE_METHOD = {'auction': 'auction', 'private_treaty': 'private', 'private': 'private'}
METHOD_WORDS = {'auction': 'auction', 'private_treaty': 'private sale', 'expression_of_interest': 'expressions of interest',
                'tender': 'tender', 'set_date_sale': 'set date sale'}


def _date(v):
    """'05 Dec 2026' or '2026-12-05' -> '2026-12-05'; anything else -> ''."""
    v = str(v or '').strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', v):
        return v
    m = re.fullmatch(r'(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})', v)
    if m and m.group(2).lower() in MONTHS:
        return f'{m.group(3)}-{MONTHS[m.group(2).lower()]:02d}-{int(m.group(1)):02d}'
    return ''


def _v(v, n=40):
    """Like _txt, but keeps 0 (a 0% change is a figure, not a blank)."""
    return '' if v is None or isinstance(v, (dict, list)) else _txt(str(v), n)


def _n(v):
    """'3' -> 3, '' -> None (the page stores numbers)."""
    try:
        return round(float(v)) if v != '' else None
    except (TypeError, ValueError):
        return None


def _slug(v):
    return re.sub(r'^-|-$', '', re.sub(r'[^a-z0-9]+', '-', str(v).lower()))[:90]


def _url(v):
    v = str(v or '').strip()
    return v if re.fullmatch(r'https://(www\.)?(realestate|domain|homely)\.com\.au/[A-Za-z0-9/_.+,%-]*', v) and len(v) <= 400 else ''


def _land(p):
    if str(p.get('property_type') or '').strip().lower() in NO_OWN_LAND:
        return ''
    size, unit = _num(p.get('land_size'), 1, 10_000_000), str(p.get('land_unit') or '').lower()
    if not size:
        return ''
    sqm = float(size) * (10000 if unit.startswith('ha') else 4046.86 if unit.startswith('ac') else 1)
    return _num(sqm, 20, 200000)


def _src(e, sources):
    """The saved page an event came from (older files say source_file, newer ones seen_in)."""
    f = e.get('source_file') or ((e.get('seen_in') or [None])[-1] if isinstance(e.get('seen_in'), list) else None)
    return sources.get(str(f), {})


def _method(e):
    return str(e.get('sale_method') or e.get('sale_method_hint') or '')


def _day(v):
    """'2026-07-29T15:28:07' -> '29 Jul 2026'."""
    d = _date(str(v or '')[:10])
    return time.strftime('%d %b %Y', time.strptime(d, '%Y-%m-%d')).lstrip('0') if d else ''


def _lower(v):
    return str(v or '').strip().lower()


def _pdf_url(v):
    """A Statement of Information PDF on the listing sites' own file hosts, or ''."""
    v = str(v or '').strip()
    return v if len(v) <= 400 and re.fullmatch(
        r'https://([a-z0-9-]+\.)*(domainstatic\.com\.au|reastatic\.net|realestate\.com\.au|domain\.com\.au)/[A-Za-z0-9/_.+,%=-]*\.pdf', v) else ''


def _soi(events):
    """The agent's Statement of Information: its PDF link and the indicative price, from the newest saved listing that has them."""
    url = next((u for u in (_pdf_url(e.get('soi_url')) for e in events) if u), '')
    stmt = next((s for s in (_txt(str(e.get('price_statement') or '').replace('*', ''), 120) for e in events) if s), '')
    if not url and not stmt:
        return None
    site = next((_txt(e.get('site'), 40) for e in events if url and _pdf_url(e.get('soi_url')) == url), '')
    return {'url': url, 'statement': stmt, 'from': site}


def _agency(events):
    """The selling agency and its agents, from the newest saved listing that names them."""
    for e in events:
        name = _txt(e.get('agency'), 80)
        if not name:
            continue
        titles = e.get('agent_titles') if isinstance(e.get('agent_titles'), dict) else {}
        agents = []
        for a in (e.get('agents') or [])[:6]:
            n = _txt(a.get('name') if isinstance(a, dict) else a, 60)
            if n and n not in [x['name'] for x in agents]:
                agents.append({'name': n, 'title': _txt(titles.get(n), 80)})
        info = e.get('agency_info') if isinstance(e.get('agency_info'), dict) else {}
        site = _url(info.get('website')) or (str(info.get('website') or '').startswith('http://') and _txt(info['website'], 200)) or ''
        return {'name': name, 'agents': agents, 'office': _txt(info.get('address'), 120), 'phone': _txt(info.get('phone'), 30),
                'website': site, 'from': _txt(e.get('site'), 40)}
    return None


def _event_rank(e):
    """Newest first: a sold result (by date) beats a for-sale listing."""
    return (1 if e.get('channel') == 'sold' else 0, _date(e.get('sold_date')))


class handler(Base):
    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        try:
            body = json.loads(self.body_bytes(limit=4_000_000) or b'{}')
        except ValueError:
            return self.send(400, {'error': 'Not JSON.'})
        if not isinstance(body, dict) or not isinstance(body.get('properties'), list):
            return self.send(400, {'error': 'Expected the extractor\'s collated.json (with "properties").'})
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        sources = {str(s.get('file')): s for s in body.get('sources') or [] if isinstance(s, dict)}

        # 1. sales and listings
        sale_rows, skipped = {}, 0
        for p in body['properties'][:5000]:
            if not isinstance(p, dict):
                continue
            address = _txt(p.get('address'), 160)
            postcode = re.sub(r'\D', '', str(p.get('postcode') or ''))[:4]
            if len(address) < 5 or not re.search(r'\d', address) or len(postcode) != 4:
                skipped += 1
                continue
            for e in p.get('events') or []:
                if not isinstance(e, dict):
                    continue
                ch = str(e.get('channel') or '')
                status = {'sold': 'sold', 'buy': 'for sale', 'rent': 'rent'}.get(ch)
                if not status:
                    continue
                src = _src(e, sources)
                lo, hi = _int(e.get('price_min'), 10000, 100_000_000), _int(e.get('price_max'), 10000, 100_000_000)
                sale_date = _date(e.get('sold_date')) if status == 'sold' else ''
                row = {
                    'address': address, 'suburb': _txt(p.get('suburb'), 60), 'postcode': postcode,
                    'property_type': _txt(p.get('property_type'), 30),
                    'bedrooms': _n(_int(p.get('bedrooms'), 0, 20)), 'bathrooms': _n(_int(p.get('bathrooms'), 0, 20)),
                    'parking': _n(_int(p.get('car_spaces'), 0, 30)), 'land_sqm': _n(_land(p)),
                    'price': (int(lo) if lo and (status == 'sold' or lo == hi) else None),
                    'price_min': int(lo) if lo else None, 'price_max': int(hi) if hi else None,
                    'price_text': _txt(e.get('price_text'), 60), 'sale_date': sale_date,
                    'sale_method': SALE_METHOD.get(_method(e), ''),
                    'status': status, 'url': _url(e.get('url')), 'site': _txt(e.get('site') or src.get('site') or 'realestate.com.au', 60),
                    'lat': float(_num(p.get('latitude'), -45, -9) or 0) or None, 'lon': float(_num(p.get('longitude'), 110, 155) or 0) or None,
                    'school_zone': _zone(p.get('latitude'), p.get('longitude'), ''),
                    'found_in': _txt(src.get('page_type') or 'saved page', 40), 'page_saved_at': _txt(src.get('file_saved_at'), 30),
                    'imported_at': now,
                }
                sale_rows[f"s-{_slug(address + ' ' + postcode)}-{sale_date or 'undated'}"] = json.dumps(row)
        db, new_sales = store(), 0
        items = list(sale_rows.items())
        for i in range(0, len(items), 100):
            args = [x for kv in items[i:i + 100] for x in kv]
            new_sales += int(db.cmd('HSET', 'rows:' + SALES, *args) or 0)

        # 2. homes on the watchlist
        watch = get_rows(WL)
        by_addr = {(str(w['data'].get('postcode')), _key(w['data'].get('address', ''))): w for w in watch if w['data'].get('address')}
        by_link = {w['data']['listing_key']: w for w in watch if w['data'].get('listing_key')}
        details, matched, merged, filled = None, [], [], []
        for p in body['properties'][:5000]:
            if not isinstance(p, dict) or not p.get('events'):
                continue
            postcode = re.sub(r'\D', '', str(p.get('postcode') or ''))[:4]
            street = _txt(p.get('street') or str(p.get('address') or '').split(',')[0], 120)
            events = sorted([e for e in p['events'] if isinstance(e, dict)], key=_event_rank, reverse=True)
            keys = []
            for e in events:
                link = parse_link(_url(e.get('url'))) if _url(e.get('url')) else None
                keys += [link['listing_key']] if link else []
                lid, site = re.sub(r'\D', '', str(e.get('listing_id') or '')), str(e.get('site') or '').lower()
                if lid and site in ('realestate.com.au', 'domain.com.au', 'homely.com.au'):
                    keys.append(f'{site}:{lid}')     # the listing's own ID, in case the page link is wrong
            w = by_addr.get((postcode, _key(street)))
            if w is not None:   # already watched by address: fold in any copy added by this listing's link
                merged += merge_dupes(db, watch, w, keys)
                by_link = {x['data']['listing_key']: x for x in watch if x['data'].get('listing_key')}
            if w is None:
                hit = next((k for k in keys if k in by_link), None)
                if hit:
                    w = by_link[hit]
                    if not w['data'].get('address') and street and len(postcode) == 4:   # added by link: fill in the address
                        w['data'].update(address=street, postcode=postcode, suburb=_txt(p.get('suburb'), 60) or w['data'].get('suburb', ''))
                        db.cmd('HSET', 'rows:' + WL, w['id'], json.dumps(w['data']))
                        by_addr[(postcode, _key(street))] = w
                        filled.append(w['id'])
            if w is None or not w['data'].get('address'):
                continue
            e = events[0]
            src = _src(e, sources)
            sold = e.get('channel') == 'sold'
            price = _txt(e.get('price_text'), 60)
            saved = str(src.get('file_saved_at') or e.get('as_of') or '')[:10]
            bits = []
            if sold and price:
                bits.append(f"sold for {price}" + (f" on {e.get('sold_date')}" if e.get('sold_date') else ''))
            elif price:
                pc = e.get('price_change') if isinstance(e.get('price_change'), dict) else {}
                prev = _txt(pc.get('previous_price'), 60)
                bits.append(f"price guide {price}" + (f" (was {prev})" if prev and prev != price else ''))
            if METHOD_WORDS.get(_method(e)):
                bits.append(METHOD_WORDS[_method(e)])
            if not sold and _day(e.get('listed_date')):
                days = _int(e.get('days_listed'), 0, 5000)
                bits.append(f"listed {_day(e.get('listed_date'))}" + (f" ({days} days)" if days else ''))
            insp = [_txt(x, 60) for x in (e.get('inspections') or []) if x] if isinstance(e.get('inspections'), list) else []
            if insp and not sold:
                bits.append('open: ' + ', '.join(insp[:3]))
            msg = f"From a {e.get('site') or src.get('site') or 'listing'} page saved {saved or 'recently'}" + ''.join('; ' + x for x in bits)
            b = {'property_type': p.get('property_type'), 'bedrooms': p.get('bedrooms'), 'bathrooms': p.get('bathrooms'),
                 'parking': p.get('car_spaces'), 'land_sqm': _land(p), 'lat': p.get('latitude'), 'lon': p.get('longitude'),
                 'status': 'sold' if sold else (('under offer' if str(e.get('status') or '').lower() == 'under_offer' else 'for sale')
                                                if e.get('channel') == 'buy' else '')}
            if details is None:
                details = load_details()
            changed, _ = record_details(details, w['id'], w['data'], b, _url(e.get('url')), msg, now,
                                        suburb=_txt(p.get('suburb'), 60), postcode=postcode)
            matched.append({'watch_id': w['id'], 'address': w['data']['address'], 'changed': changed, 'latest': msg})
            soi = _soi(events)
            if soi and soi != w['data'].get('soi'):
                w['data']['soi'] = soi
                db.cmd('HSET', 'rows:' + WL, w['id'], json.dumps(w['data']))
            ag = _agency(events)
            if ag:
                old = w['data'].get('agency') if isinstance(w['data'].get('agency'), dict) else {}
                if _key(old.get('name', '')) == _key(ag['name']):    # same agency: keep what was found on its own site
                    for k in ('listing_url', 'searched_at', 'search_note'):
                        if old.get(k):
                            ag[k] = old[k]
                if ag != old:
                    w['data']['agency'] = ag
                    db.cmd('HSET', 'rows:' + WL, w['id'], json.dumps(w['data']))
        # homes with no planning and map research yet (e.g. added by link, address just found): the caller can run /api/lookup
        text = get_csv('property_research') or ''
        researched = {(r.get('watch_id'), r.get('address_entered')) for r in csv.DictReader(io.StringIO(text))} if text else set()
        need_research = sorted({m['watch_id'] for m in matched if (m['watch_id'], m['address']) not in researched})
        if details is not None:
            save_details([r for r in details if r.get('watch_id') not in merged])

        # 3. suburb figures
        suburb_rows = self.suburb_rows(body.get('suburbs'), sources, now)
        if suburb_rows:
            text = get_csv('rea_suburb_stats') or ''
            old = list(csv.DictReader(io.StringIO(text))) if text else []
            replaced = {(r['suburb_key'], r['source']) for r in suburb_rows}
            keep = [r for r in old if (r.get('suburb_key'), r.get('source')) not in replaced]
            out = io.StringIO()
            wr = csv.DictWriter(out, fieldnames=SUBURB_COLS, extrasaction='ignore', lineterminator='\r\n')
            wr.writeheader()
            for r in sorted(keep + suburb_rows, key=lambda r: (r['suburb_key'], r['source'], r['channel'], r['property_type'], str(r['bedrooms']), str(r.get('year', '')))):
                wr.writerow(r)
            put_csv('rea_suburb_stats', out.getvalue())
        touch()
        self.send(200, {'sales': len(sale_rows), 'new_sales': new_sales, 'skipped_without_address': skipped,
                        'watchlist_matches': matched, 'duplicates_merged': merged, 'addresses_filled': filled,
                        'need_research': need_research, 'suburb_rows': len(suburb_rows)})

    @staticmethod
    def suburb_rows(suburbs, sources, now):
        rows = []
        if not isinstance(suburbs, dict):
            return rows
        for key, s in list(suburbs.items())[:200]:
            if not isinstance(s, dict):
                continue
            m = re.search(r'(\d{4})$', str(key))
            base = {'suburb_key': _txt(key, 80), 'suburb': _txt(s.get('name'), 60), 'postcode': m.group(1) if m else '',
                    'site': 'realestate.com.au', 'imported_at': now}
            prof = s.get('profile') if isinstance(s.get('profile'), dict) else {}
            saved = _txt(sources.get(str(prof.get('source_file')), {}).get('file_saved_at'), 30)
            for st in prof.get('market_stats') or []:
                if isinstance(st, dict):
                    rows.append({**base, 'source': 'suburb profile', 'page_saved_at': saved,
                                 **{k: _v(st.get(k)) for k in SUBURB_COLS if k in st}})
            ins = s.get('insights') if isinstance(s.get('insights'), dict) else {}
            if isinstance(ins.get('overall'), dict) and ins['overall'].get('median_price'):
                rows.append({**base, 'source': 'search page', 'channel': 'sale', 'property_type': 'all', 'bedrooms': 'all',
                             'median_price': _v(ins['overall']['median_price'], 20)})
            for typ, t in (ins.get('by_type') or {}).items():
                if not isinstance(t, dict):
                    continue
                rows.append({**base, 'source': 'search page', 'channel': 'sale', 'property_type': _txt(typ, 20), 'bedrooms': 'all',
                             'median_price': _v(t.get('median_price'), 20), 'sales_12m': _v(t.get('sales_12m'), 10),
                             'growth_12m_pct': _v(t.get('price_change_12m_pct'), 10),
                             'demand_change_12m_pct': _v(t.get('demand_change_12m_pct'), 10)})
                for bt in t.get('bedroom_table') or []:
                    if isinstance(bt, dict) and bt.get('median_price'):
                        beds = re.sub(r'\D', '', str(bt.get('bedrooms'))) or 'all'
                        rows.append({**base, 'source': 'search page', 'channel': 'sale', 'property_type': _txt(typ, 20),
                                     'bedrooms': beds, 'median_price': _v(bt.get('median_price'), 20),
                                     'sales_12m': _v(bt.get('sold'), 10)})
            rows += handler.domain_rows(s.get('domain'), {**base, 'site': 'domain.com.au'}, sources)
        for r in rows:
            for k in SUBURB_COLS:
                r.setdefault(k, '')
        return rows

    @staticmethod
    def domain_rows(dm, base, sources):
        """Domain's suburb profile (by type and bedrooms, with sales by year) and the suburb panel on its listing pages."""
        if not isinstance(dm, dict):
            return []
        rows, seen, people = [], set(), None
        prof = dm.get('profile') if isinstance(dm.get('profile'), dict) else {}

        def figures(c):
            return {'median_price': _v(c.get('median_sold_price', c.get('median_price')), 20),
                    'median_days_on_market': _v(c.get('days_on_market', c.get('avg_days_on_market')), 10),
                    'auction_clearance_pct': _v(c.get('auction_clearance_pct'), 10),
                    'sales_12m': _v(c.get('number_sold', c.get('sold_this_year')), 10),
                    'median_rent_weekly': _v(c.get('median_rent_weekly'), 10),
                    'entry_level_price': _v(c.get('entry_level_price'), 20), 'luxury_level_price': _v(c.get('luxury_level_price'), 20)}

        def demog(dd, saved):
            if not isinstance(dd, dict) or not dd.get('population'):
                return None
            return {**base, 'source': 'domain profile', 'channel': 'people', 'property_type': 'all', 'bedrooms': 'all',
                    'page_saved_at': saved, **{k: _v(dd.get(k), 20) for k in ('population', 'owners_pct', 'renters_pct', 'families_pct', 'avg_age_band')}}

        saved = _txt(sources.get(str(prof.get('source_file')), {}).get('file_saved_at') or prof.get('as_of'), 30)
        place = {'region': _v(prof.get('region'), 60), 'council_area': _v(prof.get('council_area'), 80)}
        for c in prof.get('categories') or []:
            if not isinstance(c, dict):
                continue
            typ, beds = _lower(c.get('property_type')), re.sub(r'\D', '', str(c.get('bedrooms') or '')) or 'all'
            seen.add((typ, beds))
            rows.append({**base, **place, 'source': 'domain profile', 'channel': 'sale', 'property_type': typ, 'bedrooms': beds,
                         'page_saved_at': saved, **figures(c)})
            for y in c.get('sales_by_year') or []:
                if isinstance(y, dict) and re.fullmatch(r'\d{4}', str(y.get('year'))):
                    rows.append({**base, 'source': 'domain profile', 'channel': 'year', 'property_type': typ, 'bedrooms': beds,
                                 'year': str(y['year']), 'median_price': _v(y.get('median_sold_price'), 20),
                                 'growth_12m_pct': _v(y.get('annual_growth_pct'), 10), 'sales_12m': _v(y.get('number_sold'), 10),
                                 'median_days_on_market': _v(y.get('days_on_market'), 10), 'page_saved_at': saved})
        people = demog(prof.get('demographics'), saved)
        for seg in (dm.get('segments') or {}).values():
            ins = seg.get('insights') if isinstance(seg, dict) else None
            if not isinstance(ins, dict):
                continue
            typ, beds = _lower(ins.get('property_type')), re.sub(r'\D', '', str(ins.get('bedrooms') or '')) or 'all'
            seg_saved = _txt(sources.get(str(ins.get('source_file')), {}).get('file_saved_at') or ins.get('as_of'), 30)
            people = people or demog(ins.get('demographics'), seg_saved)
            if (typ, beds) in seen:      # the suburb profile already has this one
                continue
            seen.add((typ, beds))
            rows.append({**base, 'source': 'domain profile', 'channel': 'sale', 'property_type': typ, 'bedrooms': beds,
                         'page_saved_at': seg_saved, **figures(ins)})
            for y in ins.get('sales_by_year') or []:
                if isinstance(y, dict) and re.fullmatch(r'\d{4}', str(y.get('year'))):
                    rows.append({**base, 'source': 'domain profile', 'channel': 'year', 'property_type': typ, 'bedrooms': beds,
                                 'year': str(y['year']), 'median_price': _v(y.get('median_sold_price'), 20),
                                 'growth_12m_pct': _v(y.get('annual_growth_pct'), 10), 'sales_12m': _v(y.get('number_sold'), 10),
                                 'median_days_on_market': _v(y.get('days_on_market'), 10), 'page_saved_at': seg_saved})
        if people:
            rows.append(people)
        return rows
