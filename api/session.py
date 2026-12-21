"""Sign in with the passcode (POST), see whether you're signed in (GET), sign out (DELETE)."""
import hmac, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import (Base, COOKIE, SESSION_DAYS, MAX_FAILS_PER_IP, LOCK_SECONDS, MAX_FAILS_GLOBAL,
                     changed_and_listener, make_session, store)


def _cookie(value, max_age):
    secure = '; Secure' if os.environ.get('VERCEL') else ''
    return ('Set-Cookie', f'{COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}')


class handler(Base):
    def get(self):
        ok = self.signed_in()
        if not ok:
            return self.send(200, {'signed_in': False})
        changed, alive, credits = changed_and_listener()
        # alive: {t, busy} while the listener on the owner's PC is running; None once it has been gone 3 minutes
        self.send(200, {'signed_in': True, 'changed': changed, 'listener': alive, 'credits': credits})

    def post(self):
        want = os.environ.get('APP_PASSCODE', '').strip()
        if not want:
            return self.send(503, {'error': 'Sign-in is not set up yet (APP_PASSCODE).'})
        db, ip_key = store(), 'fail:' + self.ip()
        if int(db.cmd('GET', ip_key) or 0) >= MAX_FAILS_PER_IP or int(db.cmd('GET', 'fail:all') or 0) >= MAX_FAILS_GLOBAL:
            return self.send(429, {'error': 'Too many wrong tries. Wait 15 minutes and try again.'})
        body = self.body_json() or {}
        got = str(body.get('passcode') or '')[:100]
        if not hmac.compare_digest(got.encode(), want.encode()):
            if db.cmd('INCR', ip_key) == 1:
                db.cmd('EXPIRE', ip_key, LOCK_SECONDS)
            if db.cmd('INCR', 'fail:all') == 1:
                db.cmd('EXPIRE', 'fail:all', 3600)
            return self.send(401, {'error': "That passcode isn't right."})
        db.cmd('DEL', ip_key)
        token = make_session()
        if body.get('want_token'):   # the browser extension keeps this token instead of a cookie
            return self.send(200, {'signed_in': True, 'token': token})
        self.send(200, {'signed_in': True}, headers=[_cookie(token, SESSION_DAYS * 86400)])

    def delete(self):
        self.send(200, {'signed_in': False}, headers=[_cookie('', 0)])
