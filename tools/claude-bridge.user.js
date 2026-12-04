// ==UserScript==
// @name         Claude browser bridge (Yarik)
// @namespace    yarik-job-search
// @version      2.9
// @description  Shares a tab with Claude only after you press «Раздать доступ к вкладке» (badge, bottom left): Claude then sees what happens in that tab and can read, fill fields and upload a CV through the local bridge (tools/browser_bridge.py on 127.0.0.1:8766). Tabs opened from a shared tab are shared too. «▸ Claude» (or Alt+Shift+C) shares the tab and opens Claude Code with --continue in a bound folder to check it. Send / Submit and captchas stay with you.
// @match        *://*/*
// @grant        GM_xmlhttpRequest
// @grant        GM_addElement
// @grant        GM_addStyle
// @grant        GM_getTab
// @grant        GM_saveTab
// @grant        GM_openInTab
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        window.onurlchange
// @connect      127.0.0.1
// @run-at       document-end
// @sandbox      DOM
// @downloadURL  http://127.0.0.1:8766/claude-bridge.user.js
// @updateURL    http://127.0.0.1:8766/claude-bridge.user.js
// ==/UserScript==

// Thin client: no business logic here. It (1) keeps the per-tab share switch, (2) reports what happens in a shared
// tab, (3) runs generic commands. Everything else lives in the bridge and in Claude.
// Unshared tabs send nothing. Frames of a shared tab work too (they learn the share state from the top page).

(function () {
  'use strict';
  const API = 'http://127.0.0.1:8766';
  // CSS that Claude saved for this site with the `css` op (e.g. a taller LinkedIn message box); applied on every load.
  try { const css = (GM_getValue('cbCss', {}) || {})[location.host]; if (css) GM_addStyle(css); } catch (e) { /* ignore */ }
  const IS_TOP = (() => { try { return window.top === window.self; } catch (e) { return false; } })();
  const rand = () => Math.random().toString(36).slice(2, 8);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const clip = (s, n) => { s = String(s == null ? '' : s); return s.length > n ? s.slice(0, n - 1) + '…' : s; };
  const squash = (s) => String(s || '').replace(/\s+/g, ' ').trim();

  const S = {
    tab: '', shared: false, gen: 0, req: null, leaving: false, busy: false,
    frame: IS_TOP ? 'top' : 'f' + rand(), page: rand(), done: [], lastOk: 0, wasDown: false,
    status: 'off', extra: '', compact: false, note: '', noteTimer: null,
  };

  // ------------------------------------------------------------------------------------------ transport
  // GM_xmlhttpRequest is not bound by the page's CORS / CSP. Every call carries X-Claude-Bridge, which the
  // bridge requires (a web page cannot send it to 127.0.0.1 without a CORS preflight, which the bridge refuses).
  // redirect: 'manual': without it Tampermonkey (Chrome MV3) runs GM_xhr one at a time until response headers
  // arrive (github.com/Tampermonkey/tampermonkey/issues/2215), so the held long poll would delay every event by up
  // to 10 s. The bridge never redirects, so nothing is lost.
  function api(method, path, data, timeout = 15000, responseType) {
    let ctl = null;
    const p = new Promise((resolve) => {
      try {
        ctl = GM_xmlhttpRequest({
          method, url: API + path, timeout, responseType, redirect: 'manual',
          headers: Object.assign({ 'X-Claude-Bridge': '1' }, data ? { 'Content-Type': 'application/json' } : {}),
          data: data ? JSON.stringify(data) : undefined,
          onload: resolve, onerror: () => resolve(null), ontimeout: () => resolve(null), onabort: () => resolve(null),
        });
      } catch (e) { resolve(null); }
    });
    p.abort = () => { try { if (ctl) ctl.abort(); } catch (e) { /* ignore */ } };
    return p;
  }
  const json = (r) => { try { return JSON.parse(r.responseText); } catch (e) { return null; } };

  // ------------------------------------------------------------------------------------------ events
  let outbox = [], flushTimer = null, lastSig = '', lastSigAt = 0;
  function emit(ev) {
    if (!S.shared || !S.tab) return;
    const sig = JSON.stringify(ev);
    if (sig === lastSig && Date.now() - lastSigAt < 2000) return;  // dedupe repeats
    lastSig = sig; lastSigAt = Date.now();
    outbox.push(ev);
    if (outbox.length > 100) outbox = outbox.slice(-100);
    if (!flushTimer) flushTimer = setTimeout(flush, 300);
  }
  function flush() {
    clearTimeout(flushTimer); flushTimer = null;
    if (!outbox.length || !S.tab) return Promise.resolve();
    const batch = outbox; outbox = [];
    return api('POST', '/event', { tab: S.tab, frame: S.frame, url: location.href, title: document.title, events: batch }, 10000);
  }

  function labelOf(el) {
    if (!el || el.nodeType !== 1) return '';
    const l = el.labels && el.labels[0] ? el.labels[0].innerText : '';
    const by = (el.getAttribute('aria-labelledby') || '').split(' ').map((id) => (id && document.getElementById(id)?.innerText) || '').join(' ');
    const near = el.closest('label')?.innerText || '';
    return clip(squash(l || el.getAttribute('aria-label') || by || el.placeholder || el.title || near || el.name || ''), 100);
  }
  function cssPath(el) {
    const parts = [];
    for (let e = el, i = 0; e && e.nodeType === 1 && i < 4; e = e.parentElement, i++) {
      let s = e.tagName.toLowerCase();
      if (e.id) { parts.unshift(s + '#' + CSS.escape(e.id)); break; }
      const cls = [...e.classList].filter((c) => !/\d{3,}|^ember|^_/.test(c)).slice(0, 2);
      if (cls.length) s += '.' + cls.map((c) => CSS.escape(c)).join('.');
      parts.unshift(s);
    }
    return parts.join('>');
  }
  function describe(el) {
    const d = { tag: el.tagName.toLowerCase() };
    const isBox = el.tagName === 'INPUT' && /^(checkbox|radio)$/i.test(el.type);
    const text = squash(isBox ? labelOf(el) : el.innerText || el.value || el.getAttribute('aria-label') || el.title || el.alt || '');
    if (text) d.text = clip(text, 80);
    if (el.name) d.name = el.name;
    if (el.type && el.tagName !== 'BUTTON') d.type = el.type;
    if (el.href) d.href = clip(el.href, 150);
    d.path = cssPath(el);
    return d;
  }
  const SECRET = /pass|pwd|card.?(num|no)|cc-|cvc|cvv|ccv|iban|\bpin\b|secret|otp|token|security.?code|ssn|pesel/i;
  function fieldOf(el) {
    return { label: labelOf(el), name: el.name || el.id || '', tag: el.tagName.toLowerCase(), path: cssPath(el) };
  }
  function valueOf(el) {
    const secret = el.type === 'password' || SECRET.test([el.name, el.id, el.autocomplete, el.placeholder, el.getAttribute('aria-label'), labelOf(el)].join(' '));
    if (secret) return '***';
    return clip(el.isContentEditable ? el.innerText.trim() : el.value, 4000);
  }
  const isText = (el) => el && (el.isContentEditable || el.tagName === 'TEXTAREA' ||
    (el.tagName === 'INPUT' && !/^(checkbox|radio|file|submit|button|image|reset|hidden|range|color)$/i.test(el.type)));
  const ours = (e) => host && e.composedPath().includes(host);
  const origin = (e) => { const p = e.composedPath(); return p[0] && p[0].nodeType === 1 ? p[0] : e.target; };

  // typing: one event per field after a 1.5 s pause or on leaving the field, not per key
  const typing = new Map(), reported = new WeakMap();
  function reportInput(el) {
    clearTimeout(typing.get(el)); typing.delete(el);
    if (!el.isConnected) return;
    const v = valueOf(el);
    if (reported.get(el) === v) return;
    reported.set(el, v);
    emit({ type: 'input', field: fieldOf(el), value: v });
  }
  function flushTyping() { for (const el of [...typing.keys()]) reportInput(el); }

  document.addEventListener('input', (e) => {
    if (!S.shared || S.busy || !e.isTrusted || ours(e)) return;
    const el = origin(e).closest ? (origin(e).closest('[contenteditable=""],[contenteditable=true]') || origin(e)) : origin(e);
    if (!isText(el)) return;
    clearTimeout(typing.get(el));
    typing.set(el, setTimeout(() => reportInput(el), 1500));
  }, true);
  document.addEventListener('focusout', (e) => {
    if (S.shared && typing.has(origin(e))) reportInput(origin(e));
  }, true);
  document.addEventListener('change', (e) => {
    if (!S.shared || S.busy || !e.isTrusted || ours(e)) return;
    const el = origin(e);
    if (el.tagName === 'SELECT') emit({ type: 'change', field: fieldOf(el), value: [...el.selectedOptions].map((o) => o.text.trim()).join(', ') });
    else if (el.type === 'checkbox' || el.type === 'radio') emit({ type: 'change', field: fieldOf(el), checked: el.checked, value: clip(el.value, 100) });
    else if (el.type === 'file') emit({ type: 'file', field: fieldOf(el), files: [...(el.files || [])].map((f) => f.name) });
    else if (isText(el)) reportInput(el);
  }, true);
  document.addEventListener('click', (e) => {
    if (!S.shared || S.busy || !e.isTrusted || ours(e)) return;
    const t = origin(e);
    if (!t.closest) return;
    const el = t.closest('a,button,select,label,summary,input,[role=button],[role=link],[role=tab],[role=menuitem],[role=option],[role=checkbox],[role=radio],[onclick]') || t;
    if (isText(el)) return;  // clicking into a text field: its value comes with the "input" event
    emit({ type: 'click', el: describe(el) });
  }, true);
  document.addEventListener('submit', (e) => {
    if (!S.shared || !e.isTrusted) return;
    flushTyping();
    const f = e.target;
    emit({ type: 'submit', form: { action: clip(f.action || '', 150), name: f.name || f.id || '', path: cssPath(f) }, button: e.submitter ? describe(e.submitter) : null });
  }, true);

  // selected text: one event once the selection has stopped changing for 700 ms (dragging changes it many times).
  // Inside an input / textarea the page's selection is empty, so the field's own selectionStart/End is read.
  // Password and other secret fields are never reported. The same text is not sent twice in a row.
  let selTimer = null, lastSel = '';
  function readSelection() {
    const a = document.activeElement;
    if (a && (a.tagName === 'TEXTAREA' || (a.tagName === 'INPUT' && isText(a))) && a.selectionStart !== a.selectionEnd) {
      if (valueOf(a) === '***') return null;
      return { text: String(a.value || '').slice(a.selectionStart, a.selectionEnd), field: fieldOf(a) };
    }
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return { text: '' };
    const box = sel.getRangeAt(0).commonAncestorContainer;
    const el = box.nodeType === 1 ? box : box.parentElement;
    if (el && el.closest && el.closest('input,textarea,[contenteditable=""],[contenteditable=true]') && valueOf(el.closest('input,textarea,[contenteditable=""],[contenteditable=true]')) === '***') return null;
    const block = el && el.closest ? el.closest('p,li,td,th,pre,blockquote,h1,h2,h3,h4,h5,h6,article,section,div') : null;
    return { text: sel.toString(), path: el ? cssPath(el) : '', context: block ? clip(squash(block.innerText), 300) : '' };
  }
  function reportSelection() {
    selTimer = null;
    if (!S.shared || S.busy) return;
    const r = readSelection();
    if (!r) return;
    const text = r.text.trim();
    if (text.length < 2) { lastSel = ''; return; }  // cleared: the same text selected again is news again
    if (text === lastSel) return;
    lastSel = text;
    const ev = { type: 'selection', text: clip(text, 4000), url: location.href };
    if (r.field) ev.field = r.field;
    if (r.path) ev.path = r.path;
    if (r.context && r.context !== squash(text)) ev.context = r.context;
    emit(ev);
  }
  document.addEventListener('selectionchange', () => {
    if (!S.shared || S.busy) return;
    clearTimeout(selTimer);
    selTimer = setTimeout(reportSelection, 700);
  });

  // tabs opened from a shared tab (target=_blank, middle / ctrl / shift click, "open in new tab", window.open from a
  // button) share themselves. Tampermonkey has no API for a tab's opener and rel=noopener hides window.opener, so a
  // click in a shared tab arms a short-lived token in GM storage (common to every site for this script); a brand-new
  // tab that loads within CHILD_TTL takes one (see start). `left`: how many new tabs may still take it.
  const CHILD_KEY = 'cbChildShare', CHILD_TTL = 20000;
  const newWindow = (t) => !!t && !/^_(self|top|parent)$/i.test(t);
  function armChild(sure) {  // sure: this click opens a tab; else it may (window.open in a click handler)
    if (!(S.shared || frameWanted) || !S.tab) return;
    const now = Date.now(), p = GM_getValue(CHILD_KEY, null);
    const left = p && now - p.at < CHILD_TTL ? p.left : 0;
    GM_setValue(CHILD_KEY, { at: now, from: S.tab, left: sure ? Math.min(left + 1, 5) : Math.max(left, 1) });
  }
  for (const type of ['click', 'auxclick']) {
    document.addEventListener(type, (e) => {
      if (!e.isTrusted || ours(e) || (type === 'auxclick' && e.button !== 1)) return;
      const a = origin(e).closest ? origin(e).closest('a[href]') : null;
      const target = a && (a.getAttribute('target') || document.querySelector('base[target]')?.getAttribute('target'));
      armChild(!!a && (e.button === 1 || e.ctrlKey || e.metaKey || e.shiftKey || newWindow(target)));
    }, true);
  }
  document.addEventListener('contextmenu', (e) => {  // "Open link in new tab" from the menu
    if (e.isTrusted && origin(e).closest && origin(e).closest('a[href]')) armChild(false);
  }, true);
  document.addEventListener('submit', (e) => {
    if (e.isTrusted && newWindow(e.submitter?.getAttribute('formtarget') || e.target.getAttribute('target'))) armChild(true);
  }, true);

  // page changes worth knowing: dialogs, alerts / errors / toasts, new messages; at most one batch per 3 s
  const NOTICE = '[role=dialog],[role=alertdialog],dialog[open],[aria-modal=true]';
  const ALERT = '[role=alert],[role=status],[aria-live=assertive],[aria-live=polite],[class*=toast],[class*=error],[class*=alert],[class*=snackbar],[class*=notification]';
  const MESSAGES = '[role=log],[class*=message],[class*=chat],[class*=conversation],[class*=thread]';
  let changed = new Map(), moTimer = null, lastMo = 0;
  const recent = new Map();
  function considerNode(n, textOnly) {
    const el = n.nodeType === 1 ? n : n.parentElement;
    if (!el || el === host || !el.closest || el.closest('script,style,noscript')) return;
    let kind = null, box = el;
    const dlg = el.closest(NOTICE);
    if (dlg) { kind = 'dialog'; box = dlg; } else if (el.closest(ALERT)) { kind = 'alert'; box = el.closest(ALERT); } else if (el.closest(MESSAGES)) kind = 'messages';
    if (!kind) return;
    // a new message is a new element; text-only changes there are mostly ticking timestamps
    if (kind === 'messages' && (textOnly || n.nodeType !== 1 || squash(n.textContent).length < 10)) return;
    if (!changed.has(box)) changed.set(box, kind);
    if (!moTimer) moTimer = setTimeout(flushChanges, Math.max(300, 3000 - (Date.now() - lastMo)));
  }
  function flushChanges() {
    moTimer = null; lastMo = Date.now();
    const items = [...changed.entries()].slice(0, 20); changed = new Map();
    const now = Date.now();
    for (const [k, t] of recent) if (now - t > 30000) recent.delete(k);
    const byKind = {};
    for (const [box, kind] of items) {
      if (!box.isConnected) continue;
      const text = clip(squash(box.innerText || box.textContent), kind === 'messages' ? 300 : 400);
      if (text.length < 3 || recent.has(text)) continue;
      recent.set(text, now);
      (byKind[kind] = byKind[kind] || []).push(text);
    }
    for (const kind of Object.keys(byKind)) {
      const text = clip(byKind[kind].join(' | '), 600);
      emit(kind === 'messages' ? { type: 'mutation', kind, text } : { type: 'dialog', kind, text });
    }
  }
  const observer = new MutationObserver((muts) => {
    if (!S.shared) return;
    for (const m of muts) {
      if (m.type === 'characterData') considerNode(m.target, true);
      else for (const n of m.addedNodes) considerNode(n);
      if (m.type === 'attributes') considerNode(m.target, true);
    }
  });

  // page summary: heading plus the start of the main content
  function summary() {
    const h1 = squash(document.querySelector('h1')?.innerText);
    const main = document.querySelector('main,[role=main],article') || document.body;
    const body = squash(main ? main.innerText : '');
    return clip((h1 ? h1 + ' — ' : '') + body.slice(0, 600), 500);
  }
  let lastUrl = location.href, urlTimer = null;
  function urlMaybeChanged(reason) {
    if (location.href === lastUrl) return;
    lastUrl = location.href;
    flushTyping();
    clearTimeout(urlTimer);  // SPA pages update the title and content a moment after the URL
    urlTimer = setTimeout(() => emit({ type: 'page', reason, url: location.href, title: document.title, summary: summary() }), 900);
  }
  if (IS_TOP) {
    if (window.onurlchange === null) window.addEventListener('urlchange', () => urlMaybeChanged('spa'));  // Tampermonkey
    window.addEventListener('popstate', () => urlMaybeChanged('spa'));
    window.addEventListener('hashchange', () => urlMaybeChanged('spa'));
    setInterval(() => urlMaybeChanged('spa'), 1000);  // any other history change
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') emit({ type: 'active', url: location.href, title: document.title });
    });
  }
  window.addEventListener('beforeunload', () => {  // navigation starts: take no more commands on this page
    S.leaving = true;
    if (S.req) S.req.abort();
    setTimeout(() => { S.leaving = false; }, 3000);  // runs only if the page stayed (navigation cancelled)
  });
  window.addEventListener('pagehide', () => {
    flushTyping(); flush();
    S.leaving = true;
    if (S.req) S.req.abort();
  });
  window.addEventListener('pageshow', (e) => {
    if (!e.persisted) return;  // back/forward cache: the page is alive again
    S.leaving = false; S.page = rand();
    if (S.shared && IS_TOP) emit({ type: 'page', reason: 'bfcache', url: location.href, title: document.title, summary: summary() });
  });

  // ------------------------------------------------------------------------------------------ commands
  let refCounter = 0;
  const refPrefix = IS_TOP ? 'r' : S.frame + 'r';
  const visible = (el) => !!(el && (el.offsetParent !== null || el.getClientRects().length));
  function ref(el) {
    if (!el.dataset.cbRef) el.dataset.cbRef = refPrefix + (++refCounter);
    return el.dataset.cbRef;
  }
  function find(selector) {
    const el = document.querySelector(selector);
    if (!el) throw new Error('not found: ' + selector);
    return el;
  }
  // React and similar frameworks track the value on the element: set it through the prototype's native setter,
  // then fire input/change so their onChange runs.
  function setValue(el, value) {
    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : el.tagName === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
    el.focus();
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
    for (const ev of ['input', 'change']) el.dispatchEvent(new Event(ev, { bubbles: true }));
    el.dispatchEvent(new FocusEvent('blur'));
  }
  // Rich editors (LinkedIn, Draft.js, ProseMirror) listen for beforeinput/input: select the content and use
  // insertText; if the editor ignores it, offer the text as a paste; last resort: plain text.
  function setEditable(el, value) {
    el.focus();
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(el);
    sel.removeAllRanges(); sel.addRange(range);
    const probe = squash(value).slice(0, 30);
    let ok = false;
    try { ok = document.execCommand('insertText', false, value); } catch (e) { ok = false; }
    if (!ok || !squash(el.innerText).includes(probe)) {
      const dt = new DataTransfer(); dt.setData('text/plain', value);
      el.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    }
    if (!squash(el.innerText).includes(probe)) { el.textContent = value; el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value })); }
    return el.innerText;
  }
  // Claude never sends or submits for Yarik.
  function looksLikeSend(el) {
    const t = squash(el.innerText || el.value || el.getAttribute('aria-label') || '').toLowerCase();
    if (/^(send|submit|wyślij|надіслати|відправити|отправить|відгукнутися|откликнуться|aplikuj|apply now|submit application|send application|send message)\b/.test(t)) return true;
    const submit = (el.tagName === 'BUTTON' && (el.getAttribute('type') || 'submit').toLowerCase() === 'submit' && el.form) ||
      (el.tagName === 'INPUT' && /^(submit|image)$/i.test(el.type));
    return !!submit && !/(next|continue|далі|далее|dalej|продовжити|продолжить|dalej)/.test(t);
  }

  function snapshot() {
    const items = [];
    for (const el of document.querySelectorAll('input, textarea, select, button, a[href], [contenteditable=""], [contenteditable=true], [role=textbox], [role=button], [role=checkbox], [role=combobox], [role=option], label[for]')) {
      if (!visible(el) && !(el.type === 'file' || el.type === 'checkbox' || el.type === 'radio')) continue;
      if (el.type === 'hidden') continue;
      const tag = el.tagName.toLowerCase();
      const it = { ref: ref(el), tag };
      if (el.type && tag !== 'button') it.type = el.type;
      if (el.name) it.name = el.name;
      if (el.id) it.id = el.id;
      if (el.required) it.required = true;
      const text = (tag === 'a' || tag === 'button' || tag === 'label' || el.getAttribute('role')) ? clip(squash(el.innerText), 100) : '';
      if (text) it.text = text;
      if (['input', 'textarea', 'select'].includes(tag) || el.isContentEditable) {
        it.label = labelOf(el);
        if (el.type === 'checkbox' || el.type === 'radio') it.checked = el.checked;
        else if (el.type === 'file') it.files = el.files ? el.files.length : 0;
        else it.value = clip(valueOf(el), 80);
        if (tag === 'select') it.options = [...el.options].slice(0, 40).map((o) => o.text.trim());
        if (el.isContentEditable) it.editable = true;
      }
      if (tag === 'a') it.href = clip(el.href, 160);
      items.push(it);
      if (items.length >= 250) break;
    }
    const dialogs = [...document.querySelectorAll(NOTICE)].filter(visible).map((d) => clip(squash(d.innerText), 300));
    const frames = [...document.querySelectorAll('iframe')].filter(visible).map((f) => clip(f.src, 150));
    return { url: location.href, title: document.title, dialogs, frames, elements: items, text: document.body.innerText.replace(/\n{2,}/g, '\n').slice(0, 3000) };
  }

  async function upload(selector, path) {
    if (!/^cv[\\/]/.test(path || '')) throw new Error('upload: path must be under cv/');
    let el;
    if (selector) el = find(selector);
    else {
      const all = [...document.querySelectorAll('input[type=file]')];
      el = all.find((e) => /cv|resume|résumé|резюме|curriculum/i.test([e.name, e.id, e.accept, labelOf(e)].join(' '))) || all[0];
      if (!el) throw new Error('not found: input[type=file]');
    }
    const r = await api('GET', '/file?path=' + encodeURIComponent(path), null, 30000, 'blob');
    if (!r || r.status !== 200) throw new Error('file not served: ' + path);
    const name = path.split(/[\\/]/).pop();
    const dt = new DataTransfer();
    dt.items.add(new File([r.response], name, { type: name.endsWith('.pdf') ? 'application/pdf' : 'application/octet-stream' }));
    el.files = dt.files;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return { files: el.files.length, name, field: labelOf(el) };
  }

  async function run(cmd) {
    switch (cmd.op) {
      case 'snapshot': return snapshot();
      case 'text': return { url: location.href, title: document.title, text: (cmd.selector ? find(cmd.selector) : document.body).innerText.slice(0, Number(cmd.max) || 20000) };
      case 'navigate': return { navigating: cmd.url };  // done after the result is sent, see execute()
      case 'open':
        GM_setValue('cbOpenShare', { at: Date.now(), host: new URL(cmd.url, location.href).host });  // the new tab shares itself
        GM_openInTab(cmd.url, { active: true, setParent: true });
        return { opened: cmd.url };
      case 'fill': case 'type': {
        const el = find(cmd.selector);
        if (el.isContentEditable) return { value: clip(setEditable(el, cmd.value ?? ''), 80) };
        setValue(el, cmd.value ?? '');
        return { value: clip(el.value, 80) };
      }
      case 'radio': {  // the radio / checkbox in group `name` whose label equals (or starts with) `text`
        const opts = [...document.querySelectorAll(`input[name="${CSS.escape(cmd.name)}"]`)];
        if (!opts.length) throw new Error('not found: radio group ' + cmd.name);
        const lab = (e) => ((e.labels && e.labels[0] ? e.labels[0].innerText : e.closest('label')?.innerText) || e.value || '').trim();
        const r = opts.find((e) => lab(e) === cmd.text) || opts.find((e) => lab(e).startsWith(cmd.text));
        if (!r) throw new Error('option not found: ' + cmd.text);
        if (!r.checked) { (r.labels?.[0] || r).click(); if (!r.checked) r.click(); }
        return { checked: r.checked };
      }
      case 'click': {
        let el = null;
        try { el = cmd.selector ? document.querySelector(cmd.selector) : null; } catch (e) { el = null; }  // text, not a selector
        if (!el && (cmd.text || cmd.selector)) {
          const t = String(cmd.text || cmd.selector).toLowerCase();
          const cands = [...document.querySelectorAll('button, a, [role=button], [role=tab], [role=option], label, input[type=submit], input[type=button], summary')].filter(visible);
          const txt = (e) => squash(e.innerText || e.value || e.getAttribute('aria-label')).toLowerCase();
          el = cands.find((e) => txt(e) === t) || cands.find((e) => txt(e).includes(t));
        }
        if (!el) throw new Error('not found: ' + (cmd.selector || cmd.text));
        if (looksLikeSend(el)) throw new Error('refused: "' + clip(squash(el.innerText || el.value), 40) + '" looks like a send / submit button; Yarik presses it himself');
        el.scrollIntoView({ block: 'center' });
        armChild(false);  // if this opens a tab, the tab shares itself
        el.click();
        return { clicked: clip(squash(el.innerText || el.value || el.tagName), 80) };
      }
      case 'select': {
        const el = find(cmd.selector);
        const want = String(cmd.text ?? '').toLowerCase();
        const opt = [...el.options].find((o) => (cmd.value != null && o.value === cmd.value) || (want && o.text.trim().toLowerCase() === want))
          || [...el.options].find((o) => want && o.text.toLowerCase().includes(want));
        if (!opt) throw new Error('option not found: ' + (cmd.text ?? cmd.value));
        setValue(el, opt.value);
        return { selected: opt.text.trim() };
      }
      case 'check': {
        const el = find(cmd.selector);
        const want = cmd.checked === undefined ? true : !!cmd.checked && cmd.checked !== 'false';
        if (el.checked !== want) { const l = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`); (l || el).click(); if (el.checked !== want) el.click(); }
        return { checked: el.checked };
      }
      case 'upload': return upload(cmd.selector, cmd.path);
      case 'scroll': (cmd.selector ? find(cmd.selector) : document.body).scrollIntoView({ block: 'center' }); return { ok: true };
      case 'wait': await sleep(Math.min(Number(cmd.ms || 1000), 15000)); return { waited: Number(cmd.ms || 1000) };
      case 'eval': {
        try { return { value: await (0, eval)(cmd.js) }; }  // eslint-disable-line no-eval
        catch (e) {
          // A strict Content-Security-Policy (LinkedIn: no 'unsafe-eval') blocks eval. Run the code as a <script>
          // added by GM_addElement instead, the Tampermonkey way past such a CSP.
          if (!/Content Security Policy|unsafe-eval|EvalError/i.test(String(e && e.message) + (e && e.name))) throw e;
          return { value: await evalViaScript(cmd.js), via: 'GM_addElement' };
        }
      }
      case 'css': {  // add CSS to the page; persist: keep it for this host on every load ('' clears it)
        const all = GM_getValue('cbCss', {}) || {};
        if (cmd.persist) { if (cmd.css) all[location.host] = cmd.css; else delete all[location.host]; GM_setValue('cbCss', all); }
        if (cmd.css) GM_addStyle(cmd.css);
        return { host: location.host, saved: !!all[location.host] };
      }
      default: throw new Error('unknown op: ' + cmd.op);
    }
  }

  // Runs code in the page as an injected <script> and gets its value back through a CustomEvent (a string detail
  // crosses from the page world to the userscript). The code is first tried as an expression, so `(() => {...})()`
  // returns its value; code that is not an expression (statements) runs as a plain script and returns null.
  // The answer comes back both as a CustomEvent and as an attribute on <html> (polled), whichever is seen first.
  // On no answer, the error carries diagnostics: what GM_addElement returned and whether the script ever started.
  function evalViaScript(js) {
    return new Promise((resolve, reject) => {
      const id = 'cbr' + Math.random().toString(36).slice(2);
      const root = document.documentElement;
      const mark = 'data-' + id + '-started', resAttr = 'data-' + id + '-res';
      const t0 = Date.now(), diag = {};
      let finished = false;
      const finish = (detail) => {
        if (finished) return; finished = true;
        document.removeEventListener(id, onEvent); clearInterval(poll); clearTimeout(timer);
        root.removeAttribute(mark); root.removeAttribute(resAttr);
        let r; try { r = JSON.parse(detail); } catch (_) { r = { ok: true, value: String(detail) }; }
        r.ok ? resolve(r.value) : reject(new Error(r.error));
      };
      const onEvent = (ev) => finish(ev.detail);
      document.addEventListener(id, onEvent);
      const poll = setInterval(() => { const v = root.getAttribute(resAttr); if (v != null) finish(v); }, 100);
      const timer = setTimeout(() => {
        if (finished) return; finished = true;
        document.removeEventListener(id, onEvent); clearInterval(poll);
        diag.started_later = root.hasAttribute(mark); diag.waited_ms = Date.now() - t0;
        reject(new Error('injected script gave no answer: ' + JSON.stringify(diag)));
      }, 15000);
      const send = `const __s=(o)=>{let d;try{d=JSON.stringify(o)}catch(_){d=JSON.stringify({ok:true,value:String(o.value)})}document.documentElement.setAttribute(${JSON.stringify(resAttr)},d);document.dispatchEvent(new CustomEvent(${JSON.stringify(id)},{detail:d}))};`;
      const start = `document.documentElement.setAttribute(${JSON.stringify(mark)},'1');`;
      const asExpr = `${start}${send}(async()=>{try{const v=await (\n${js}\n);__s({ok:true,value:v===undefined?null:v})}catch(e){__s({ok:false,error:String(e&&e.message||e)})}})();`;
      const asStmts = `${start}${send}(async()=>{try{\n${js}\n;__s({ok:true,value:null})}catch(e){__s({ok:false,error:String(e&&e.message||e)})}})();`;
      const inject = (code, key) => {
        let s = null;
        try { s = GM_addElement('script', { textContent: code }); } catch (e) { diag[key + '_threw'] = String(e && e.message || e); }
        diag[key + '_element'] = s ? (s.isConnected ? 'attached' : 'detached') : 'null';
        if (s && s.remove) s.remove();
      };
      inject(asExpr, 'expr');
      diag.expr_started_sync = root.hasAttribute(mark);
      if (!diag.expr_started_sync) {
        // Either a syntax error (not an expression: run it as statements) or GM_addElement runs the script later.
        // Wait a moment before deciding, so code never runs twice.
        setTimeout(() => { if (!finished && !root.hasAttribute(mark)) inject(asStmts, 'stmts'); }, 300);
      }
    });
  }

  async function execute(cmd) {
    if (S.done.includes(cmd.id)) return;  // never run a command twice
    S.done.push(cmd.id); if (S.done.length > 200) S.done = S.done.slice(-100);
    S.busy = true; setStatus('busy', cmd.op);
    let res;
    try { res = { id: cmd.id, ok: true, data: await run(cmd) }; } catch (e) { res = { id: cmd.id, ok: false, error: String((e && e.message) || e) }; }
    S.busy = false;
    for (let i = 0; i < 3; i++) {  // the bridge waits for this answer
      const r = await api('POST', '/result', res, 10000);
      if (r && r.status === 200) break;
      await sleep(700);
    }
    setStatus('online');
    if (cmd.op === 'navigate' && res.ok) {
      S.leaving = true;
      location.href = cmd.url;
      setTimeout(() => { S.leaving = false; }, 8000);  // navigation was cancelled (e.g. "Leave site?"): poll again
    } else if (/^(click|eval|radio|check|select)$/.test(cmd.op)) {
      await sleep(400);  // a click may start a page load: let it begin, so the next command goes to the new page
    }
  }

  // Long poll: the bridge holds the request up to 10 s and answers at once when a command arrives, so even a
  // background tab (whose timers Chrome throttles) gets commands without delay.
  async function loop(gen) {
    let fails = 0;
    while (S.shared && gen === S.gen) {
      if (S.leaving) { await sleep(500); continue; }
      const qs = new URLSearchParams({ wait: '10', tab: S.tab, frame: S.frame, page: S.page, url: location.href, title: document.title.slice(0, 150), visible: document.visibilityState === 'visible' ? '1' : '0' });
      S.req = api('GET', '/next?' + qs, null, 25000);
      const r = await S.req;
      S.req = null;
      if (!S.shared || gen !== S.gen) break;
      if (S.leaving) continue;
      const d = r && r.status === 200 ? json(r) : null;
      if (!d) {
        fails++; S.wasDown = true;
        setStatus('offline', r && r.status ? 'ошибка ' + r.status : '');
        await sleep(Math.min(5000, 1000 * fails));
        continue;
      }
      fails = 0; S.lastOk = Date.now();
      if (S.wasDown) {  // the bridge (re)started: tell it where we are
        S.wasDown = false;
        if (IS_TOP) emit({ type: 'page', reason: 'reconnect', url: location.href, title: document.title, summary: summary() });
      }
      if (!S.busy) setStatus('online');
      if (d.cmd) await execute(d.cmd);
      else if (d.retry) await sleep(d.retry);
    }
  }

  // ------------------------------------------------------------------------------------------ sharing
  const getTab = () => new Promise((res) => { try { GM_getTab((t) => res(t || {})); } catch (e) { res({}); } });
  function frameTree(w, fn) {  // every descendant frame; cross-origin frames still expose frames / postMessage
    for (let i = 0; i < w.frames.length; i++) { try { const f = w.frames[i]; fn(f); frameTree(f, fn); } catch (e) { /* ignore */ } }
  }
  function tellFrames() {
    if (IS_TOP) frameTree(window, (f) => f.postMessage({ cbBridge: 1, kind: 'state', tab: S.tab, shared: S.shared }, '*'));
  }
  function startShared(reason, from) {
    S.shared = true; S.gen++; S.wasDown = false;
    observer.observe(document.documentElement, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ['open', 'aria-hidden'] });
    if (IS_TOP) emit(Object.assign({ type: /^(share|child)$/.test(reason) ? 'share' : 'page', reason, url: location.href, title: document.title, summary: summary() }, from ? { from } : {}));
    else emit({ type: 'page', reason: 'frame', url: location.href, title: document.title });
    setStatus('connecting');
    loop(S.gen);
    tellFrames();
  }
  function stopShared() {
    S.shared = false; S.gen++;
    observer.disconnect();
    if (S.req) S.req.abort();
    setStatus('off');
    tellFrames();
  }
  async function toggleShare(e) {
    if (e && e.isTrusted === false) return;
    const t = await getTab();
    if (!t.id) t.id = 't' + rand();
    S.tab = t.id;
    t.shared = !S.shared;
    GM_saveTab(t);
    if (t.shared) startShared('share');
    else { emit({ type: 'unshare', url: location.href }); await flush(); stopShared(); }
  }

  // ------------------------------------------------------------------------------------------ «▸ Claude»
  // Folders are bound in the bridge (automation/launchers.json); the bridge opens a console there with
  // `claude --continue "<check tab ...>"`. Only the tab id goes along; Claude reads the tab through the bridge.
  const cmdApi = async (body) => {
    const r = await api('POST', '/cmd', body, 15000);
    return r ? (json(r) || { ok: false, error: 'bad answer' }) : { ok: false, error: 'мост выключен' };
  };
  const lastLauncher = () => GM_getValue('cbLauncher', null);
  function flash(text) {
    S.note = text; render();
    clearTimeout(S.noteTimer); S.noteTimer = setTimeout(() => { S.note = ''; render(); }, 7000);
  }
  async function launch(item) {
    closeMenu();
    if (!S.shared) await toggleShare();
    await flush();
    flash('открываю Claude…');
    const r = await cmdApi({ op: 'launch', id: item.id, tab: S.tab });
    if (r.ok) { GM_setValue('cbLauncher', { id: item.id, label: item.label }); flash('Claude открыт: ' + item.label + (r.continue ? ' (--continue)' : '')); }
    else { flash('не вышло: ' + clip(r.error, 80)); if (/no launcher/.test(r.error || '')) { GM_setValue('cbLauncher', null); openMenu(); } }
  }
  function quickLaunch(e) {
    if (e && e.isTrusted === false) return;
    const last = lastLauncher();
    if (last) launch(last); else openMenu();
  }
  let menu = null;
  function closeMenu() { if (menu) { menu.remove(); menu = null; } }
  async function openMenu(e) {
    if (e && e.isTrusted === false) return;
    if (menu) return closeMenu();
    menu = el('div', 'position:absolute;left:0;bottom:calc(100% + 6px);min-width:240px;max-width:420px;background:#24292f;color:#fff;border-radius:7px;padding:6px;box-shadow:0 3px 12px rgba(0,0,0,.45);font:12px/1.4 system-ui,-apple-system,Segoe UI,sans-serif;');
    menu.appendChild(el('div', 'opacity:.7;padding:2px 4px 6px;', 'Открыть Claude (--continue) в папке и чекнуть вкладку:'));
    shadow.appendChild(menu);
    const m = menu;
    const r = await cmdApi({ op: 'launchers' });
    if (menu !== m) return;
    const items = r.ok ? r.launchers : [];
    if (!r.ok) m.appendChild(el('div', 'color:#ff8182;padding:2px 4px;', r.error || 'ошибка'));
    const rowCss = 'display:flex;align-items:center;gap:6px;padding:3px 4px;border-radius:4px;cursor:pointer;';
    for (const it of items) {
      const row = el('div', rowCss);
      row.title = it.folder;
      const name = el('span', 'flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;', '▸ ' + it.label + '  ');
      name.appendChild(el('span', 'opacity:.55;', it.folder));
      const x = el('span', 'opacity:.6;padding:0 4px;', '×');
      x.title = 'Отвязать папку';
      row.addEventListener('mouseenter', () => { row.style.background = 'rgba(255,255,255,.12)'; });
      row.addEventListener('mouseleave', () => { row.style.background = ''; });
      row.addEventListener('click', (ev) => { if (ev.isTrusted) launch(it); });
      x.addEventListener('click', async (ev) => {
        ev.stopPropagation(); if (!ev.isTrusted) return;
        await cmdApi({ op: 'unbind', id: it.id });
        if ((lastLauncher() || {}).id === it.id) GM_setValue('cbLauncher', null);
        closeMenu(); openMenu(); render();
      });
      row.append(name, x);
      m.appendChild(row);
    }
    if (r.ok) {
      const add = el('div', rowCss + 'opacity:.85;', '+ привязать папку…');
      add.addEventListener('click', async (ev) => {
        if (!ev.isTrusted) return;
        const folder = prompt('Полный путь к папке проекта (там запустится claude --continue):', '');
        if (!folder) return;
        const b = await cmdApi({ op: 'bind', folder });
        if (!b.ok) { alert('Не привязал: ' + b.error); return; }
        GM_setValue('cbLauncher', { id: b.launcher.id, label: b.launcher.label });
        closeMenu(); openMenu(); render();
      });
      m.appendChild(add);
    }
  }
  if (IS_TOP) {
    document.addEventListener('keydown', (e) => {  // Alt+Shift+C: open Claude in the last folder
      if (e.isTrusted && e.altKey && e.shiftKey && !e.ctrlKey && !e.metaKey && e.code === 'KeyC') { e.preventDefault(); e.stopPropagation(); quickLaunch(); }
    }, true);
    document.addEventListener('mousedown', (e) => { if (menu && !ours(e)) closeMenu(); }, true);
  }

  // frames: share state comes from the top page (and from GM_getTab where Tampermonkey shares it with frames)
  let frameWanted = false;
  const frameUseful = () => window.innerWidth * window.innerHeight >= 30000 &&
    !!document.querySelector('input:not([type=hidden]),textarea,select,button,[contenteditable=""],[contenteditable=true]');
  async function frameState(tab, shared) {
    if (IS_TOP || !tab) return;
    frameWanted = shared; S.tab = tab;
    if (!shared) { if (S.shared) stopShared(); return; }
    while (frameWanted && !S.shared) {  // only frames with a form talk to the bridge (not ads, not trackers)
      if (frameUseful()) { startShared('frame'); return; }
      await sleep(2000);
    }
  }
  window.addEventListener('message', (e) => {
    const d = e.data;
    if (!d || d.cbBridge !== 1) return;
    if (IS_TOP && d.kind === 'hello' && e.source) e.source.postMessage({ cbBridge: 1, kind: 'state', tab: S.tab, shared: S.shared }, '*');
    if (!IS_TOP && d.kind === 'state' && (e.source === window.parent || e.source === window.top)) frameState(d.tab, !!d.shared);
  });

  // ------------------------------------------------------------------------------------------ badge (top page only)
  let host = null, box = null, shadow = null;
  const COLORS = { off: '#57606a', online: '#1a7f37', busy: '#9a6700', offline: '#cf222e', connecting: '#57606a' };
  const TEXTS = { online: 'Claude: вкладка подключена', busy: 'Claude: выполняю', offline: 'Claude: мост выключен', connecting: 'Claude: подключаюсь…' };
  function setStatus(state, extra) {
    S.status = state; S.extra = extra || '';
    render();
  }
  function el(tag, css, text) { const e = document.createElement(tag); e.style.cssText = css; if (text) e.textContent = text; return e; }
  function render() {
    if (!IS_TOP || !document.documentElement) return;
    if (!host) {
      host = document.createElement('div');
      host.style.cssText = 'all:initial;position:fixed;left:8px;bottom:8px;z-index:2147483647;';
      const root = host.attachShadow({ mode: 'closed' });
      shadow = el('div', 'position:relative;');
      box = el('div', 'display:flex;align-items:center;gap:6px;font:12px/1.3 system-ui,-apple-system,Segoe UI,sans-serif;color:#fff;');
      shadow.appendChild(box);
      root.appendChild(shadow);
    }
    if (!host.isConnected) document.documentElement.appendChild(host);  // some sites rebuild the DOM
    box.replaceChildren();
    const btnCss = 'font:inherit;color:#fff;background:rgba(0,0,0,.25);border:1px solid rgba(255,255,255,.5);border-radius:5px;padding:1px 7px;cursor:pointer;';
    const last = lastLauncher();
    const launchBtns = (css) => {
      const go = el('button', css, last ? '▸ Claude: ' + clip(last.label, 24) : '▸ Claude в папке…');
      go.title = last ? 'Поделиться вкладкой и открыть Claude (--continue) в привязанной папке, чтобы он её чекнул. Alt+Shift+C' : 'Привязать папку проекта: Claude откроется там с --continue и чекнет эту вкладку';
      go.addEventListener('click', quickLaunch);
      const more = el('button', css, '▾');
      more.title = 'Выбрать / привязать / отвязать папку';
      more.addEventListener('click', openMenu);
      return [go, more];
    };
    const note = S.note ? el('span', 'background:#24292f;padding:2px 6px;border-radius:5px;', S.note) : null;
    if (!S.shared) {
      const b = el('button', btnCss + 'background:#57606a;opacity:.55;box-shadow:0 1px 3px rgba(0,0,0,.3);', 'Claude: раздать доступ к вкладке');
      b.title = 'Claude увидит эту вкладку (переходы, клики, ввод; пароли скрыты) и сможет заполнять поля. Отправляешь всегда ты.';
      b.addEventListener('mouseenter', () => { b.style.opacity = '1'; });
      b.addEventListener('mouseleave', () => { b.style.opacity = '.55'; });
      b.addEventListener('click', toggleShare);
      const ls = launchBtns(btnCss + 'background:#57606a;opacity:.55;box-shadow:0 1px 3px rgba(0,0,0,.3);');
      for (const x of [b, ...ls]) {
        x.addEventListener('mouseenter', () => { for (const y of [b, ...ls]) y.style.opacity = '1'; });
        x.addEventListener('mouseleave', () => { for (const y of [b, ...ls]) y.style.opacity = '.55'; });
      }
      box.append(b, ...ls);
      if (note) box.appendChild(note);
      return;
    }
    const pill = el('div', `display:flex;align-items:center;gap:6px;background:${COLORS[S.status] || '#57606a'};padding:3px 6px 3px 8px;border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.35);`);
    const label = el('span', 'cursor:pointer;', S.compact ? '●' : `${TEXTS[S.status] || S.status}${S.extra ? ' · ' + S.extra : ''}`);
    label.title = `Claude bridge, вкладка ${S.tab}. Клик: свернуть / развернуть`;
    label.addEventListener('click', () => { S.compact = !S.compact; render(); });
    pill.appendChild(label);
    if (!S.compact && S.tab) {  // the tab id Claude knows this tab by («чекни вкладку t…»); click copies it
      const id = el('span', 'font-family:ui-monospace,Consolas,monospace;background:rgba(0,0,0,.22);padding:0 5px;border-radius:4px;cursor:copy;', S.tab);
      id.title = 'ID этой вкладки для Claude. Клик: скопировать';
      id.addEventListener('click', (ev) => {
        ev.stopPropagation();
        if (!ev.isTrusted) return;
        const done = () => flash('скопировано: ' + S.tab);
        try { navigator.clipboard.writeText(S.tab).then(done, () => flash('ID: ' + S.tab)); } catch (e) { flash('ID: ' + S.tab); }
      });
      pill.appendChild(id);
    }
    if (!S.compact) {
      const b = el('button', btnCss, 'Забрать доступ');
      b.addEventListener('click', toggleShare);
      pill.append(b, ...launchBtns(btnCss));
    }
    box.appendChild(pill);
    if (note) box.appendChild(note);
  }

  // ------------------------------------------------------------------------------------------ start
  if (IS_TOP) {
    setInterval(() => {  // keep the badge truthful and attached
      if (S.shared && S.status === 'online' && Date.now() - S.lastOk > 25000) setStatus('connecting', 'нет ответа от моста');
      else if (!host || !host.isConnected) render();
    }, 5000);
    (async () => {
      const t = await getTab();
      const fresh = !t.id;  // the first page of this tab the script runs on
      if (fresh) { t.id = 't' + rand(); GM_saveTab(t); }
      S.tab = t.id;
      let reason = 'load', from = '';
      if (!t.shared) {  // a tab Claude opened with the "open" op shares itself
        const p = GM_getValue('cbOpenShare', null);
        if (p && Date.now() - p.at < 30000 && p.host === location.host) {
          GM_setValue('cbOpenShare', null);
          t.shared = true; GM_saveTab(t); reason = 'share';
        }
      }
      // a tab opened from a shared tab (see armChild). A tab Yarik opens himself (Ctrl+T, then a URL or bookmark)
      // has no referrer and the new-tab page in its history, so it does not take the token.
      if (!t.shared && fresh && (document.referrer || history.length === 1)) {
        const p = GM_getValue(CHILD_KEY, null);
        if (p && p.left > 0 && Date.now() - p.at < CHILD_TTL) {
          GM_setValue(CHILD_KEY, p.left > 1 ? Object.assign({}, p, { left: p.left - 1 }) : null);
          t.shared = true; GM_saveTab(t); reason = 'child'; from = p.from || '';
        }
      }
      if (t.shared) startShared(reason, from); else render();
    })();
  } else {
    getTab().then((t) => { if (t.shared && t.id && !S.shared) frameState(t.id, true); });
    try { window.top.postMessage({ cbBridge: 1, kind: 'hello' }, '*'); } catch (e) { /* ignore */ }
  }
})();
