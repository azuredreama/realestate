"""Runs your own script on this PC whenever a home is added to the tracker's watchlist.

The app announces each new home on the Upstash storage it already uses. This script keeps one
connection open to Upstash (it only connects out; nothing can reach in) and runs your command
within about a second. When it starts, or after the connection drops, it also checks for homes
added while it wasn't listening, so nothing is missed.

Setup: copy settings.example.txt to .env in this folder and fill it in. Then:
    python listener.py              keep listening (Ctrl+C to stop)
    python listener.py --once       only catch up on missed homes, then exit
    python listener.py --rerun ID   run your command again for one home

Your command gets the home's details as JSON on its input, and as environment variables
MT_ID, MT_URL (the listing link), MT_ADDRESS, MT_SUBURB and MT_POSTCODE. Treat them as plain
text: anyone with the passcode can add a home. With OPEN_LINK=yes the listing also opens in
your web browser, so you can look at it (and save it with the browser extension).
"""
import json, os, re, subprocess, sys, time, webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNEL = 'mt:watch:added'
WATCHLIST = 'rows:data/watch/properties'
SEEN_FILE = os.path.join(HERE, 'seen.json')
LOG_FILE = os.path.join(HERE, 'listener.log')
PING_EVERY = 300        # seconds; keeps a quiet connection known-good without using many storage commands
RUN_TIMEOUT = 30 * 60


def log(msg):
    line = time.strftime('%Y-%m-%d %H:%M:%S ') + msg
    print(line, flush=True)
    with open(LOG_FILE, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def settings():
    out = {}
    path = os.path.join(HERE, '.env')
    if os.path.exists(path):
        with open(path, encoding='utf-8-sig') as f:
            for line in f:
                k, sep, v = line.strip().partition('=')
                if sep and not k.startswith('#'):
                    out[k.strip()] = v.strip().strip('"').strip("'").strip()
    for k in ('REDIS_URL', 'RUN', 'RUN_EXISTING', 'OPEN_LINK'):
        out[k] = os.environ.get('MT_' + k) or out.get(k, '')
    if not out['REDIS_URL'].startswith('rediss://'):
        sys.exit('REDIS_URL is missing from listener/.env (it starts with rediss://). See settings.example.txt.')
    out['OPEN_LINK'] = out['OPEN_LINK'].lower() in ('1', 'yes', 'true')
    if not out['RUN'] and not out['OPEN_LINK']:
        sys.exit('Set RUN (a command to run for each new home) or OPEN_LINK=yes in listener/.env.')
    return out


def connect(url):
    import redis   # pip install redis
    return redis.from_url(url, decode_responses=True, socket_keepalive=True,
                          socket_connect_timeout=15, health_check_interval=0)


class Listener:
    def __init__(self, cfg, client=None):
        self.cfg, self.client = cfg, client
        self.first_run = not os.path.exists(SEEN_FILE)
        self.seen = set()
        if not self.first_run:
            with open(SEEN_FILE, encoding='utf-8') as f:
                self.seen = set(json.load(f))

    def save_seen(self):
        tmp = SEEN_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(sorted(self.seen), f)
        os.replace(tmp, SEEN_FILE)

    def home(self, r, rid, fallback=None):
        raw = r.hget(WATCHLIST, rid)
        try:
            data = json.loads(raw) if raw else (fallback or {})
        except ValueError:
            data = fallback or {}
        return {'id': rid, **{k: v for k, v in data.items() if k != 'id'}}

    def run(self, home):
        env = dict(os.environ, MT_ID=home['id'], **{'MT_' + k.upper(): str(home.get(k) or '')
                                                     for k in ('url', 'address', 'suburb', 'postcode')})
        label = (f"{home['address']}, {home.get('suburb', '')} {home.get('postcode', '')}".strip(', ')
                 if home.get('address') else home.get('url', '') or home.get('suburb', ''))
        log(f'New home: {label} ({home["id"]})')
        url = str(home.get('url') or '')
        if not re.fullmatch(r'https://[a-z0-9.-]+/[A-Za-z0-9/_.+-]*', url):
            url = home['url'] = env['MT_URL'] = ''     # not a plain listing link: don't open or pass it on
        if self.cfg.get('OPEN_LINK') and url.startswith('https://'):
            webbrowser.open(url)
            log(f'  opened {url}')
        if not self.cfg.get('RUN'):
            return
        try:
            p = subprocess.run(self.cfg['RUN'], shell=True, input=json.dumps(home), text=True,
                               capture_output=True, env=env, cwd=HERE, timeout=RUN_TIMEOUT)
            out = (p.stdout + p.stderr).strip()
            if out:
                log('  ' + out[-2000:].replace('\n', '\n  '))
            log(f'  finished (exit code {p.returncode})')
        except subprocess.TimeoutExpired:
            log(f'  stopped after {RUN_TIMEOUT // 60} minutes')

    def handle(self, r, rid, fallback=None):
        if rid in self.seen:
            return
        self.seen.add(rid)
        self.save_seen()          # before running, so a crash never runs it twice
        self.run(self.home(r, rid, fallback))

    def catch_up(self, r):
        ids = set(r.hkeys(WATCHLIST))
        new = ids - self.seen
        if self.first_run and self.cfg.get('RUN_EXISTING', '').lower() not in ('1', 'yes', 'true'):
            self.seen |= ids
            self.save_seen()
            log(f'First start: {len(ids)} homes already on the watchlist are marked as done. '
                'Only homes added from now on will run your command.')
        else:
            if new:
                log(f'{len(new)} home(s) added while not listening')
            for rid in sorted(new):
                self.handle(r, rid)
        self.first_run = False

    def listen_once(self):
        r = self.client or connect(self.cfg['REDIS_URL'])
        p = r.pubsub(ignore_subscribe_messages=True)
        p.subscribe(CHANNEL)      # subscribe first, then catch up, so nothing slips in between
        self.catch_up(r)
        log('Listening for new homes...')
        last_ping = time.time()
        while True:
            m = p.get_message(timeout=30)
            if m and m.get('type') == 'message':
                try:
                    msg = json.loads(m['data'])
                    self.handle(r, str(msg['id']), msg)
                except (ValueError, KeyError, TypeError):
                    log('Ignored a message that was not a new home')
            if time.time() - last_ping > PING_EVERY:
                p.ping()
                last_ping = time.time()

    def forever(self):
        wait = 5
        while True:
            try:
                self.listen_once()
            except KeyboardInterrupt:
                log('Stopped')
                return
            except Exception as e:   # connection dropped, PC woke from sleep, network change...
                log(f'Connection lost ({type(e).__name__}); retrying in {wait}s')
                self.client = None
                time.sleep(wait)
                wait = min(wait * 2, 120)
            else:
                wait = 5


def main(argv):
    cfg = settings()
    lst = Listener(cfg)
    if '--rerun' in argv:
        rid = argv[argv.index('--rerun') + 1]
        r = connect(cfg['REDIS_URL'])
        if not r.hexists(WATCHLIST, rid):
            sys.exit(f'No home with id {rid} on the watchlist.')
        return lst.run(lst.home(r, rid))
    if '--once' in argv:
        return lst.catch_up(connect(cfg['REDIS_URL']))
    lst.forever()


if __name__ == '__main__':
    main(sys.argv[1:])
