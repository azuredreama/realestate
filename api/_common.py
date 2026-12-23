"""Shared code for the tracker's API functions: storage, sign-in and small HTTP helpers.

Storage is Upstash Redis (added to the Vercel project from its Storage tab), reached over its REST API.
Without Upstash settings (local development) it falls back to a JSON file next to this folder.

Settings (Vercel project > Settings > Environment Variables):
  APP_PASSCODE        the passcode that signs you in
  SESSION_SECRET      any long random text; signs the sign-in cookie
  REFRESH_TOKEN       long random text; lets the weekly refresh send data to the app
  PROPRADAR_API_KEY   your PropRadar key, used only by lookup.py
  CRON_SECRET         long random text; Vercel sends it with the daily re-check
  KV_REST_API_URL / KV_REST_API_TOKEN (or UPSTASH_REDIS_REST_URL / _TOKEN), set by the Upstash integration
"""
import hashlib, hmac, json, os, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

COOKIE = 'mt_session'
SESSION_DAYS = 180
MAX_FAILS_PER_IP = 5          # wrong passcodes before that address is locked out
LOCK_SECONDS = 15 * 60
MAX_FAILS_GLOBAL = 30         # wrong passcodes from anywhere, per hour, before sign-in pauses

# Collections the page may read and write, and the datasets that only the signed-in owner may read.
COLLECTIONS = {'data/watch/properties', 'data/sales/rows', 'data/s32/reports', 'data/my/properties'}
PRIVATE_DATASETS = {'watchlist', 'my_sales', 'property_details', 'property_research', 'propradar_suburbs', 'rea_suburb_stats'}
DATASET_IDS = PRIVATE_DATASETS | {
    'attendance_signals', 'cash_rate', 'economy', 'events', 'housing_credit', 'melb_subregions',
    'melb_weekly', 'my_suburbs', 'predictions', 'reiv_suburbs', 'school_zone', 'suburb_approvals', 'vic_lending'}


# ---------- storage ----------

class _FileStore:
    """Tiny stand-in for Redis, for local development only."""
    _lock = threading.Lock()

    def __init__(self, path):
        self.path = path

    def _load(self):
        # another process may be halfway through saving: try again rather than start from empty
        for _ in range(20):
            try:
                with open(self.path, encoding='utf-8') as f:
                    return json.load(f)
            except FileNotFoundError:
                return {}
            except (OSError, ValueError):
                time.sleep(0.05)
        raise RuntimeError(f'{self.path} could not be read')

    def cmd(self, *args):
        op, key, rest = args[0].upper(), args[1], args[2:]
        with self._lock:
            db, now = self._load(), time.time()
            ent = db.get(key)
            if ent and ent.get('exp') and ent['exp'] < now:
                ent = None; db.pop(key, None)
            out = None
            if op == 'GET':
                out = ent['v'] if ent else None
            elif op == 'MGET':
                out = []
                for k in (key,) + rest:
                    e = db.get(k)
                    out.append(e['v'] if e and not (e.get('exp') and e['exp'] < now) else None)
            elif op == 'SET':
                nx = 'NX' in rest
                if nx and ent:
                    return None
                exp = now + int(rest[rest.index('EX') + 1]) if 'EX' in rest else None
                db[key] = {'v': rest[0], 'exp': exp}; out = 'OK'
            elif op == 'EXISTS':
                out = 1 if ent else 0
            elif op == 'HGET':
                out = (ent['v'] if ent else {}).get(rest[0])
            elif op == 'DEL':
                out = 1 if db.pop(key, None) else 0
            elif op == 'INCR':
                v = int(ent['v']) + 1 if ent else 1
                db[key] = {'v': str(v), 'exp': ent.get('exp') if ent else None}; out = v
            elif op == 'EXPIRE':
                if ent:
                    ent['exp'] = now + int(rest[0]); db[key] = ent
                out = 1 if ent else 0
            elif op == 'HSET':
                h = ent['v'] if ent else {}
                out = 0
                for f, v in zip(rest[::2], rest[1::2]):
                    out += 0 if f in h else 1
                    h[f] = v
                db[key] = {'v': h, 'exp': None}
            elif op == 'PUBLISH':   # nobody listens locally; keep the last few so tests can see them
                log = (db.get('published:' + key) or {'v': []})['v'] + [rest[0]]
                db['published:' + key] = {'v': log[-20:], 'exp': None}; out = 0
            elif op == 'RPUSH':
                lst = (ent['v'] if ent else []) + list(rest)
                db[key] = {'v': lst, 'exp': ent.get('exp') if ent else None}; out = len(lst)
            elif op == 'LRANGE':
                lst = ent['v'] if ent else []
                a, b = int(rest[0]), int(rest[1])
                out = lst[a:] if b == -1 else lst[a:b + 1]
            elif op == 'LTRIM':
                if ent:
                    a, b = int(rest[0]), int(rest[1])
                    ent['v'] = ent['v'][a:] if b == -1 else ent['v'][a:b + 1]; db[key] = ent
                out = 'OK'
            elif op == 'SADD':
                st = ent['v'] if ent else []
                new = [m for m in dict.fromkeys(rest) if m not in st]
                db[key] = {'v': st + new, 'exp': None}; out = len(new)
            elif op == 'SREM':
                st = ent['v'] if ent else []
                out = sum(1 for m in rest if m in st)
                db[key] = {'v': [m for m in st if m not in rest], 'exp': None}
            elif op == 'SMEMBERS':
                out = list(ent['v']) if ent else []
            elif op == 'SCARD':
                out = len(ent['v']) if ent else 0
            elif op == 'HGETALL':
                h = ent['v'] if ent else {}
                out = [x for k, v in h.items() for x in (k, v)]
            elif op == 'HDEL':
                h = ent['v'] if ent else {}
                out = 1 if h.pop(rest[0], None) is not None else 0
                if ent:
                    db[key] = {'v': h, 'exp': None}
            else:
                raise ValueError(op)
            if op in ('GET', 'MGET', 'HGET', 'HGETALL', 'EXISTS', 'LRANGE', 'SMEMBERS', 'SCARD'):
                return out                              # nothing changed: don't rewrite the file
            tmp = f'{self.path}.{os.getpid()}.tmp'      # write whole, then swap in, so readers never see half a file
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(db, f)
            for _ in range(20):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:               # Windows: a reader has it open for a moment
                    time.sleep(0.05)
            return out


class _Upstash:
    def __init__(self, url, token):
        self.url, self.token = url.rstrip('/'), token

    def cmd(self, *args):
        req = urllib.request.Request(self.url, data=json.dumps([str(a) for a in args]).encode(),
                                     headers={'Authorization': 'Bearer ' + self.token,
                                              'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.load(r)
        if 'error' in body:
            raise RuntimeError('storage error')
        return body.get('result')


def store():
    url = os.environ.get('KV_REST_API_URL') or os.environ.get('UPSTASH_REDIS_REST_URL')
    tok = os.environ.get('KV_REST_API_TOKEN') or os.environ.get('UPSTASH_REDIS_REST_TOKEN')
    if url and tok:
        return _Upstash(url, tok)
    if os.environ.get('VERCEL'):
        raise RuntimeError('Storage is not set up: add Upstash Redis to the project.')
    return _FileStore(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.devstore.json'))


def get_rows(coll):
    flat = store().cmd('HGETALL', 'rows:' + coll) or []
    out = []
    for k, v in zip(flat[::2], flat[1::2]):
        try:
            out.append({'id': k, 'data': json.loads(v) if isinstance(v, str) else v})
        except ValueError:
            pass
    return out


WATCH_ADDED = 'mt:watch:added'   # channel the PC listener (listener/listener.py) subscribes to
S32 = 'data/s32/reports'         # Section 32 reviews: one row per uploaded PDF
S32_ASK = 'mt:s32:ask'
I18N_ASK = 'mt:i18n'                 # wording the page needs in another language; the listener translates it
LANGS = ('ko',)                      # languages besides English           # a question about a finished review, for the listener to answer with Claude Code
S32_ADDED = 'mt:s32:added'       # a Section 32 is uploaded and waiting for the PC listener to review it


def touch():
    """Note that saved data changed, so open pages fetch it again (they check GET /api/session)."""
    try:
        store().cmd('SET', 'changed_at', f'{time.time():.3f}')
    except Exception:
        pass


CREDITS_KEY = 'mt:propradar:credits'   # {left, checked_at}: the month's PropRadar balance at the last lookup
LISTENER_ALIVE = 'mt:listener:alive'   # set by the listener on the owner's PC every minute; gone 3 minutes after it stops


def changed_and_listener():
    """The last change time and the listener's latest report, in one storage command (pages ask every 15 s)."""
    try:
        ch, alive, cred = store().cmd('MGET', 'changed_at', LISTENER_ALIVE, CREDITS_KEY)
    except Exception:
        return '', None, None
    def j(v):
        try:
            return json.loads(v) if v else None
        except ValueError:
            return None
    return ch or '', j(alive), j(cred)


def changed_at():
    try:
        return store().cmd('GET', 'changed_at') or ''
    except Exception:
        return ''


def announce_added(rid, data):
    """Tell anything listening that a home was added to the watchlist. Never fails the request."""
    try:
        store().cmd('PUBLISH', WATCH_ADDED, json.dumps(
            {'id': rid, **{k: str(data.get(k) or '') for k in ('address', 'suburb', 'postcode', 'url')}}))
    except Exception:
        pass


def get_csv(ds):
    return store().cmd('GET', 'csv:' + ds)


def put_csv(ds, text):
    store().cmd('SET', 'csv:' + ds, text)
    store().cmd('SET', 'csvat:' + ds, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    touch()


# ---------- sign-in ----------

def _secret():
    s = (os.environ.get('SESSION_SECRET') or '').strip()
    if not s:
        if os.environ.get('VERCEL'):
            raise RuntimeError('SESSION_SECRET is not set.')
        s = 'local-dev-only'
    return s.encode()


def make_session():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    sig = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
    return f'{exp}.{sig}'


def valid_session(value):
    try:
        exp, sig = value.split('.', 1)
        good = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


class Base(BaseHTTPRequestHandler):
    """Each API file defines `class handler(Base)` with get/post/delete methods."""

    def log_message(self, *a):
        pass

    # --- request helpers
    @property
    def url(self):
        return urlparse(self.path)

    def q(self, name, default=''):
        return (parse_qs(self.url.query).get(name) or [default])[0]

    def body_bytes(self, limit=5_000_000):
        n = int(self.headers.get('Content-Length') or 0)
        if n > limit:
            raise ValueError('too large')
        return self.rfile.read(n) if n else b''

    def body_json(self):
        try:
            return json.loads(self.body_bytes() or b'{}')
        except ValueError:
            return None

    def cookie(self, name):
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == name:
                return v
        return None

    def ip(self):
        return (self.headers.get('X-Forwarded-For') or self.client_address[0] or '?').split(',')[0].strip()

    def bearer_session(self):
        """The browser extension signs in with a token instead of the cookie."""
        got = (self.headers.get('Authorization') or '').strip()
        return got.startswith('Session ') and valid_session(got[8:].strip())

    def signed_in(self):
        return valid_session(self.cookie(COOKIE)) or self.bearer_session()

    def token_ok(self, env_name):
        want = (os.environ.get(env_name) or '').strip()   # tolerate a stray space or line break from pasting
        got = (self.headers.get('Authorization') or '').strip()
        return bool(want) and hmac.compare_digest(got, 'Bearer ' + want)

    def same_origin(self):
        """Blocks other sites from making a signed-in browser change things here."""
        origin = self.headers.get('Origin')
        if not origin:
            return True
        return urlparse(origin).netloc == self.headers.get('Host')

    # --- responses
    def send(self, code, body=b'', ctype='application/json', headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype + ('; charset=utf-8' if 'json' in ctype or 'text' in ctype else ''))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in headers:
            self.send_header(k, v)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _run(self, name):
        fn = getattr(self, name, None)
        if fn is None:
            return self.send(405, {'error': 'method not allowed'})
        # A token in a header can't be sent by another site, so only cookie sign-ins need the origin check.
        if name != 'get' and not self.bearer_session() and not self.same_origin():
            return self.send(403, {'error': 'wrong origin'})
        try:
            fn()
        except Exception as e:  # never leak details or secrets
            self.send(500, {'error': type(e).__name__})

    def do_GET(self):
        self._run('get')

    def do_POST(self):
        self._run('post')

    def do_DELETE(self):
        self._run('delete')
