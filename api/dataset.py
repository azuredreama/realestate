"""Datasets (CSV text). Everything needs you signed in.

GET  ?id=<dataset>   the stored copy (sent by the weekly refresh), else the copy built into the app (data/).
POST ?id=<dataset>   replace the stored copy with the request body (the weekly refresh, with the refresh token).
"""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, DATASET_IDS, get_csv, put_csv, store

BUILT_IN = os.path.join(os.path.dirname(HERE), 'data')


class handler(Base):
    def get(self):
        ds = self.q('id')
        if ds not in DATASET_IDS:
            return self.send(404, {'error': 'unknown dataset'})
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        text, at = get_csv(ds), ''
        if text is None:
            path = os.path.join(BUILT_IN, ds + '.csv')
            if not os.path.exists(path):
                return self.send(404, {'error': 'no data yet'})
            with open(path, encoding='utf-8', newline='') as f:
                text = f.read()
        else:
            at = store().cmd('GET', 'csvat:' + ds) or ''
        self.send(200, text, ctype='text/csv', headers=[('X-Updated-At', at)])

    def post(self):
        if not self.token_ok('REFRESH_TOKEN'):
            import os
            why = 'REFRESH_TOKEN is not set on the server' if not (os.environ.get('REFRESH_TOKEN') or '').strip() else (
                'no token sent' if not self.headers.get('Authorization') else 'token does not match')
            return self.send(401, {'error': why})
        ds = self.q('id')
        if ds not in DATASET_IDS:
            return self.send(404, {'error': 'unknown dataset'})
        text = self.body_bytes().decode('utf-8')
        if ',' not in text.split('\n', 1)[0]:
            return self.send(400, {'error': 'not CSV'})
        put_csv(ds, text)
        self.send(200, {'saved': ds, 'bytes': len(text)})
