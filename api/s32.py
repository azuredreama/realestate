"""Section 32 (vendor's statement) reviews. Signed in.

The browser uploads the PDF in pieces (each request has to stay under Vercel's 4.5 MB limit); the pieces are
kept in storage for up to 14 days. When the upload is complete the app announces it on S32_ADDED, and the
listener on the owner's PC fetches the pieces, has Claude Code review the document, and saves the report on
the row in rows:data/s32/reports.

POST {action: 'start', filename, size, watch_id?, address?}  -> {id}
POST {action: 'chunk', id, n, data}                          data: base64, at most CHUNK_B64 characters
POST {action: 'done', id, parts}                             -> queued, announced
POST {action: 'retry', id}                                    queue it again (the pieces must still be stored)
POST {action: 'redo', id}                                     review a finished one again from scratch (its PDF is kept),
                                                              clearing its chat
POST {action: 'delete', id}                                   remove the review, its chat and any stored pieces
POST {action: 'clearchat', id: 'mine'}                         clear the My properties chat
POST {action: 'ask', id, text}                                a question about a finished review; announced on
                                                              S32_ASK for the listener, which answers with Claude Code
GET  ?pdf=ID&n=K                                              -> {data, parts}: piece K of a finished review's PDF
                                                              (base64; the page joins them, as one response can't
                                                              carry a large PDF)
GET  ?chat=ID                                                 -> {messages, state, tr}: the review's chat so far, what
                                                              the listener is doing (idle / waiting / thinking + notes),
                                                              and each message in the other language (by message id)

The chat is a list (s32:chat:<id>) that the app and the listener only ever add to, so neither overwrites the
other; s32:chatstate:<id> is the listener's progress on the current question.

The id 'mine' is the chat on the My properties page: it has no review row, only a chat, and only ask, clearchat
and GET ?chat accept it.
"""
import calendar, json, os, re, secrets, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, S32, S32_ADDED, S32_ASK, get_rows, store, touch

MAX_BYTES = 40 * 1024 * 1024          # a Section 32 with every attachment is rarely over 20 MB
CHUNK_B64 = 3_000_000                 # about 2.2 MB of PDF per request
KEEP = 14 * 24 * 3600


def _now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def _txt(v, n):
    return re.sub(r'[\x00-\x1f]+', ' ', str(v or '')).strip()[:n]


MINE = 'mine'
STALE = 180                           # seconds without word from the listener before a question can be asked again


def _secs_since(iso):
    try:
        return time.time() - calendar.timegm(time.strptime(iso, '%Y-%m-%dT%H:%M:%SZ'))
    except (TypeError, ValueError):
        return 1e9


class handler(Base):
    def get(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        db = store()
        if self.q('pdf'):
            rid, n = self.q('pdf'), self.q('n') or '0'
            if not re.fullmatch(r's[0-9a-f]{16}', rid) or not re.fullmatch(r'\d{1,2}', n):
                return self.send(400, {'error': 'bad request'})
            raw = db.cmd('HGET', 'rows:' + S32, rid)
            parts = int((json.loads(raw) if raw else {}).get('pdf_parts') or 0)
            data = db.cmd('GET', f's32:pdf:{rid}:{int(n)}') if int(n) < parts else None
            if not data:
                return self.send(404, {'error': 'The PDF for this review is not stored.'})
            return self.send(200, {'data': data, 'parts': parts}, headers=[('Cache-Control', 'private, max-age=86400')])
        rid = self.q('chat')
        if rid != MINE and not re.fullmatch(r's[0-9a-f]{16}', rid):
            return self.send(400, {'error': 'bad request'})
        msgs = []
        for x in db.cmd('LRANGE', f's32:chat:{rid}', 0, -1) or []:
            try:
                msgs.append(json.loads(x))
            except ValueError:
                pass
        try:
            st = json.loads(db.cmd('GET', f's32:chatstate:{rid}') or '{}')
        except ValueError:
            st = {}
        flat = db.cmd('HGETALL', f's32:chattr:{rid}') or []      # each message in the other language
        return self.send(200, {'messages': msgs, 'state': st, 'tr': dict(zip(flat[::2], flat[1::2]))},
                         headers=[('Cache-Control', 'no-store')])

    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        b = self.body_json()
        if not isinstance(b, dict):
            return self.send(400, {'error': 'bad request'})
        act, db = b.get('action'), store()
        rid = str(b.get('id') or '')
        mine = rid == MINE and act in ('ask', 'clearchat')
        if act != 'start' and not mine and not re.fullmatch(r's[0-9a-f]{16}', rid):
            return self.send(400, {'error': 'bad request'})
        row = {'status': 'done'} if mine else None
        if act != 'start' and not mine:
            raw = db.cmd('HGET', 'rows:' + S32, rid)
            row = json.loads(raw) if raw else None
            if row is None:
                return self.send(404, {'error': 'No such review.'})

        if act == 'start':
            name = _txt(b.get('filename'), 120)
            size = int(b.get('size') or 0)
            if not name.lower().endswith('.pdf') or not 0 < size <= MAX_BYTES:
                return self.send(400, {'error': 'Choose a PDF of up to 40 MB.'})
            rid = 's' + secrets.token_hex(8)
            wid = _txt(b.get('watch_id'), 40)
            address = _txt(b.get('address'), 160)
            if wid:
                w = next((r for r in get_rows('data/watch/properties') if r['id'] == wid), None)
                if not w:
                    return self.send(400, {'error': 'That home is no longer on your watchlist.'})
                address = address or ', '.join(x for x in (w['data'].get('address'), w['data'].get('suburb')) if x)
            row = {'watch_id': wid, 'address': address, 'filename': name, 'size': size, 'status': 'uploading',
                   'uploaded_at': _now()}
            db.cmd('HSET', 'rows:' + S32, rid, json.dumps(row))
            touch()
            return self.send(200, {'id': rid, 'chunk_chars': CHUNK_B64})

        if act == 'chunk':
            n, data = b.get('n'), str(b.get('data') or '')
            if not isinstance(n, int) or not 0 <= n < 100 or not 0 < len(data) <= CHUNK_B64 \
                    or not re.fullmatch(r'[A-Za-z0-9+/=]+', data) or row.get('status') != 'uploading':
                return self.send(400, {'error': 'bad request'})
            db.cmd('SET', f's32:pdf:{rid}:{n}', data, 'EX', KEEP)
            return self.send(200, {'ok': True})

        if act in ('done', 'retry'):
            parts = int(b.get('parts') or row.get('parts') or 0)
            if not 0 < parts <= 100 or (act == 'done' and row.get('status') != 'uploading'):
                return self.send(400, {'error': 'bad request'})
            if any(not db.cmd('EXISTS', f's32:pdf:{rid}:{i}') for i in range(parts)):
                row.update(status='failed', error='The uploaded file has expired or is incomplete. Upload it again.')
            else:
                row.update(status='queued', parts=parts, queued_at=_now(), error='')
            db.cmd('HSET', 'rows:' + S32, rid, json.dumps(row))
            if row['status'] == 'queued':
                try:
                    db.cmd('PUBLISH', S32_ADDED, json.dumps({'id': rid}))
                except Exception:
                    pass
            touch()
            return self.send(200, {'id': rid, 'status': row['status'], 'error': row.get('error', '')})

        if act == 'ask':
            text = str(b.get('text') or '').strip()[:1500]
            if row.get('status') != 'done' or not text:
                return self.send(400, {'error': 'You can ask once the review is finished.'})
            try:
                st = json.loads(db.cmd('GET', f's32:chatstate:{rid}') or '{}')
            except ValueError:
                st = {}
            if st.get('state') in ('waiting', 'thinking') and _secs_since(st.get('beat') or st.get('since')) < STALE:
                return self.send(409, {'error': 'Claude is still answering the last question.'})
            qid = 'q' + secrets.token_hex(6)
            lang = b.get('lang') if b.get('lang') in ('en', 'ko') else 'en'
            db.cmd('RPUSH', f's32:chat:{rid}', json.dumps({'id': qid, 'role': 'user', 'text': text, 't': _now(), 'lang': lang}))
            db.cmd('LTRIM', f's32:chat:{rid}', -200, -1)
            db.cmd('SET', f's32:chatstate:{rid}', json.dumps({'state': 'waiting', 'q': qid, 'since': _now()}))
            try:
                db.cmd('PUBLISH', S32_ASK, json.dumps({'id': rid}))
            except Exception:
                pass
            return self.send(200, {'asked': qid})

        if act == 'clearchat' and mine:
            for k in ('s32:chat:', 's32:chatstate:', 's32:chattr:'):
                db.cmd('DEL', k + rid)
            return self.send(200, {'cleared': rid})

        if act == 'redo':                # review it again from scratch, with a fresh chat
            if row.get('status') not in ('done', 'failed') or not row.get('pdf_parts'):
                return self.send(400, {'error': 'This review can\u2019t be redone: its PDF isn\u2019t stored.'})
            for k in ('s32:chat:', 's32:chatstate:', 's32:chattr:'):
                db.cmd('DEL', k + rid)
            row.update(status='queued', redo=True, queued_at=_now(), error='')
            db.cmd('HSET', 'rows:' + S32, rid, json.dumps(row))
            try:
                db.cmd('PUBLISH', S32_ADDED, json.dumps({'id': rid}))
            except Exception:
                pass
            touch()
            return self.send(200, {'id': rid, 'status': 'queued'})

        if act == 'delete':
            db.cmd('DEL', f's32:chat:{rid}')
            db.cmd('DEL', f's32:chatstate:{rid}')
            db.cmd('DEL', f's32:chattr:{rid}')
            known = int(row.get('parts') or 0)
            for i in range(known or 100):     # an unfinished upload: its pieces run from 0 until one is missing
                if not db.cmd('DEL', f's32:pdf:{rid}:{i}') and not known:
                    break
            db.cmd('HDEL', 'rows:' + S32, rid)
            touch()
            return self.send(200, {'deleted': rid})

        return self.send(400, {'error': 'bad request'})
