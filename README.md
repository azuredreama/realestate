# Melbourne property tracker (web app)

The tracker page, hosted on Vercel. Everyone sees a passcode screen first; nothing else, and no data, is shown until the passcode is entered. The code holds no data or secrets: all data lives in the app's storage, loaded once with `seed.py` and then kept current by the weekly refresh.

## How it fits together

| Part | What it does |
|---|---|
| `public/page.html` | The dashboard page itself (the same HTML as the Claude dashboard). |
| `public/runtime.js` | The passcode screen, then loads data and draws the page (replaces the Claude dashboard template). |
| `public/theme.css` | Colours, fonts and spacing, light and dark. |
| `api/session.py` | Passcode sign-in. Five wrong tries lock that connection out for 15 minutes. |
| `api/rows.py` | Your watchlist and collected sales. |
| `api/dataset.py` | Stored datasets, sent by the weekly refresh. |
| `api/lookup.py` | Looks up homes on PropRadar and Vicmap right after you add one, and once a day (07:00 Melbourne time in summer). |
| `lib/` | The lookup scripts, the same as the Claude scheduled tasks used. |

## Setting it up on Vercel (once)

1. Put this `web` folder in a GitHub repository (private is fine).
2. In Vercel: Add New > Project > import that repository. Framework preset: Other. Root directory: the folder holding `vercel.json`.
3. In the project: Storage > Create > Upstash (Redis), free plan, and connect it to the project. This adds the storage settings itself.
4. Settings > Environment Variables, add:
   - `APP_PASSCODE`: your passcode
   - `SESSION_SECRET`, `REFRESH_TOKEN`, `CRON_SECRET`: long random text each (for example from a password generator)
   - `PROPRADAR_API_KEY`: your PropRadar key
5. Deployments > Redeploy, so the settings take effect.
6. Load your current data once: `REFRESH_TOKEN=... python seed.py https://<your-app>.vercel.app <folder>` (a folder of the CSVs, plus watchlist.jsonl; kept out of GitHub).

## Running it on this computer

```
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
APP_PASSCODE=... .venv/Scripts/python dev_server.py
```
Then open http://127.0.0.1:8787. Data is kept in `.devstore.json`; CSVs in a local `data/` folder are used when nothing is stored. Without `PROPRADAR_API_KEY` the PropRadar lookup is skipped and uses no credits.

## Running your own script when a home is added

`listener/listener.py` runs on your PC and starts a command of yours within about a second of anyone
adding a home to the watchlist (from the page or the browser extension). It connects out to the same
Upstash storage the app uses, so nothing on your PC is opened to the internet. When it starts, it also
catches up on homes added while it wasn't running.

1. `pip install redis` (already done in `.venv`).
2. Copy `listener/settings.example.txt` to `listener/.env` and fill in REDIS_URL and RUN.
3. Run `python listener/listener.py`, or double-click `listener/start-listener.cmd` to run it with no window.
   Its messages go to `listener/listener.log`.
