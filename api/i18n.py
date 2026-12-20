"""The app's wording in other languages (Korean). Signed in.

The page shows English by default. When someone picks another language in their browser, the page looks up each
piece of wording here; anything not translated yet is sent back with POST and announced on I18N_ASK, and the
listener on the owner's PC translates it with Claude Code and stores it in i18n:<lang>. Numbers in the wording are
replaced by {0}, {1}... first, so "12 red" and "3 red" are one entry.

GET  ?lang=ko                      -> {dict: {english: translation}, waiting: how many are still to translate}
POST {lang: 'ko', strings: [...]}  -> {queued: n}
"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import Base, I18N_ASK, LANGS, store

MAX_STRINGS = 300          # per request
MAX_LEN = 1500             # characters per piece of wording
MAX_WAITING = 5000         # the queue never grows past this


class handler(Base):
    def get(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        lang = self.q('lang')
        if lang not in LANGS:
            return self.send(400, {'error': 'bad request'})
        db = store()
        flat = db.cmd('HGETALL', f'i18n:{lang}') or []
        waiting = db.cmd('SCARD', f'i18n:want:{lang}') or 0
        return self.send(200, {'dict': dict(zip(flat[::2], flat[1::2])), 'waiting': int(waiting)},
                         headers=[('Cache-Control', 'no-store')])

    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        b = self.body_json()
        if not isinstance(b, dict) or b.get('lang') not in LANGS or not isinstance(b.get('strings'), list):
            return self.send(400, {'error': 'bad request'})
        lang = b['lang']
        want = []
        for s in b['strings'][:MAX_STRINGS]:
            if isinstance(s, str):
                s = re.sub(r'\s+', ' ', s).strip()
                if 0 < len(s) <= MAX_LEN and re.search(r'[A-Za-z]{2}', s):
                    want.append(s)
        if not want:
            return self.send(200, {'queued': 0})
        db = store()
        if int(db.cmd('SCARD', f'i18n:want:{lang}') or 0) >= MAX_WAITING:
            return self.send(200, {'queued': 0, 'full': True})
        n = db.cmd('SADD', f'i18n:want:{lang}', *want) or 0
        if n:
            try:
                db.cmd('PUBLISH', I18N_ASK, json.dumps({'lang': lang}))
            except Exception:
                pass
        return self.send(200, {'queued': int(n)})
