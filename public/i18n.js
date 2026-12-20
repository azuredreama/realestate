// Language: English (as written) or Korean. The choice is kept in this browser only, so two people can use the
// app at the same time in different languages.
// Switching is instant (no reload). In Korean, every piece of wording on screen is swapped for its translation
// as it appears; switching back puts the English back. Wording that hasn't
// been translated yet is sent to the app, and the listener on the owner's PC translates it with Claude Code;
// it shows in English until then (usually under a minute, while that PC is on).
(() => {
  'use strict';
  const KEY = 'mt-lang';
  let lang = 'en';
  try { lang = localStorage.getItem(KEY) === 'ko' ? 'ko' : 'en'; } catch {}
  window.MT_LANG = lang;
  document.documentElement.lang = lang === 'ko' ? 'ko' : 'en-AU';

  // Wording needed before signing in (the server's translations need a session).
  const BUILT_IN = {
    'Melbourne property tracker': '멜버른 부동산 트래커',
    'Melbourne property market tracker': '멜버른 부동산 시장 트래커',
    'Enter the passcode to open it.': '열려면 비밀번호를 입력하세요.',
    'Passcode': '비밀번호',
    'Open': '열기',
    'Sign out': '로그아웃',
    "That passcode isn't right.": '비밀번호가 맞지 않습니다.',
    'Too many wrong tries. Wait 15 minutes and try again.': '잘못된 시도가 너무 많습니다. 15분 후에 다시 시도하세요.',
    "That didn't work. Try again.": '실패했습니다. 다시 시도하세요.',
    "Couldn't reach the app. Check your connection.": '앱에 연결할 수 없습니다. 인터넷 연결을 확인하세요.',
    'Language': '언어',
    'Your PC: online': '내 PC: 온라인',
    'Your PC: working': '내 PC: 작업 중',
    'Your PC: offline': '내 PC: 오프라인',
  };
  const CACHE = 'mt-i18n-ko';
  let dict = { ...BUILT_IN };
  try { Object.assign(dict, JSON.parse(localStorage.getItem(CACHE) || '{}')); } catch {}

  // "12 red flags" and "3 red flags" are one entry: numbers become {0}, {1}...
  const NUM = /\d+(?:[.,:]\d+)*/g;
  const keyOf = (text) => {
    const nums = [];
    const key = text.replace(NUM, (m) => `{${nums.push(m) - 1}}`);
    return { key, nums };
  };
  const HANGUL = /[\uac00-\ud7a3]/;
  const worth = (t) => t.length <= 1500 && /[A-Za-z]{2}/.test(t) && !HANGUL.test(t) && !/^https?:\/\//.test(t);
  const missing = new Set();
  const lookup = (raw) => {
    const text = raw.replace(/\s+/g, ' ').trim();
    if (!text || !worth(text)) return null;
    const { key, nums } = keyOf(text);
    const tr = dict[key];
    if (tr == null) { missing.add(key); return null; }
    const out = tr.replace(/\{(\d+)\}/g, (m, i) => (nums[+i] != null ? nums[+i] : m));
    const lead = raw.match(/^\s*/)[0], trail = raw.match(/\s*$/)[0];
    return lead + out + trail;
  };
  // for code that builds text itself
  window.mtT = (text) => (lang === 'en' ? text : lookup(String(text)) || text);
  const orig = new Map();          // text node -> its English, for switching back
  const ATTR_O = (a) => `i18nO${a.replace('-', '')}`;

  const SKIP = 'script,style,textarea,code,pre,[data-no-i18n],[translate="no"]';
  const ATTRS = ['placeholder', 'aria-label', 'title'];
  const done = new WeakMap();      // text node -> the translation we put there (so our own change isn't redone)
  const fixText = (node) => {
    if (lang === 'en') return;
    const p = node.parentElement;
    if (!p || p.closest(SKIP)) return;
    if (done.get(node) === node.data) return;
    const out = lookup(node.data);
    if (out != null && out !== node.data) {           // not translated yet: look again later
      orig.set(node, node.data); node.data = out; done.set(node, out);
    }
  };
  const fixAttrs = (el) => {
    if (lang === 'en' || el.closest(SKIP)) return;
    for (const a of ATTRS) {
      const v = el.getAttribute(a);
      if (!v || el.dataset[`i18n${a.replace('-', '')}`] === v) continue;
      const out = lookup(v);
      if (out != null && out !== v) { el.dataset[ATTR_O(a)] = v; el.setAttribute(a, out); el.dataset[`i18n${a.replace('-', '')}`] = out; }
    }
  };
  const walk = (root) => {
    if (!root) return;
    if (root.nodeType === 3) { fixText(root); return; }
    if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let n = w.nextNode(); n; n = w.nextNode()) fixText(n);
    if (root.nodeType === 1 && root.matches(ATTRS.map((a) => `[${a}]`).join(','))) fixAttrs(root);
    if (root.querySelectorAll) root.querySelectorAll(ATTRS.map((a) => `[${a}]`).join(',')).forEach(fixAttrs);
    if (lang !== 'en' && document.title) { const t = lookup(document.title); if (t) { titleEn = document.title; document.title = t; } }
    askLater();
  };

  let titleEn = '';
  // back to English: every piece we changed gets its English back
  const undo = () => {
    for (const [node, en] of orig) if (node.isConnected && node.data === done.get(node)) node.data = en;
    orig.clear();
    for (const a of ATTRS) {
      document.querySelectorAll(`[data-${ATTR_O(a).replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}]`).forEach((el) => {
        el.setAttribute(a, el.dataset[ATTR_O(a)]); delete el.dataset[ATTR_O(a)]; delete el.dataset[`i18n${a.replace('-', '')}`];
      });
    }
    if (titleEn) document.title = titleEn;
  };

  // ---------- fetching translations, and asking for the missing ones ----------
  let signedIn = false, askTimer = null, pollTimer = null, polls = 0;
  const sent = new Set();
  const askLater = () => {
    if (lang === 'en' || !signedIn || askTimer) return;
    askTimer = setTimeout(ask, 1500);
  };
  const ask = async () => {
    askTimer = null;
    const all = [...missing].filter((k) => !(k in dict) && !sent.has(k));
    const list = all.slice(0, 300);
    missing.clear();
    all.slice(300).forEach((k) => missing.add(k));      // the rest go in the next request
    if (missing.size) askTimer = setTimeout(ask, 1000);
    if (!list.length) return;
    list.forEach((k) => sent.add(k));
    try {
      await fetch('/api/i18n', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ lang, strings: list }) });
    } catch {}
    polls = 0; poll();
  };
  const fetchDict = async () => {
    const r = await fetch(`/api/i18n?lang=${lang}`, { credentials: 'same-origin', cache: 'no-store' });
    if (!r.ok) return null;
    const j = await r.json();
    const before = Object.keys(dict).length;
    dict = { ...BUILT_IN, ...j.dict };
    try { localStorage.setItem(CACHE, JSON.stringify(j.dict)); } catch {}
    if (Object.keys(dict).length !== before) walk(document.body);
    return j;
  };
  // while anything we asked for is still being translated, check every 5 s (for up to 10 minutes)
  const poll = () => {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      let j = null;
      try { j = await fetchDict(); } catch {}
      const waitingForUs = [...sent].some((k) => !(k in dict));
      if (waitingForUs && ++polls < 120) poll();
    }, document.hidden ? 20000 : 5000);
  };

  // the page calls this once signed in
  window.mtI18nStart = async () => {
    signedIn = true;
    if (lang === 'en') return;
    try { await fetchDict(); } catch {}
    walk(document.body);
  };

  // switch language now, without reloading
  const setLang = async (k) => {
    if (k === lang) return;
    try { localStorage.setItem(KEY, k); } catch {}
    if (k === 'en') { undo(); lang = 'en'; } else { lang = k; }
    window.MT_LANG = lang;
    document.documentElement.lang = lang === 'ko' ? 'ko' : 'en-AU';
    document.querySelectorAll('.app-lang button').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.lang === lang)));
    window.dispatchEvent(new CustomEvent('mt-lang', { detail: { lang } }));   // the page redraws what it builds per language
    if (lang !== 'en') {
      walk(document.body);
      if (signedIn) { try { await fetchDict(); } catch {} walk(document.body); }
    }
  };
  window.mtSetLang = setLang;

  // ---------- the switch (in the top bar and on the passcode screen) ----------
  window.mtLangSwitch = () => {
    const box = document.createElement('div');
    box.className = 'app-lang'; box.setAttribute('role', 'group'); box.setAttribute('aria-label', 'Language');
    box.setAttribute('data-no-i18n', '');
    [['en', 'EN'], ['ko', '한국어']].forEach(([k, t]) => {
      const b = document.createElement('button');
      b.type = 'button'; b.textContent = t; b.lang = k === 'ko' ? 'ko' : 'en'; b.dataset.lang = k;
      b.setAttribute('aria-pressed', String(k === lang));
      b.setAttribute('aria-label', k === 'ko' ? '한국어로 보기' : 'Show in English');
      b.addEventListener('click', () => setLang(k));
      box.appendChild(b);
    });
    return box;
  };

  const start = () => {
    walk(document.body);
    new MutationObserver((muts) => {
      for (const m of muts) {
        if (m.type === 'characterData') fixText(m.target);
        else if (m.type === 'attributes') fixAttrs(m.target);
        else m.addedNodes.forEach(walk);
      }
    }).observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  };
  if (document.body) start(); else document.addEventListener('DOMContentLoaded', start);
})();
