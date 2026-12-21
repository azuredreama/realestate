"""Look up watched homes: PropRadar (property details, for sale or sold) and Vicmap (planning, flood, nearby).

POST                     signed in: runs right after you add a home, so its details show within seconds.
GET                      Vercel's daily cron (with CRON_SECRET): re-checks homes as the scripts' rules say.

It runs the same two scripts the Claude scheduled tasks used (lib/), unchanged apart from where the PropRadar
key comes from, so the credit budget and re-check rules stay the same. Only one run at a time.
"""
import contextlib, importlib.util, io, json, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from _common import Base, get_rows, get_csv, put_csv, store, CREDITS_KEY

LIB = os.path.join(os.path.dirname(HERE), 'lib')
LOCK = 'lock:lookup'


def _run_script(name, args):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LIB, name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out, old = io.StringIO(), sys.argv
    sys.argv = [name + '.py'] + args
    try:
        with contextlib.redirect_stdout(out):
            mod.main()
    except SystemExit:
        pass
    except Exception as e:
        out.write(f'FAILED: {type(e).__name__}')
    finally:
        sys.argv = old
    return out.getvalue().strip()


def run_lookups():
    with tempfile.TemporaryDirectory() as tmp:
        wl = os.path.join(tmp, 'watchlist.jsonl')
        with open(wl, 'w', encoding='utf-8') as f:
            for r in get_rows('data/watch/properties'):
                f.write(json.dumps(r) + '\n')
        report = {}
        for ds, script in (('property_details', 'watch_properties'), ('property_research', 'property_research')):
            cur, out = os.path.join(tmp, ds + '.csv'), os.path.join(tmp, 'out_' + ds)
            text = get_csv(ds)
            if text is not None:
                with open(cur, 'w', encoding='utf-8', newline='') as f:
                    f.write(text)
            msg = _run_script(script, [wl, cur if text is not None else '-', out])
            new = os.path.join(out, ds + '.csv')
            if os.path.exists(new):
                with open(new, encoding='utf-8', newline='') as f:
                    new_text = f.read()
                if new_text != text and not (script == 'property_research' and 'UPDATED: 0 researched' in msg):
                    put_csv(ds, new_text)
            report[ds] = msg
            if ds == 'property_details':      # the month's PropRadar balance, for the watchlist page
                left = [int(x) for x in __import__('re').findall(r'CREDITS: (\d+)', msg)]
                if left:
                    store().cmd('SET', CREDITS_KEY, json.dumps({'left': left[-1], 'checked_at': __import__('time').strftime('%Y-%m-%dT%H:%M:%SZ', __import__('time').gmtime())}))
        return report


class handler(Base):
    def _go(self):
        db = store()
        if not db.cmd('SET', LOCK, '1', 'NX', 'EX', 120):
            return self.send(409, {'error': 'A lookup is already running. Try again in a minute.'})
        try:
            self.send(200, run_lookups())
        finally:
            db.cmd('DEL', LOCK)

    def post(self):
        if not self.signed_in():
            return self.send(401, {'error': 'sign in'})
        self._go()

    def get(self):
        if not self.token_ok('CRON_SECRET'):
            return self.send(401, {'error': 'cron only'})
        self._go()
