"""Send datasets and saved rows to the app (once, after setting it up; the weekly refresh does this after).

python seed.py <app url> <folder>
  <folder>/*.csv            each is sent as the dataset of the same name
  <folder>/watchlist.jsonl  your watchlist, one {"id", "data"} per line
  <folder>/sales.jsonl      your collected sales, the same way
The refresh token is read from the REFRESH_TOKEN environment variable and never printed.
"""
import glob, json, os, sys, urllib.request


def send(url, body, ctype):
    req = urllib.request.Request(url, data=body, method='POST', headers={
        'Authorization': 'Bearer ' + os.environ['REFRESH_TOKEN'], 'Content-Type': ctype})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status


def main():
    base, folder = sys.argv[1].rstrip('/'), sys.argv[2]
    for f in sorted(glob.glob(os.path.join(folder, '*.csv'))):
        ds = os.path.splitext(os.path.basename(f))[0]
        with open(f, 'rb') as fh:
            print(ds, send(f'{base}/api/dataset?id={ds}', fh.read(), 'text/csv'))
    for name, coll in (('watchlist', 'data/watch/properties'), ('sales', 'data/sales/rows')):
        p = os.path.join(folder, name + '.jsonl')
        if not os.path.exists(p):
            continue
        rows = []
        for line in open(p, encoding='utf-8'):
            if '{' in line:
                o = json.loads(line[line.index('{'):])
                rows.append({'id': o['id'], 'data': o['data']})
        for i in range(0, len(rows), 500):
            print(name, send(f'{base}/api/rows', json.dumps({'path': coll, 'rows': rows[i:i + 500]}).encode(), 'application/json'))


if __name__ == '__main__':
    main()
