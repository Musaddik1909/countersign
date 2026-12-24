'use strict';
(async function () {
  const $ = function (id) { return document.getElementById(id); };
  const D = globalThis.CountersignDetect, R = globalThis.CountersignRecord, CS = globalThis.CountersignSettings;
  const manifest = chrome.runtime.getManifest();
  $('version').textContent = 'Version ' + manifest.version + '. Checks on this computer; sends nothing anywhere.';
  try {
    const cmd = (await chrome.commands.getAll()).find(function (c) { return c.name === 'check-answer'; });
    if (cmd && cmd.shortcut) $('shortcut').textContent = cmd.shortcut;
  } catch (err) { /* keep the default text */ }

  let settings = CS.merge((await chrome.storage.local.get(CS.KEY))[CS.KEY]);
  const save = function () { return chrome.storage.local.set({ [CS.KEY]: settings }); };

  // what to look for
  Object.keys(D.KINDS).forEach(function (k) {
    const label = document.createElement('label');
    label.className = 'check';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = settings.kinds[k] !== false;
    box.dataset.kind = k;
    box.addEventListener('change', function () { settings.kinds[k] = box.checked; save(); tryIt(); });
    const span = document.createElement('span');
    span.textContent = D.KINDS[k].label;
    label.append(box, span);
    $('kinds').append(label);
  });

  ['paste', 'send', 'files', 'checkThis', 'keepRecord', 'recordUse'].forEach(function (k) {
    $(k).checked = !!settings[k];
    $(k).addEventListener('change', function () { settings[k] = $(k).checked; save(); });
  });
  $('name').value = settings.name;
  $('name').addEventListener('change', function () { settings.name = $('name').value.trim().slice(0, 80); save(); });

  // prompts
  const prompts = function () {
    $('p-selection').value = settings.prompts.selection;
    $('p-answer').value = settings.prompts.answer;
  };
  prompts();
  [['p-selection', 'selection'], ['p-answer', 'answer']].forEach(function (pair) {
    $(pair[0]).addEventListener('change', function () {
      const v = $(pair[0]).value.trim();
      settings.prompts[pair[1]] = v || CS.PROMPTS[pair[1]];
      save();
      prompts();
    });
  });
  $('reset-prompts').addEventListener('click', function () {
    settings.prompts = { selection: CS.PROMPTS.selection, answer: CS.PROMPTS.answer };
    save();
    prompts();
  });

  // try it
  function tryIt() {
    const out = $('try-out');
    out.textContent = '';
    const text = $('try').value;
    if (!text.trim()) return;
    const found = D.scan(text, { kinds: settings.kinds }).findings;
    if (!found.length) {
      const li = document.createElement('li');
      li.textContent = 'Nothing Countersign would pause for.';
      out.append(li);
      return;
    }
    D.summarize(found).forEach(function (g) {
      const li = document.createElement('li');
      const what = document.createElement('span');
      what.textContent = D.describe(g);
      const hint = document.createElement('code');
      hint.textContent = g.hints.join('   ');
      li.append(what, hint);
      out.append(li);
    });
  }
  $('try').addEventListener('input', tryIt);

  // record
  const CHOICE = { gate: 'paused', declined: 'stopped', session: 'browser started', turn: 'message sent' };
  async function load() { return (await chrome.storage.local.get('cs_record')).cs_record || R.emptyState(); }

  async function showRecord(note) {
    const state = await load();
    const rows = $('rows');
    rows.textContent = '';
    const shown = state.receipts.filter(function (r) { return r.type !== 'gate'; }).slice(-100).reverse();
    shown.forEach(function (r) {
      const tr = document.createElement('tr');
      const gate = r.approval ? state.receipts.find(function (g) { return g.hash === r.approval.gate; }) :
        (r.gate ? state.receipts.find(function (g) { return g.hash === r.gate; }) : null);
      const cells = [
        r.ts.replace('T', ' ').slice(0, 19),
        r.host || (r.type === 'session' ? '' : '-'),
        r.type === 'session' ? '' : (gate ? gate.what : (r.type === 'turn' ? (r.site || '') : '')),
        r.type === 'action' ? (r.hidden ? 'went ahead, hidden' : 'went ahead as it was') : (CHOICE[r.type] || r.type),
      ];
      cells.forEach(function (c, i) {
        const td = document.createElement('td');
        if (i === 0) td.className = 'when';
        td.textContent = c;
        tr.append(td);
      });
      rows.append(tr);
    });
    if (!shown.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 4;
      td.className = 'muted';
      td.textContent = 'Nothing recorded yet.';
      tr.append(td);
      rows.append(tr);
    }
    const s = R.summary(state.receipts);
    $('record-status').textContent = note || (state.receipts.length
      ? (state.dropped + state.receipts.length) + ' entries: ' + s.paused + ' paused, ' + s.hidden + ' went ahead hidden, ' + s.asIs + ' as they were, ' + s.cancelled + ' stopped' + (s.used ? ', ' + s.used + ' messages sent' : '') + '.'
      : 'The record is empty.');
    $('export').disabled = !state.receipts.length;
    $('verify').disabled = !state.receipts.length;
  }

  $('verify').addEventListener('click', async function () {
    const state = await load();
    const check = await R.verify(state);
    const el = $('record-status');
    el.className = check.intact ? 'status-good' : 'status-bad';
    el.textContent = check.intact
      ? 'Record intact: ' + check.count + ' entries, none edited, removed or reordered.'
      : 'Record altered: entry ' + check.brokenAt + ' of ' + check.count + ' does not match its fingerprint.';
  });

  $('export').addEventListener('click', async function () {
    const bundle = await R.bundle(await load(), manifest.version);
    const blob = new Blob([JSON.stringify(bundle, null, 1) + '\n'], { type: 'application/json' });
    const a = document.createElement('a');
    const stamp = R.nowIso().slice(0, 19).replace(/[-:]/g, '').replace('T', '-');
    a.href = URL.createObjectURL(blob);
    a.download = 'countersign-browser-' + stamp + '.json';
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 10000);
  });

  $('clear').addEventListener('click', async function () {
    if (!confirm('Clear the whole record on this computer? This can\u2019t be undone. Export it first if you need it.')) return;
    let answer = null;
    try { answer = await chrome.runtime.sendMessage({ type: 'record:clear' }); } catch (err) { answer = { ok: false, error: String(err) }; }
    $('record-status').className = answer && answer.ok ? 'muted' : 'status-bad';
    showRecord(answer && answer.ok ? 'The record was cleared.' : 'Couldn\u2019t clear the record: ' + ((answer && answer.error) || 'no answer from the extension') + '.');
  });

  chrome.storage.onChanged.addListener(function (changes, area) {
    if (area === 'local' && changes.cs_record) showRecord();
  });
  showRecord();
})();
