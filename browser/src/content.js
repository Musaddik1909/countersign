// Countersign for chat assistants: runs in the chat page. Before something that looks private is pasted, dropped,
// uploaded or sent, it pauses and asks. Everything is checked here, in the page, on this computer; the only message
// that leaves this script goes to the extension's own background page, and holds what kind of thing was found and
// what the person chose, never the text.
(function () {
  'use strict';

  const D = globalThis.CountersignDetect, S = globalThis.CountersignSites, CS = globalThis.CountersignSettings;
  if (!D || !S || !CS || globalThis.__countersignRunning) return;
  const site = S.find(location.hostname, location.pathname) || S.testSite(location.hostname);
  if (!site) return;
  globalThis.__countersignRunning = true;

  let settings = CS.merge({});
  try {
    chrome.storage.local.get(CS.KEY).then(function (v) { settings = CS.merge(v && v[CS.KEY]); }).catch(function () {});
    chrome.storage.onChanged.addListener(function (changes, area) {
      if (area === 'local' && changes[CS.KEY]) settings = CS.merge(changes[CS.KEY].newValue);
    });
  } catch (err) { /* storage unavailable: the defaults (everything on) stay */ }

  const approved = new Set();        // values the person chose to send as they are, on this page only
  let replaying = 0;                 // > 0 while an event Countersign held back is being let through
  let dialog = null;                 // the open pause box, if any
  let busy = false;                  // something held back is being checked or asked about
  let lastEditable = null;
  let pausedHere = 0;

  // ── the page ────────────────────────────────────────────────────────────────────────────────────

  function pathTarget(e) {
    const path = e.composedPath ? e.composedPath() : [];
    return path.length ? path[0] : e.target;
  }

  function editableRoot(node) {
    let el = node && node.nodeType === 3 ? node.parentElement : node;
    if (!el || el.nodeType !== 1) return null;
    if (el.tagName === 'TEXTAREA') return el.disabled || el.readOnly ? null : el;
    if (el.tagName === 'INPUT') {
      return /^(?:text|search|email|url|tel|)$/i.test(el.getAttribute('type') || '') && !el.disabled && !el.readOnly ? el : null;
    }
    if (!el.isContentEditable) return null;
    while (el.parentElement && el.parentElement.isContentEditable) el = el.parentElement;
    return el;
  }

  const isField = function (el) { return el.tagName === 'TEXTAREA' || el.tagName === 'INPUT'; };
  const readText = function (el) { return isField(el) ? el.value : el.innerText; };

  function visible(el) {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function query(root, selectors) {
    for (let i = 0; i < selectors.length; i++) {
      let found;
      try { found = root.querySelectorAll(selectors[i]); } catch (err) { continue; }
      for (let j = found.length - 1; j >= 0; j--) {
        const el = editableRoot(found[j]);
        if (el && visible(el)) return el;
      }
    }
    return null;
  }

  // One step up the page; out of a web component's own (shadow) tree into the page around it, as events go
  function upward(n) {
    if (!n) return null;
    if (n.nodeType === 11) return n.host || null;
    if (n.parentElement) return n.parentElement;
    return n.parentNode && n.parentNode.nodeType === 11 ? n.parentNode : null;
  }

  // The message box for a button: the one in the same form or close around it; else the site's own, the last one
  // typed in, or the lowest one on the page
  function findComposer(button) {
    const all = site.composer.concat(S.ANY_COMPOSER);
    const form = button && button.closest ? button.closest('form') : null;
    if (form) { const inForm = query(form, all); if (inForm) return inForm; }
    for (let up = upward(button), depth = 0; up && depth < 6; up = upward(up), depth++) {
      if (up === document.body || up === document.documentElement) break;
      const close = query(up, all);
      if (close) return close;
    }
    return query(document, site.composer) ||
      (lastEditable && lastEditable.isConnected && visible(lastEditable) ? lastEditable : null) || query(document, S.ANY_COMPOSER);
  }

  const SEND = site.send.concat(S.ANY_SEND);

  // The send button a click landed on: {button, own} (own: one of the site's own selectors, not a general one)
  function closestSend(node) {
    if (!node || !node.closest) return null;
    for (let i = 0; i < SEND.length; i++) {
      try {
        const hit = node.closest(SEND[i]);
        if (hit && !hit.closest('[contenteditable="true"]')) return { button: hit, own: i < site.send.length };
      } catch (err) { /* a selector this browser can't read */ }
    }
    return null;
  }

  // A general "submit" or "send" button counts only next to the message box, not in a settings form elsewhere
  function near(button, box) {
    for (let up = upward(box), depth = 0; up && depth < 8; up = upward(up), depth++) {
      if (up === document.body || up === document.documentElement) return false;
      if (up.contains(button)) return true;
    }
    return false;
  }

  function findSendButton(composer) {
    for (let up = composer, depth = 0; up && depth < 8; up = upward(up), depth++) {
      for (let i = 0; i < SEND.length; i++) {
        let hits;
        try { hits = up.querySelectorAll(SEND[i]); } catch (err) { continue; }
        for (let j = 0; j < hits.length; j++) {
          if (visible(hits[j]) && !hits[j].disabled && hits[j].getAttribute('aria-disabled') !== 'true') return hits[j];
        }
      }
    }
    return null;
  }

  function scanText(text) { return D.scan(text, { kinds: settings.kinds, approved: approved }); }

  function approve(findings) { findings.forEach(function (f) { approved.add(D.fingerprint(f)); }); }

  function stop(e) {
    if (e.cancelable) e.preventDefault();
    e.stopImmediatePropagation();
  }

  function settle() {
    return new Promise(function (resolve) { requestAnimationFrame(function () { setTimeout(resolve, 60); }); });
  }

  function saveSelection(el) {
    if (isField(el)) return { start: el.selectionStart, end: el.selectionEnd };
    const sel = getSelection();
    return sel && sel.rangeCount && el.contains(sel.anchorNode) ? { range: sel.getRangeAt(0).cloneRange() } : null;
  }

  function restoreSelection(el, saved) {
    el.focus({ preventScroll: true });
    if (!saved) return;
    if (isField(el)) {
      if (saved.start != null) el.setSelectionRange(saved.start, saved.end);
    } else if (saved.range && el.contains(saved.range.startContainer)) {
      const sel = getSelection();
      sel.removeAllRanges();
      sel.addRange(saved.range);
    }
  }

  function caretToEnd(el) {
    el.focus({ preventScroll: true });
    if (isField(el)) { el.setSelectionRange(el.value.length, el.value.length); return; }
    const range = document.createRange();
    range.selectNodeContents(el);
    range.collapse(false);
    const sel = getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }

  function selectAll(el) {
    el.focus({ preventScroll: true });
    if (isField(el)) { el.setSelectionRange(0, el.value.length); return; }
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }

  // Type text where the caret is, the way the browser would, so the page's editor notices
  function typeText(el, text) {
    let ok = false;
    replaying++;
    try { ok = document.execCommand('insertText', false, text); } catch (err) { ok = false; } finally { replaying--; }
    if (!ok && isField(el)) {
      const start = el.selectionStart != null ? el.selectionStart : el.value.length;
      el.setRangeText(text, start, el.selectionEnd != null ? el.selectionEnd : start, 'end');
      el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
      ok = true;
    }
    return ok;
  }

  // Hand the page a paste it can handle like a real one (its editor may turn long text into an attachment, say);
  // if the page ignores it, type the text in
  function pasteInto(el, data) {
    const dt = new DataTransfer();
    if (data.text) dt.setData('text/plain', data.text);
    if (data.html) dt.setData('text/html', data.html);
    (data.files || []).forEach(function (f) { dt.items.add(f); });
    const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true, composed: true });
    replaying++;
    try { el.dispatchEvent(ev); } finally { replaying--; }
    if (!ev.defaultPrevented && data.text) return typeText(el, data.text);
    return true;
  }

  // ── telling the background page (the record) ─────────────────────────────────────────────────────

  function tell(message) {
    try { chrome.runtime.sendMessage(message).catch(function () {}); } catch (err) { /* the extension was reloaded */ }
  }

  let lastUse = 0;
  function noteUse() {
    if (!settings.recordUse || !settings.keepRecord || Date.now() - lastUse < 3000) return;
    lastUse = Date.now();
    tell({ type: 'used', site: site.name, host: location.hostname });
  }

  function record(action, lines, risk, choice, askedAt) {
    pausedHere++;
    if (!settings.keepRecord) return;
    tell({ type: 'decision', site: site.name, host: location.hostname, action: action, found: lines, risk: risk, choice: choice, askedAt: askedAt });
  }

  // ── the pause box ───────────────────────────────────────────────────────────────────────────────

  let host = null, shadow = null;

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .root { --bg: #ffffff; --ink: #1c1f1d; --muted: #59605c; --line: rgba(28,31,29,.14); --accent: #1f6f50; --on-accent: #ffffff;
      --chip: #f1f3f2; --shade: rgba(16,20,18,.38); font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", sans-serif;
      color: var(--ink); }
    @media (prefers-color-scheme: dark) {
      .root { --bg: #1d211f; --ink: #eceeed; --muted: #a6ada9; --line: rgba(236,238,237,.14); --accent: #63c39a; --on-accent: #0c1612;
        --chip: #2a2f2c; --shade: rgba(0,0,0,.55); }
    }
    .backdrop { position: fixed; inset: 0; background: var(--shade); display: flex; align-items: center; justify-content: center; padding: 16px; }
    .card { width: min(520px, 100%); max-height: calc(100vh - 32px); overflow: auto; background: var(--bg); color: var(--ink);
      border: 1px solid var(--line); border-radius: 14px; padding: 20px 20px 16px; box-shadow: 0 12px 40px rgba(0,0,0,.25); }
    .brand { font-size: 12px; color: var(--muted); margin-bottom: 4px; letter-spacing: .02em; }
    h2 { font-size: 17px; line-height: 1.3; font-weight: 600; margin: 0 0 12px; }
    ul { list-style: none; margin: 0 0 12px; padding: 0; display: grid; gap: 6px; }
    li { display: flex; flex-wrap: wrap; gap: 4px 10px; align-items: baseline; padding: 8px 10px; background: var(--chip); border-radius: 8px; }
    li code { font: 12px/1.4 ui-monospace, "Cascadia Mono", Consolas, monospace; color: var(--muted); overflow-wrap: anywhere; }
    p { margin: 0 0 12px; }
    .muted { color: var(--muted); font-size: 12px; margin: 12px 0 0; }
    .buttons { display: flex; flex-wrap: wrap; gap: 8px; }
    button { font: inherit; font-weight: 500; border-radius: 8px; padding: 8px 14px; cursor: pointer; border: 1px solid var(--line);
      background: transparent; color: var(--ink); }
    button.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
    button.quiet { border-color: transparent; color: var(--muted); }
    button:hover { filter: brightness(1.06); }
    button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .toast { position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%); max-width: min(560px, calc(100vw - 32px));
      background: var(--ink); color: var(--bg); padding: 10px 14px; border-radius: 10px; box-shadow: 0 8px 28px rgba(0,0,0,.25); }
    .chip { position: fixed; padding: 5px 10px; font-size: 13px; border-radius: 999px; background: var(--accent); color: var(--on-accent);
      border: 0; box-shadow: 0 4px 16px rgba(0,0,0,.2); }
    @media (prefers-reduced-motion: no-preference) { .card { animation: rise .14s ease-out; } @keyframes rise { from { transform: translateY(6px); opacity: 0; } } }
  `;

  // The box lives in its own element under <html> (not <body>, which pages restyle and rebuild). Its inline style is
  // !important, so the page's own styles can't hide or move it, and it is put back if the page takes it out.
  const HOST_STYLE = ['all: initial', 'display: block', 'position: fixed', 'top: 0', 'left: 0', 'width: 0', 'height: 0',
    'visibility: visible', 'opacity: 1', 'z-index: 2147483647'].map(function (d) { return d + ' !important'; }).join('; ');
  function attach() {
    if (!host.isConnected) (document.documentElement || document.body).appendChild(host);
    Array.from(host.attributes).forEach(function (a) { if (a.name !== 'style') host.removeAttribute(a.name); });   // inert, hidden…
    if (host.getAttribute('style') !== HOST_STYLE) host.setAttribute('style', HOST_STYLE);
  }

  function ui() {
    if (host) { attach(); return shadow; }
    host = document.createElement('countersign-ui');
    // Closed, so the chat page's own scripts can't read the box or press its buttons; the extension's test page
    // (tests/e2e.mjs, only in the test build) leaves it open for the test to look inside
    shadow = host.attachShadow({ mode: site.test ? 'open' : 'closed' });
    const style = document.createElement('style');
    style.textContent = CSS;
    const root = document.createElement('div');
    root.className = 'root';
    shadow.append(style, root);
    attach();
    return shadow;
  }

  const uiRoot = function () { return ui().querySelector('.root'); };

  function inOwnUi(e) {
    return !!host && (e.composedPath ? e.composedPath() : []).indexOf(host) >= 0;
  }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
    if (text != null) node.textContent = text;
    return node;
  }

  // ask({title, items: [{text, hint}], where, buttons: [{id, label, kind}]}) -> Promise of the chosen id
  function ask(opts) {
    return new Promise(function (resolve) {
      const back = el('div', { class: 'backdrop' });
      const card = el('div', { class: 'card', role: 'alertdialog', 'aria-modal': 'true', 'aria-labelledby': 'cs-title', 'aria-describedby': 'cs-items' });
      card.append(el('div', { class: 'brand' }, 'Countersign'), el('h2', { id: 'cs-title' }, opts.title));
      const list = el('ul', { id: 'cs-items' });
      opts.items.forEach(function (item) {
        const li = el('li');
        li.append(el('span', null, item.text));
        if (item.hint) li.append(el('code', null, item.hint));
        list.append(li);
      });
      card.append(list);
      if (opts.where) card.append(el('p', null, opts.where));
      const row = el('div', { class: 'buttons' });
      const buttons = opts.buttons.map(function (b) {
        const button = el('button', { type: 'button', class: b.kind || '' }, b.label);
        button.dataset.choice = b.id;
        button.addEventListener('click', function (e) { e.stopPropagation(); if (e.isTrusted) finish(b.id); });
        button.addEventListener('focus', function () { focused = button; });
        row.append(button);
        return button;
      });
      let focused = null;
      // It rises in once; put back on the page, it doesn't start over (a box that keeps moving is hard to click)
      card.addEventListener('animationend', function () { card.style.animation = 'none'; });
      card.append(row, el('p', { class: 'muted' }, 'Checked on this computer by Countersign. Nothing has been sent yet.'));
      back.append(card);
      back.addEventListener('mousedown', function (e) { if (e.target === back) e.preventDefault(); });
      const before = document.activeElement;
      uiRoot().append(back);
      dialog = { buttons: buttons, cancel: opts.buttons[opts.buttons.length - 1].id, finish: finish };
      buttons[0].focus({ preventScroll: true });
      setTimeout(function () { if (dialog && buttons.indexOf(shadow.activeElement) < 0) buttons[0].focus({ preventScroll: true }); }, 0);
      // While it's open, a page that takes the box out or changes it gets it put straight back
      // At most once a frame: a page whose own watcher takes it out again can't start an endless back and forth
      let queued = false;
      const restore = function () {
        if (queued) return;
        queued = true;
        requestAnimationFrame(function () {
          queued = false;
          if (done) return;
          const wasGone = !host.isConnected;
          if (wasGone) card.style.animation = 'none';
          attach();
          if (wasGone && buttons.indexOf(shadow.activeElement) < 0) (focused || buttons[0]).focus({ preventScroll: true });
        });
      };
      const watch = new MutationObserver(restore);
      watch.observe(document.documentElement, { childList: true });
      watch.observe(host, { attributes: true });
      const keep = setInterval(restore, 250);           // in case the page swaps out <html> itself
      let done = false;
      function finish(choice) {
        if (done) return;
        done = true;
        clearInterval(keep);
        watch.disconnect();
        back.remove();
        dialog = null;
        if (choice === 'cancel' && before && before.focus) before.focus({ preventScroll: true });
        resolve(choice);
      }
    });
  }

  // While the pause box is open every key goes to it, wherever the focus is: nothing reaches the page behind it
  // (no typing into the message box, no Enter that sends), and the page's own shortcuts don't fire
  function dialogKey(e) {
    e.stopImmediatePropagation();
    if (e.type !== 'keydown') return;
    if (e.cancelable && !e.ctrlKey && !e.metaKey && !e.altKey) e.preventDefault();
    if (!e.isTrusted) return;                                     // a key the page made up doesn't answer for the person
    const buttons = dialog.buttons;
    const at = buttons.indexOf(shadow.activeElement);
    if (e.key === 'Escape') { e.preventDefault(); dialog.finish(dialog.cancel); }
    else if (e.key === 'Tab' || e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      e.preventDefault();
      const step = (e.key === 'ArrowLeft' || (e.key === 'Tab' && e.shiftKey)) ? -1 : 1;
      buttons[(at + step + buttons.length) % buttons.length].focus();
    } else if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      dialog.finish((buttons[at] || buttons[0]).dataset.choice);
    }
  }

  let toastTimer = null;
  function toast(message) {
    const root = uiRoot();
    let t = root.querySelector('.toast');
    if (!t) { t = el('div', { class: 'toast', role: 'status' }); root.append(t); }
    t.textContent = message;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.remove(); }, 5000);
  }

  // ── what to say ─────────────────────────────────────────────────────────────────────────────────

  function riskOf(findings) {
    return findings.some(function (f) { return f.risk === 'secrets'; }) ? 'secrets' : 'publish';
  }

  function textItems(findings) {
    return D.summarize(findings).map(function (g) { return { text: D.describe(g), hint: g.hints.join('   ') }; });
  }

  function fileItems(results) {
    return results.map(function (r) {
      if (!r.findings.length) return { text: r.file.name + ': a file that usually holds keys or passwords (Countersign can\u2019t read inside it)' };
      return { text: r.file.name + ': ' + D.summarize(r.findings).map(D.describe).join(', ') };
    });
  }

  function titleFor(action, count) {
    const what = count === 1 ? 'something that looks private' : count + ' things that look private';
    if (action === 'send') return 'This message has ' + what;
    if (action === 'upload') return (count === 1 ? 'This file has ' : 'These files have ') + what;
    return 'What you\u2019re adding has ' + what;
  }

  const BUTTONS = {
    paste: [{ id: 'hide', label: 'Add it with them hidden', kind: 'primary' }, { id: 'as-is', label: 'Add it as it is' }, { id: 'cancel', label: 'Cancel', kind: 'quiet' }],
    send: [{ id: 'hide', label: 'Hide them and send', kind: 'primary' }, { id: 'as-is', label: 'Send as it is' }, { id: 'cancel', label: 'Go back', kind: 'quiet' }],
    upload: [{ id: 'hide', label: 'Upload with them hidden', kind: 'primary' }, { id: 'as-is', label: 'Upload as it is' }, { id: 'cancel', label: 'Don\u2019t upload', kind: 'quiet' }],
  };

  // Show the pause box, record the answer, return it
  async function pause(action, findings, fileResults) {
    const askedAt = Date.now();
    const items = textItems(findings).concat(fileItems(fileResults));
    const count = findings.length + fileResults.reduce(function (n, r) { return n + Math.max(1, r.findings.length); }, 0);
    let where = 'If you go on, ' + (count === 1 ? 'it goes' : 'they go') + ' to ' + site.name + '.';
    if (fileResults.some(function (r) { return !r.findings.length; })) where += ' Hiding leaves out the files Countersign can\u2019t read.';
    const choice = await ask({ title: titleFor(action, count), items: items, where: where, buttons: BUTTONS[action === 'drop' || action === 'insert' ? 'paste' : action] });
    const lines = D.summarize(findings.concat([].concat.apply([], fileResults.map(function (r) { return r.findings; })))).map(D.describe)
      .concat(fileResults.filter(function (r) { return !r.findings.length; }).map(function () { return 'a key or password file it can\u2019t read'; }));
    const all = findings.concat([].concat.apply([], fileResults.map(function (r) { return r.findings; })));
    record(action, lines, all.length ? riskOf(all) : 'secrets', choice, askedAt);
    return choice;
  }

  // One held-back action at a time. If checking fails, what was held back stays held back, and the person is told.
  function guarded(task) {
    busy = true;
    Promise.resolve().then(task).catch(function () {
      toast('Countersign couldn\u2019t finish checking that, so it was held back. Try again.');
    }).finally(function () { busy = false; });
  }

  function stillBusy() { toast('Countersign is still checking the last one.'); }

  // ── files ───────────────────────────────────────────────────────────────────────────────────────

  function worthReading(f) {
    const info = D.fileInfo(f.name, f.type, f.size);
    return info.readable || info.secretName || info.tooBig;
  }

  const READ_BUDGET = 50 * 1024 * 1024;     // a folder of thousands of files: read this much, say what was left

  async function checkFiles(files) {
    const out = [];
    let read = 0, skipped = 0;
    for (let i = 0; i < files.length; i++) {
      const f = files[i];
      const info = D.fileInfo(f.name, f.type, f.size);
      if (!info.readable && !info.secretName) { if (info.tooBig) skipped++; continue; }    // too big to read: said below
      let text = null, findings = [];
      if (info.readable && read + f.size > READ_BUDGET) { skipped++; continue; }
      if (info.readable) {
        read += f.size;
        try { text = await f.text(); findings = scanText(text).findings; } catch (err) { text = null; }
      }
      if (findings.length || (info.secretName && text === null)) out.push({ file: f, text: text, findings: findings });
    }
    if (skipped) toast('Countersign didn\u2019t check ' + skipped + (skipped === 1 ? ' file' : ' files') + ': it reads up to ' + Math.round(READ_BUDGET / 1048576) + ' MB of text per upload.');
    return out;
  }

  // The files to hand on after "with them hidden": cleaned copies, and none of the unreadable key files
  function hiddenFiles(files, results) {
    const out = [];
    files.forEach(function (f) {
      const r = results.find(function (x) { return x.file === f; });
      if (!r) out.push(f);
      else if (r.text !== null && r.findings.length) out.push(new File([D.redact(r.text, r.findings)], f.name, { type: f.type || 'text/plain', lastModified: f.lastModified }));
    });
    return out;
  }

  // ── pastes and drops ────────────────────────────────────────────────────────────────────────────

  function onPaste(e) {
    if (replaying || !settings.paste || inOwnUi(e)) return;
    const target = editableRoot(pathTarget(e));
    const dt = e.clipboardData;
    if (!target || !dt) return;
    const data = clip(dt);
    const files = settings.files ? data.files : [];
    const found = data.scanned ? scanText(data.scanned).findings : [];
    if (!found.length && !files.some(worthReading)) return;
    stop(e);
    if (busy) { stillBusy(); return; }
    const saved = saveSelection(target);
    guarded(function () { return handleAdd('paste', target, saved, data, found, function (d) { return pasteInto(target, d); }); });
  }

  function onDrop(e) {
    if (replaying || inOwnUi(e)) return;
    const dt = e.dataTransfer;
    if (!dt) return;
    const target = pathTarget(e);
    const data = clip(dt);
    const files = settings.files ? data.files : [];
    const found = settings.paste && data.scanned && editableRoot(target) ? scanText(data.scanned).findings : [];
    if (!found.length && !files.some(worthReading)) return;
    stop(e);
    if (busy) { stillBusy(); return; }
    const point = { clientX: e.clientX, clientY: e.clientY, screenX: e.screenX, screenY: e.screenY };
    guarded(function () { return handleAdd('drop', target, null, data, found, function (d) {
      const out = new DataTransfer();
      if (d.text) out.setData('text/plain', d.text);
      if (d.html) out.setData('text/html', d.html);
      (d.files || []).forEach(function (f) { out.items.add(f); });
      const ev = new DragEvent('drop', Object.assign({ dataTransfer: out, bubbles: true, cancelable: true, composed: true }, point));
      replaying++;
      try { target.dispatchEvent(ev); } finally { replaying--; }
      const box = editableRoot(target);
      if (!ev.defaultPrevented && d.text && box) { box.focus(); typeText(box, d.text); }
      return true;
    }, function () {
      replaying++;
      try { target.dispatchEvent(new DragEvent('dragleave', Object.assign({ dataTransfer: new DataTransfer(), bubbles: true, composed: true }, point))); } finally { replaying--; }
    }); });
  }

  // Text that lands in one go without a paste: dictation, autofill, a text expander, a tool typing for you. It is
  // checked before it reaches the box. Typing one key at a time is checked when you send (some sites read the box
  // while you type, for suggestions, so a private thing typed by hand may reach them before that).
  function onBeforeInput(e) {
    if (replaying || dialog || !settings.paste || !e.isTrusted || inOwnUi(e)) return;   // a made-up event inserts nothing
    if (e.inputType !== 'insertText' && e.inputType !== 'insertReplacementText') return;
    const text = e.data || (e.dataTransfer ? e.dataTransfer.getData('text/plain') : '') || '';
    if (text.length < 6) return;
    const target = editableRoot(pathTarget(e));
    if (!target) return;
    const found = scanText(text).findings;
    if (!found.length) return;
    stop(e);
    if (busy) { stillBusy(); return; }
    const saved = saveSelection(target);
    const data = { text: text, html: '', files: [], scanned: text };
    guarded(function () { return handleAdd('insert', target, saved, data, found, function (d) { return typeText(target, d.text); }); });
  }

  // What a paste or drop carries. Text copied from some apps comes only as HTML: its words are checked too.
  function clip(dt) {
    const text = dt.getData('text/plain') || '';
    const html = dt.getData('text/html') || '';
    let scanned = text;
    if (!scanned && html) {
      try { scanned = new DOMParser().parseFromString(html, 'text/html').body.textContent || ''; } catch (err) { scanned = ''; }
    }
    return { text: text, html: html, files: Array.from(dt.files || []), scanned: scanned };
  }

  // A paste or drop held back: check its files, ask if anything was found, then hand on what the person chose
  async function handleAdd(action, target, saved, data, found, deliver, cancelled) {
    const results = settings.files && data.files.length ? await checkFiles(data.files) : [];
    if (!found.length && !results.length) {
      if (saved) restoreSelection(target, saved);
      deliver(data);
      return;
    }
    const choice = await pause(action, found, results);
    if (choice === 'cancel') { if (cancelled) cancelled(); return; }
    if (saved) restoreSelection(target, saved);
    if (choice === 'as-is') {
      approve(found);
      results.forEach(function (r) { approve(r.findings); });
      deliver(data);
    } else {
      deliver({ text: found.length ? D.redact(data.scanned, found) : data.text, html: found.length ? '' : data.html, files: hiddenFiles(data.files, results) });
    }
  }

  // ── uploads through a file picker ───────────────────────────────────────────────────────────────

  function onFilePicked(e) {
    if (replaying || !settings.files) return;
    const input = pathTarget(e);
    if (!input || input.tagName !== 'INPUT' || input.type !== 'file') return;
    const files = Array.from(input.files || []);
    if (!files.some(worthReading)) return;
    e.stopImmediatePropagation();
    if (e.type === 'input') return;          // the change event that follows does the work
    input.value = '';                        // the page can't take the files while they're checked; put back after
    if (busy) { stillBusy(); return; }
    guarded(async function () {
      const results = await checkFiles(files);
      let pass = files;
      if (results.length) {
        const choice = await pause('upload', [], results);
        if (choice === 'cancel') return;
        if (choice === 'hide') pass = hiddenFiles(files, results);
        else results.forEach(function (r) { approve(r.findings); });
      }
      if (!pass.length) return;
      const dt = new DataTransfer();
      pass.forEach(function (f) { dt.items.add(f); });
      input.files = dt.files;
      replaying++;
      try {
        input.dispatchEvent(new Event('input', { bubbles: true, composed: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
      } finally { replaying--; }
    });
  }

  // ── sending ─────────────────────────────────────────────────────────────────────────────────────

  function onKeydown(e) {
    if (dialog) { dialogKey(e); return; }
    if (replaying || !settings.send || e.key !== 'Enter' || e.isComposing || e.keyCode === 229 || e.shiftKey || e.altKey) return;
    const box = editableRoot(pathTarget(e));
    if (!box) return;
    checkSend(box, e, { kind: 'key', ctrl: e.ctrlKey, meta: e.metaKey });
  }

  function onClick(e) {
    if (replaying || !settings.send || inOwnUi(e) || e.button > 0) return;
    const hit = closestSend(pathTarget(e));
    if (!hit) return;
    const box = findComposer(hit.button);
    if (box && (hit.own || near(hit.button, box))) checkSend(box, e, { kind: 'click', button: hit.button });
  }

  function onSubmit(e) {
    if (replaying || !settings.send) return;
    const form = e.target;
    if (!form || form.tagName !== 'FORM') return;
    const box = query(form, S.ANY_COMPOSER);
    if (box) checkSend(box, e, { kind: 'submit', form: form, submitter: e.submitter });
  }

  function checkSend(box, e, trigger) {
    const text = readText(box);
    if (!text || !text.trim()) return;
    const found = scanText(text).findings;
    if (!found.length) { noteUse(); return; }
    stop(e);
    if (busy) { stillBusy(); return; }
    guarded(async function () {
      const choice = await pause('send', found, []);
      if (choice === 'cancel') { box.focus({ preventScroll: true }); return; }
      if (choice === 'as-is') approve(found);
      else {
        await hideIn(box, found);
        await settle();
        if (scanText(readText(box)).findings.length) {
          toast('Countersign couldn\u2019t hide all of it. Edit the message before you send it.');
          return;
        }
      }
      noteUse();
      sendAgain(box, trigger);
    });
  }

  // Swap each finding for its stand-in inside the message box
  async function hideIn(box, findings) {
    box.focus({ preventScroll: true });
    if (isField(box)) {
      findings.slice().sort(function (a, b) { return b.start - a.start; }).forEach(function (f) {
        box.setSelectionRange(f.start, f.end);
        typeText(box, f.replace);
      });
      return;
    }
    let missed = false;
    findings.forEach(function (f) { if (!replaceInText(box, f.value, f.replace)) missed = true; });
    if (!missed) return;
    // A value split across lines or styles: put the hidden version of the whole message in its place
    await settle();
    const text = readText(box);
    selectAll(box);
    pasteInto(box, { text: D.redact(text, scanText(text).findings) });
  }

  function replaceInText(box, value, replacement) {
    if (!value) return false;                   // nothing to look for (text too long to check): the whole box is redone
    const walk = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    for (let node = walk.nextNode(); node; node = walk.nextNode()) {
      const at = node.data.indexOf(value);
      if (at < 0) continue;
      const range = document.createRange();
      range.setStart(node, at);
      range.setEnd(node, at + value.length);
      const sel = getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      return typeText(box, replacement);
    }
    return false;
  }

  function sendAgain(box, trigger) {
    replaying++;
    try {
      if (trigger.kind === 'click') {
        const button = trigger.button.isConnected ? trigger.button : findSendButton(box);
        if (button) { button.click(); return; }
      } else if (trigger.kind === 'submit' && trigger.form.isConnected) {
        try {
          trigger.form.requestSubmit(trigger.submitter && trigger.submitter.isConnected ? trigger.submitter : undefined);
          return;
        } catch (err) { /* the submitter wasn't a submit button */ }
      } else if (trigger.kind === 'key') {
        box.focus({ preventScroll: true });
        const ev = new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true,
          composed: true, ctrlKey: !!trigger.ctrl, metaKey: !!trigger.meta });
        box.dispatchEvent(ev);
        if (ev.defaultPrevented) return;
        const button = findSendButton(box);
        if (button) { button.click(); return; }
      }
    } finally { replaying--; }
    toast('Ready. Press Enter to send it.');
  }

  // ── "Check this" ────────────────────────────────────────────────────────────────────────────────

  function askToCheck(quote) {
    const box = findComposer(null);
    if (!box) { toast('Countersign couldn\u2019t find the message box on this page.'); return false; }
    const q = String(quote || '').replace(/\s+/g, ' ').trim().slice(0, 1500);
    const prompt = q ? settings.prompts.selection.split('{quote}').join(q) : settings.prompts.answer;
    const current = readText(box);
    caretToEnd(box);
    pasteInto(box, { text: (current && current.trim() ? '\n\n' : '') + prompt });
    toast('Added a request to check. Read it, then send it when you\u2019re ready.');
    return true;
  }

  let chip = null;
  function hideChip() { if (chip) { chip.remove(); chip = null; } }

  function onMouseUp(e) {
    if (!settings.checkThis || inOwnUi(e) || dialog) return;
    setTimeout(function () {
      hideChip();
      const sel = getSelection();
      const text = sel ? sel.toString().trim() : '';
      if (text.length < 12 || !sel.rangeCount || editableRoot(sel.anchorNode)) return;
      const rect = sel.getRangeAt(0).getBoundingClientRect();
      if (!rect.width && !rect.height) return;
      chip = el('button', { type: 'button', class: 'chip', title: 'Ask the assistant to check what you selected' }, 'Check this');
      chip.style.left = Math.max(8, Math.min(innerWidth - 110, rect.left + rect.width / 2 - 45)) + 'px';
      chip.style.top = (rect.bottom + 44 < innerHeight ? rect.bottom + 8 : Math.max(8, rect.top - 40)) + 'px';
      chip.addEventListener('mousedown', function (ev) { ev.preventDefault(); ev.stopPropagation(); });
      chip.addEventListener('click', function (ev) { ev.stopPropagation(); hideChip(); askToCheck(text); });
      uiRoot().append(chip);
    }, 0);
  }

  // ── wiring ──────────────────────────────────────────────────────────────────────────────────────

  const capture = { capture: true };
  window.addEventListener('paste', onPaste, capture);
  window.addEventListener('drop', onDrop, capture);
  window.addEventListener('beforeinput', onBeforeInput, capture);
  window.addEventListener('input', onFilePicked, capture);
  window.addEventListener('change', onFilePicked, capture);
  window.addEventListener('keydown', onKeydown, capture);
  ['keyup', 'keypress'].forEach(function (type) {
    window.addEventListener(type, function (e) { if (dialog) dialogKey(e); }, capture);
  });
  window.addEventListener('click', onClick, capture);
  window.addEventListener('submit', onSubmit, capture);
  window.addEventListener('focusin', function (e) {
    const box = editableRoot(pathTarget(e));
    if (box) lastEditable = box;
  }, capture);
  window.addEventListener('mouseup', onMouseUp, capture);
  window.addEventListener('mousedown', function (e) { if (chip && !inOwnUi(e)) hideChip(); }, capture);
  window.addEventListener('scroll', hideChip, { capture: true, passive: true });

  try {
    chrome.runtime.onMessage.addListener(function (message, sender, reply) {
      if (!message || sender.id !== chrome.runtime.id) return;
      if (message.type === 'check-this') reply({ ok: askToCheck(message.text) });
      else if (message.type === 'status') reply({ site: site.name, paused: pausedHere });
    });
  } catch (err) { /* not in an extension (the unit tests load this file on its own) */ }
})();
