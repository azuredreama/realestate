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

Everything is written to listener.log in this folder (kept to about 5 MB, the previous part in
listener.log.1): connecting, each announcement received, and each call to your command with the
exact command line, the details it was given, how long it took, its exit code and everything it
printed. Set VERBOSE=no in .env for a shorter log.
"""
import json, os, re, shutil, subprocess, sys, time, traceback, webbrowser
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNEL = 'mt:watch:added'
WATCHLIST = 'rows:data/watch/properties'
SEEN_FILE = os.path.join(HERE, 'seen.json')
LOG_FILE = os.path.join(HERE, 'listener.log')
PING_EVERY = 300        # seconds; keeps a quiet connection known-good without using many storage commands
RUN_TIMEOUT = 30 * 60
LOG_MAX = 5_000_000
OUTPUT_MAX = 20_000     # characters of your command's output kept in the log, per stream
VERBOSE = True


def _redact(text):
    """Never let the storage password reach the screen or the log."""
    return re.sub(r'(rediss?://[^:@/\s]*:)[^@\s]+@', r'\1***@', str(text))


def log(msg, level='INFO'):
    if level == 'DEBUG' and not VERBOSE:
        return
    stamp = time.strftime('%Y-%m-%d %H:%M:%S') + f'.{int(time.time() * 1000) % 1000:03d}'
    lines = _redact(msg).split('\n')
    text = '\n'.join([f'{stamp} {level:<5} {lines[0]}'] + [f'{"":>29}{x}' for x in lines[1:]])
    print(text, flush=True)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX:
            os.replace(LOG_FILE, LOG_FILE + '.1')
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(text + '\n')
    except OSError:
        pass


def debug(msg):
    log(msg, 'DEBUG')


def settings():
    out = {}
    path = os.path.join(HERE, '.env')
    if os.path.exists(path):
        with open(path, encoding='utf-8-sig') as f:
            for line in f:
                k, sep, v = line.strip().partition('=')
                if sep and not k.startswith('#'):
                    out[k.strip()] = v.strip().strip('"').strip("'").strip()
    for k in ('REDIS_URL', 'RUN', 'RUN_EXISTING', 'OPEN_LINK', 'VERBOSE'):
        out[k] = os.environ.get('MT_' + k) or out.get(k, '')
    if not out['REDIS_URL'].startswith('rediss://'):
        sys.exit('REDIS_URL is missing from listener/.env (it starts with rediss://). See settings.example.txt.')
    out['OPEN_LINK'] = out['OPEN_LINK'].lower() in ('1', 'yes', 'true')
    global VERBOSE
    VERBOSE = out['VERBOSE'].lower() not in ('0', 'no', 'false')
    if not out['RUN'] and not out['OPEN_LINK']:
        sys.exit('Set RUN (a command to run for each new home) or OPEN_LINK=yes in listener/.env.')
    out['RUN'], out['RUN_DIR'] = python_command(out['RUN'])
    return out


def python_command(run):
    """RUN=C:\\x\\script.py on its own would open the file with whatever Windows links .py files to
    (often an editor), so put Python in front of it. It then runs in the script's own folder."""
    m = re.match(r'^\s*(?:"([^"]+\.pyw?)"|(\S+\.pyw?))(?=\s|$)(.*)$', run, re.I)
    if not m:
        return run, HERE
    script = m.group(1) or m.group(2)
    full = script if os.path.isabs(script) else os.path.join(HERE, script)
    py = shutil.which('python') or shutil.which('py') or sys.executable
    return f'"{py}" "{script}"{m.group(3)}', os.path.dirname(full) or HERE


def connect(url):
    import redis   # pip install redis
    u = urlparse(url)
    log(f'Connecting to storage at {u.hostname}:{u.port or 6379} (redis-py {redis.__version__})')
    t = time.time()
    r = redis.from_url(url, decode_responses=True, socket_keepalive=True,
                       socket_connect_timeout=15, health_check_interval=0)
    r.ping()
    log(f'Connected in {(time.time() - t) * 1000:.0f} ms')
    return r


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
        url = str(home.get('url') or '')
        if url and not re.fullmatch(r'https://[a-z0-9.-]+/[A-Za-z0-9/_.+-]*', url):
            log(f'The link {url!r} has characters a listing link never has: not opening it or passing it on', 'WARN')
            url = home['url'] = ''
        mt = {'MT_ID': home['id'], **{'MT_' + k.upper(): str(home.get(k) or '') for k in ('url', 'address', 'suburb', 'postcode')}}
        label = (f"{home['address']}, {home.get('suburb', '')} {home.get('postcode', '')}".strip(', ')
                 if home.get('address') else url or home.get('suburb', '') or '(no address or link)')
        log(f'New home: {label} [id {home["id"]}]')
        debug('Home details from the watchlist:\n' + json.dumps(home, indent=2, ensure_ascii=False))
        if url and self.cfg.get('OPEN_LINK'):
            ok = webbrowser.open(url)
            log(f'Opened in your browser: {url}' if ok else f'Could not open your browser for {url}', 'INFO' if ok else 'WARN')
        elif self.cfg.get('OPEN_LINK'):
            log('No listing link to open for this home')
        if not self.cfg.get('RUN'):
            debug('RUN is empty in .env, so no command is run')
            return
        stdin = json.dumps(home)
        log(f'Calling your command: {self.cfg["RUN"]}')
        debug(f'  working folder: {self.cfg.get("RUN_DIR", HERE)}\n'
              + '\n'.join(f'  {k}={v}' for k, v in mt.items())
              + f'\n  input (JSON): {stdin}')
        t = time.time()
        try:
            p = subprocess.Popen(self.cfg['RUN'], shell=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                                 env=dict(os.environ, **mt), cwd=self.cfg.get('RUN_DIR', HERE))
            debug(f'  started, process id {p.pid}')
            try:
                out, err = p.communicate(stdin, timeout=RUN_TIMEOUT)
            except subprocess.TimeoutExpired:
                p.kill()
                out, err = p.communicate()
                log(f'Your command was stopped after {RUN_TIMEOUT // 60} minutes', 'ERROR')
        except OSError as e:
            log(f'Your command could not start: {e}', 'ERROR')
            return
        secs = time.time() - t
        for name, text in (('output', out), ('errors (stderr)', err)):
            text = (text or '').rstrip()
            if text:
                cut = f' (last {OUTPUT_MAX} characters)' if len(text) > OUTPUT_MAX else ''
                log(f'Your command printed {name}{cut}:\n' + text[-OUTPUT_MAX:], 'INFO' if name == 'output' else 'WARN')
            else:
                debug(f'Your command printed no {name}')
        log(f'Your command finished in {secs:.1f} s with exit code {p.returncode}'
            + ('' if p.returncode == 0 else ' (not 0: it reported a problem)'), 'INFO' if p.returncode == 0 else 'ERROR')

    def handle(self, r, rid, fallback=None):
        if rid in self.seen:
            debug(f'Home {rid} was already handled, so it is skipped')
            return
        self.seen.add(rid)
        self.save_seen()          # before running, so a crash never runs it twice
        self.run(self.home(r, rid, fallback))

    def catch_up(self, r):
        ids = set(r.hkeys(WATCHLIST))
        new = ids - self.seen
        log(f'Checking for homes added while not listening: {len(ids)} on the watchlist, '
            f'{len(ids & self.seen)} already handled, {len(new)} new')
        if self.first_run and self.cfg.get('RUN_EXISTING', '').lower() not in ('1', 'yes', 'true'):
            self.seen |= ids
            self.save_seen()
            log(f'First start: {len(ids)} homes already on the watchlist are marked as done. '
                'Only homes added from now on will run your command.')
        else:
            if new:
                log(f'Catching up on {len(new)} home(s): ' + ', '.join(sorted(new)))
            for rid in sorted(new):
                self.handle(r, rid)
        self.first_run = False

    def listen_once(self):
        r = self.client or connect(self.cfg['REDIS_URL'])
        p = r.pubsub(ignore_subscribe_messages=True)
        p.subscribe(CHANNEL)      # subscribe first, then catch up, so nothing slips in between
        debug(f'Subscribed to announcements on "{CHANNEL}"')
        self.catch_up(r)
        log('Listening for new homes... (Ctrl+C to stop)')
        last_ping = time.time()
        while True:
            m = p.get_message(timeout=30)
            if m and m.get('type') == 'message':
                log(f'Announcement received: {m["data"]}')
                try:
                    msg = json.loads(m['data'])
                    self.handle(r, str(msg['id']), msg)
                except (ValueError, KeyError, TypeError):
                    log('That announcement was not a new home, so it was ignored', 'WARN')
            elif m:
                debug(f'Storage message: {m}')
            if time.time() - last_ping > PING_EVERY:
                t = time.time()
                p.ping()
                last_ping = time.time()
                debug(f'Connection check OK ({(last_ping - t) * 1000:.0f} ms); still listening')

    def forever(self):
        wait = 5
        while True:
            try:
                self.listen_once()
            except KeyboardInterrupt:
                log('Stopped')
                return
            except Exception as e:   # connection dropped, PC woke from sleep, network change...
                log(f'Connection lost ({type(e).__name__}: {e}); retrying in {wait}s', 'WARN')
                debug(traceback.format_exc().rstrip())
                self.client = None
                time.sleep(wait)
                wait = min(wait * 2, 120)
            else:
                wait = 5


def main(argv):
    cfg = settings()
    lst = Listener(cfg)
    u = urlparse(cfg['REDIS_URL'])
    log(f'Listener starting (Python {sys.version.split()[0]}, process id {os.getpid()})')
    debug(f'  settings file: {os.path.join(HERE, ".env")}\n'
          f'  storage: {u.hostname}:{u.port or 6379}\n'
          f'  RUN: {cfg["RUN"] or "(empty: no command)"}\n'
          f'  OPEN_LINK: {"yes" if cfg["OPEN_LINK"] else "no"}\n'
          f'  RUN_EXISTING: {cfg.get("RUN_EXISTING") or "no"}\n'
          f'  homes already handled: {len(lst.seen)}{" (first start)" if lst.first_run else ""}\n'
          f'  log file: {LOG_FILE}')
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
