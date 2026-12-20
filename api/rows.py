"""Saved rows: your watchlist (data/watch/properties) and collected sales (data/sales/rows).

GET    ?path=<collection>                 list (signed in)
POST   {path, id?, data}                  add or replace one row (signed in, or the refresh token)
POST   {path, rows: [{id, data}, ...]}    add or replace up to 500 rows at once
DELETE ?path=<collection>&id=<id>         remove one row
"""
import json, os, re, secrets, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import Base, COLLECTIONS, S32, announce_added, get_rows, store, touch

ID_RE = re.compile(r'^[A-Za-z0-9_.-]{1,120}$')
MAX_ROW_BYTES = 20_000


def _clean(data):
    if not isinstance(data, dict):
        return None
    text = json.dumps(data)
    return text if len(text) <= MAX_ROW_BYTES else None


class handler(Base):
    def allowed(self):
        return self.signed_in() or self.token_ok('REFRESH_TOKEN')

    def get(self):
        coll = self.q('path')
        if coll not in COLLECTIONS:
            return self.send(404, {'error': 'unknown collection'})
        if not self.allowed():
            return self.send(401, {'error': 'sign in'})
        self.send(200, {'rows': get_rows(coll)})

    def post(self):
        if not self.allowed():
            return self.send(401, {'error': 'sign in'})
        body = self.body_json()
        if not isinstance(body, dict) or body.get('path') not in COLLECTIONS or body.get('path') == S32:
            return self.send(400, {'error': 'bad request'})   # Section 32 reviews change only through /api/s32
        items = body['rows'] if isinstance(body.get('rows'), list) else [{'id': body.get('id'), 'data': body.get('data')}]
        if len(items) > 500:
            return self.send(400, {'error': 'too many rows'})
        db, saved = store(), []
        for it in items:
            rid = str(it.get('id') or 'w' + secrets.token_hex(8))
            text = _clean(it.get('data'))
            if not ID_RE.match(rid) or text is None:
                return self.send(400, {'error': 'bad row', 'saved': saved})
            new = db.cmd('HSET', 'rows:' + body['path'], rid, text)
            if body['path'] == 'data/watch/properties' and new == 1:
                announce_added(rid, it['data'])
            saved.append(rid)
        touch()
        self.send(200, {'saved': saved})

    def delete(self):
        if not self.allowed():
            return self.send(401, {'error': 'sign in'})
        coll, rid = self.q('path'), self.q('id')
        if coll not in COLLECTIONS or coll == S32 or not ID_RE.match(rid):
            return self.send(400, {'error': 'bad request'})
        store().cmd('HDEL', 'rows:' + coll, rid)
        touch()
        self.send(200, {'deleted': rid})
