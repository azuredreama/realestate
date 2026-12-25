// Runtime for the tracker page outside Claude: provides the `dash` and `claude.use('db')` calls the page
// was written against, loading data from this app's API, behind the passcode screen.
(() => {
  'use strict';
  const PALETTE = ['#2b6cb0', '#d97706', '#2f855a', '#b83280', '#6b46c1', '#8a7a12', '#c53030', '#2c7a7b'];
  const state = new Map();      // dataset id -> {status, data, columns, message, version}
  const calcs = new Map();      // calc id -> {inputs, fn, cache}
  const draws = new Map();      // drawing name -> [spec]
  const made = new WeakMap();   // element -> value returned by mount()
  const onDataFns = [];
  let defs = {};                // dataset definitions from datasets.json
  let signedIn = false;
  let scheduled = false, started = false;

  // ---------- data ----------
  const parseCsv = (text) => {
    const head = text.split(/\r?\n/, 1)[0];
    const counts = [',', ';', '\t'].map((c) => [c, head.split(c).length]);
    const delim = counts.sort((a, b) => b[1] - a[1])[0][0];
    const rows = d3.dsvFormat(delim).parse(text, (r) => { for (const k in r) if (r[k] === '') r[k] = null; return r; });
    return rows;
  };

  const setState = (id, patch) => {
    const prev = state.get(id) || { version: 0 };
    state.set(id, { ...prev, ...patch, version: prev.version + 1 });
    schedule();
  };

  const load = async (id) => {
    const def = defs[id];
    if (!def) { setState(id, { status: 'missing', data: [], message: 'Unknown dataset' }); return; }
    try {
      if (def.kind === 'store') {
        const r = await fetch(`/api/rows?path=${encodeURIComponent(def.path)}`, { credentials: 'same-origin' });
        if (r.status === 401) { setState(id, { status: 'declined', data: [], message: 'Sign in to see this.' }); return; }
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const rows = (await r.json()).rows.map((x) => ({ ...x.data, id: x.id }));
        const cols = [...new Set(rows.flatMap((x) => Object.keys(x)))];
        rows.columns = cols;
        setState(id, { status: 'ok', data: rows, columns: cols, message: '' });
        return;
      }
      const r = await fetch(`/api/dataset?id=${encodeURIComponent(id)}`, { credentials: 'same-origin' });
      if (r.status === 401) { setState(id, { status: 'declined', data: [], message: 'Sign in to see this.' }); return; }
      if (r.status === 404) { setState(id, { status: 'error', data: [], message: 'No data yet.' }); return; }
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const rows = parseCsv(await r.text());
      setState(id, { status: 'ok', data: rows, columns: rows.columns, message: '', updatedAt: r.headers.get('X-Updated-At') || '' });
    } catch (e) {
      setState(id, { status: 'error', data: [], message: String(e.message || e) });
    }
  };

  const RANK = { error: 5, missing: 5, declined: 4, connect: 3, loading: 2, ok: 0 };
  const data = (id) => {
    if (calcs.has(id)) return calcValue(id);
    let s = state.get(id);
    if (!s) { state.set(id, { status: 'loading', data: [], version: 0 }); s = state.get(id); load(id); }
    return { status: s.status, data: s.data, columns: s.columns || [], message: s.message || '', refreshing: false, truncated: false, meta: {} };
  };

  const calcValue = (id) => {
    const c = calcs.get(id);
    const ins = c.inputs.map((i) => data(i));
    const worst = ins.reduce((w, x) => (RANK[x.status] > RANK[w] ? x.status : w), 'ok');
    if (worst !== 'ok') return { status: worst, data: null, columns: [], message: '', refreshing: false, truncated: false, meta: {} };
    const sig = c.inputs.map((i) => (calcs.has(i) ? JSON.stringify(calcValue(i).data) : (state.get(i) || {}).version)).join('|');
    if (c.sig !== sig) {
      try { c.value = c.fn(...ins.map((x) => x.data)); c.status = 'ok'; c.message = ''; }
      catch (e) { c.value = null; c.status = 'error'; c.message = String(e.message || e); console.error(`calc ${id}`, e); }
      c.sig = sig;
    }
    return { status: c.status, data: c.value, columns: Array.isArray(c.value) && c.value[0] ? Object.keys(c.value[0]) : [], message: c.message, refreshing: false, truncated: false, meta: {} };
  };

  // ---------- drawing ----------
  const visible = (el) => !el.closest('[hidden]');
  const runDraw = (name) => {
    for (const spec of draws.get(name) || []) {
      document.querySelectorAll(`[data-draw="${CSS.escape(name)}"]`).forEach((el) => {
        if (!visible(el)) return;
        try {
          if (typeof spec === 'function') spec(el);
          else {
            if (!made.has(el)) { el.replaceChildren(); made.set(el, spec.mount ? spec.mount(el) : undefined); }
            if (spec.update) spec.update(el, made.get(el));
          }
        } catch (e) {
          console.error(`drawing ${name}`, e);
          if (spec && spec.unmount) { try { spec.unmount(el, made.get(el)); } catch {} made.delete(el); }
        }
      });
    }
  };
  const runAll = () => {
    scheduled = false;
    if (!started) return;
    for (const fn of onDataFns) { try { fn(); } catch (e) { console.error('onData', e); } }
    for (const name of draws.keys()) runDraw(name);
    // As the dashboard template did: drop a mark's loading placeholder once its sources have answered.
    document.querySelectorAll('.dash-skeleton[data-source]').forEach((el) => {
      const ids = el.getAttribute('data-source').split(/\s+/).filter(Boolean);
      if (ids.every((id) => data(id).status !== 'loading')) el.classList.remove('dash-skeleton');
    });
  };
  function schedule() { if (!scheduled) { scheduled = true; requestAnimationFrame(runAll); } }

  const dash = {
    data,
    colors: PALETTE,
    calc(id, spec) { calcs.set(id, { inputs: spec.inputs || [], fn: spec.fn, sig: null, value: null, status: 'loading' }); },
    loader() {},
    draw(name, spec) {
      if (spec === undefined) { runDraw(name); return; }
      if (!draws.has(name)) draws.set(name, []);
      draws.get(name).push(spec);
      if (started) schedule();
    },
    onData(fn) { onDataFns.push(fn); if (started) { try { fn(); } catch (e) { console.error(e); } } },
    refresh(id) { if (calcs.has(id)) return; state.delete(id); schedule(); },
    params: () => ({}),
    setParams() {},
    resetParams() {},
    setLink(name) { try { history.replaceState(null, '', name ? `#${name}` : location.pathname); } catch {} },
  };
  window.dash = dash;

  // ---------- saved rows (the page's claude.use('db')) ----------
  const call = async (method, url, body) => {
    const r = await fetch(url, { method, credentials: 'same-origin', headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  };
  const idFor = (coll) => Object.keys(defs).find((k) => defs[k].kind === 'store' && defs[k].path === coll);
  const changed = (coll) => { const id = idFor(coll); if (id) { state.delete(id); schedule(); } };
  const WATCH = 'data/watch/properties';
  // Lookups run right after an add, and again each morning for anything that couldn't be done then.
  const DAILY = () => 'after the morning check';
  const lookupSoon = () => {
    if (window.mt) window.mt.nextCheck = () => 'in a few seconds';
    fetch('/api/lookup', { method: 'POST', credentials: 'same-origin' })
      .catch(() => {})
      .finally(() => {
        if (window.mt) window.mt.nextCheck = DAILY;
        ['property_details', 'property_research'].forEach((d) => state.delete(d));
        schedule();
      });
  };
  const db = {
    collection: (coll) => ({
      add: async (row) => { const r = await call('POST', '/api/rows', { path: coll, data: row }); changed(coll); if (coll === WATCH) lookupSoon(); return { id: r.saved[0] }; },
      doc: (id) => db.doc(`${coll}/${id}`),
    }),
    // Add a home by its listing link; the server reads the address from the link's text.
    watchLink: async (url, note) => {
      const r = await fetch('/api/listing', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url, note, link_only: true }) });
      const body = await r.json().catch(() => ({}));
      if (r.status === 401 || r.status === 403 || r.status >= 500) throw new Error(`HTTP ${r.status}`);
      if (body.added) { changed(WATCH); if (body.address) lookupSoon(); }
      return body;
    },
    // Section 32 reviews: the PDF goes up in pieces, then the listener on the owner's PC reviews it.
    s32: {
      upload: async (file, meta, onProgress) => {
        const post = async (body) => {
          const r = await fetch('/api/s32', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
          const j = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
          return j;
        };
        const { id, chunk_chars: chars } = await post({ action: 'start', filename: file.name, size: file.size, ...meta });
        changed('data/s32/reports');
        const step = Math.floor(chars / 4) * 3;            // bytes per piece, so its base64 fits
        const parts = Math.ceil(file.size / step);
        for (let n = 0; n < parts; n++) {
          const buf = new Uint8Array(await file.slice(n * step, (n + 1) * step).arrayBuffer());
          let bin = '';
          for (let i = 0; i < buf.length; i += 0x8000) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
          await post({ action: 'chunk', id, n, data: btoa(bin) });
          if (onProgress) onProgress((n + 1) / parts);
        }
        const done = await post({ action: 'done', id, parts });
        changed('data/s32/reports');
        return done;
      },
      retry: async (id) => { await call('POST', '/api/s32', { action: 'retry', id }); changed('data/s32/reports'); },
      redo: async (id) => { await call('POST', '/api/s32', { action: 'redo', id }); changed('data/s32/reports'); },
      remove: async (id) => { await call('POST', '/api/s32', { action: 'delete', id }); changed('data/s32/reports'); },
      // questions about a finished review; the listener answers them with Claude Code on the owner's PC
      ask: async (id, text) => {
        const r = await fetch('/api/s32', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'ask', id, text, lang: window.MT_LANG || 'en' }) });
        const j = await r.json().catch(() => ({}));
        return r.ok ? j : { error: j.error || `HTTP ${r.status}` };
      },
      // a finished review's PDF, joined from its stored pieces, as a Blob
      pdf: async (id, parts) => {
        const bytes = [];
        for (let n = 0; n < parts; n++) {
          const r = await fetch(`/api/s32?pdf=${encodeURIComponent(id)}&n=${n}`, { credentials: 'same-origin' });
          if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || `HTTP ${r.status}`);
          const b = atob((await r.json()).data);
          const a = new Uint8Array(b.length);
          for (let i = 0; i < b.length; i++) a[i] = b.charCodeAt(i);
          bytes.push(a);
        }
        return new Blob(bytes, { type: 'application/pdf' });
      },
      chat: async (id) => {
        const r = await fetch(`/api/s32?chat=${encodeURIComponent(id)}`, { credentials: 'same-origin', cache: 'no-store' });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
      },
    },
    doc: (path) => {
      const i = path.lastIndexOf('/'), coll = path.slice(0, i), id = path.slice(i + 1);
      return {
        set: async (row) => { await call('POST', '/api/rows', { path: coll, id, data: row }); changed(coll); if (coll === WATCH) lookupSoon(); },
        delete: async () => { await call('DELETE', `/api/rows?path=${encodeURIComponent(coll)}&id=${encodeURIComponent(id)}`); changed(coll); },
      };
    },
  };
  window.claude = { use: async (name) => (name === 'db' && signedIn ? db : null) };

  // ---------- new data from elsewhere (another person, the extension, an import from your PC) ----------
  // While the page is in view, ask every 15 seconds whether anything was saved; if so, fetch again
  // what's already on screen. Data already shown stays until the new copy arrives.
  let lastChange = null;
  // the listener on the owner's PC: it reports in every minute, and the report lapses 3 minutes after it stops
  const showPC = (alive) => {
    const el = document.getElementById('pc-status');
    if (!el) return;
    el.hidden = false;
    const on = !!(alive && alive.t);
    el.className = `app-pc ${on ? (alive.busy ? 'on busy' : 'on') : 'off'}`;
    el.lastElementChild.textContent = on ? (alive.busy ? 'Your PC: working' : 'Your PC: online') : 'Your PC: offline';
    el.title = on
      ? `The listener on your PC is running (last report ${new Date(alive.t).toLocaleTimeString()}). Section 32 reviews and questions are handled straight away.`
      : 'The listener on your PC isn\u2019t running (or the PC is off or asleep). New Section 32 reviews and questions wait until it\u2019s back.';
    window.MT_LISTENER = { on, ...(alive || {}) };
  };
  // the month's PropRadar balance, as the last lookup read it
  const showCredits = (c) => {
    const was = JSON.stringify(window.MT_CREDITS || null), now = JSON.stringify(c || null);
    window.MT_CREDITS = c || null;
    if (was !== now) window.dispatchEvent(new CustomEvent('mt-credits'));
  };
  const checkChanges = async () => {
    if (!signedIn || document.hidden) return;
    try {
      const s = await fetch('/api/session', { credentials: 'same-origin' }).then((r) => r.json());
      if (s.signed_in) { showPC(s.listener); showCredits(s.credits); }
      if (!s.signed_in || s.changed == null) return;
      if (lastChange !== null && s.changed !== lastChange) {
        for (const [id, st] of state) if (st.status !== 'loading') load(id);
      }
      lastChange = s.changed;
    } catch {}
  };
  // Every 15 seconds; every 4 while the page sets window.MT_FAST (e.g. a Section 32 review is running).
  const tick = () => setTimeout(async () => { await checkChanges(); tick(); }, window.MT_FAST ? 4000 : 15000);
  tick();
  document.addEventListener('visibilitychange', checkChanges);
  window.addEventListener('mt-lang', () => schedule());     // redraw in the new language

  // ---------- passcode screen, then the dashboard ----------
  window.MT_RUNTIME = 6;     // raise when page.html starts needing something new from this file
  const boot = async () => {
    const [d, page] = await Promise.all([
      fetch('/datasets.json', { cache: 'no-cache' }).then((r) => r.json()),
      fetch('/page.html', { cache: 'no-cache' }).then((r) => r.text()),
    ]);
    defs = d;
    if (window.mtI18nStart) window.mtI18nStart();
    document.getElementById('gate').hidden = true;
    document.getElementById('app-bar').hidden = false;
    const root = document.getElementById('dash-root');
    root.hidden = false;
    root.innerHTML = page;   // the page's own HTML, from this app
    for (const old of root.querySelectorAll('script')) {
      const el = document.createElement('script');
      el.textContent = `(() => {\n${old.textContent}\n})();`;
      old.replaceWith(el);
    }
    started = true;
    // sticky bars stack under the top bar: keep their offsets in step with their real heights
    const bar = document.getElementById('app-bar'), pages = root.querySelector('.mt-pages');
    const heights = () => {
      document.documentElement.style.setProperty('--app-bar-h', `${bar.offsetHeight}px`);
      if (pages) document.documentElement.style.setProperty('--mt-pages-h', `${pages.offsetHeight}px`);
    };
    if (window.ResizeObserver) { const ro = new ResizeObserver(heights); ro.observe(bar); if (pages) ro.observe(pages); }
    heights();
    if (window.mt) window.mt.nextCheck = DAILY;
    // Redraw when something is really shown or hidden. Setting hidden on an element that's already hidden is also
    // reported here; a drawing that does that must not set off another redraw, or the page redraws forever.
    new MutationObserver((muts) => { if (muts.some((m) => (m.oldValue === null) === m.target.hasAttribute('hidden'))) schedule(); })
      .observe(root, { attributes: true, attributeFilter: ['hidden'], attributeOldValue: true, subtree: true });
    let w = innerWidth;
    addEventListener('resize', () => { if (innerWidth !== w) { w = innerWidth; schedule(); } });
    runAll();
    // The page opens the tab named in the address (#...) itself on load; repeat it now it exists.
    if (location.hash) dispatchEvent(new HashChangeEvent('hashchange'));
  };

  const start = async () => {
    if (window.mtLangSwitch) {
      document.getElementById('signout').before(window.mtLangSwitch());
      document.getElementById('signin-form').prepend(window.mtLangSwitch());
    }
    document.getElementById('signout').addEventListener('click', async () => {
      await fetch('/api/session', { method: 'DELETE', credentials: 'same-origin' });
      location.reload();
    });
    const s = await fetch('/api/session', { credentials: 'same-origin' }).then((r) => r.json()).catch(() => ({ signed_in: false }));
    if (s.signed_in) { signedIn = true; lastChange = s.changed ?? null; showPC(s.listener); showCredits(s.credits); boot(); return; }
    const gate = document.getElementById('gate'), form = document.getElementById('signin-form'), msg = document.getElementById('signin-msg');
    gate.hidden = false;
    form.elements.passcode.focus();
    form.addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const btn = form.querySelector('button'); btn.disabled = true; msg.textContent = '';
      try {
        const r = await fetch('/api/session', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ passcode: form.elements.passcode.value }) });
        if (r.ok) { signedIn = true; boot(); return; }
        const j = await r.json().catch(() => ({}));
        msg.textContent = j.error || 'That didn\'t work. Try again.';
      } catch { msg.textContent = 'Couldn\'t reach the app. Check your connection.'; }
      form.elements.passcode.value = ''; form.elements.passcode.focus(); btn.disabled = false;
    });
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
