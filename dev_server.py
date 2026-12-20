"""Run the app on this computer for testing: python dev_server.py [port]

Serves public/ and the api/ functions the way Vercel does, with storage in .devstore.json.
Set APP_PASSCODE (and optionally PROPRADAR_API_KEY) in the environment first.
"""
import importlib.util, os, sys
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
API = os.path.join(ROOT, 'api')
sys.path.insert(0, API)


def api_handler(name):
    path = os.path.join(API, name + '.py')
    if name.startswith('_') or not os.path.exists(path):
        return None
    spec = importlib.util.spec_from_file_location('api_' + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.handler


class Dev(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=os.path.join(ROOT, 'public'), **k)

    def _api(self, method):
        if not self.path.startswith('/api/'):
            return False
        name = self.path[5:].split('?')[0].strip('/')
        cls = api_handler(name)
        if cls is None:
            self.send_error(404)
            return True
        self.__class__ = cls      # hand this parsed request to the API function's handler
        getattr(self, method)()
        return True

    def do_GET(self):
        if not self._api('do_GET'):
            super().do_GET()

    def do_POST(self):
        if not self._api('do_POST'):
            self.send_error(405)

    def do_DELETE(self):
        if not self._api('do_DELETE'):
            self.send_error(405)


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
    print(f'http://127.0.0.1:{port}')
    ThreadingHTTPServer(('127.0.0.1', port), Dev).serve_forever()
