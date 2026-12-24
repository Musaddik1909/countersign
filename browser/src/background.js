// Countersign for chat assistants: the background page. It is the only writer of the record (so receipts from
// several tabs can't fork the chain), and it adds the "check this" menu item and keyboard shortcut. It makes no
// network requests.
importScripts('record.js', 'sites.js', 'settings.js');

const R = self.CountersignRecord, S = self.CountersignSites, CS = self.CountersignSettings;
const RECORD = 'cs_record';
const RISKS = ['secrets', 'publish'];
const CHOICES = ['hide', 'as-is', 'cancel'];
const VERBS = { paste: 'paste into', drop: 'drop into', insert: 'add text to', send: 'send a message on', upload: 'upload a file to' };

async function getSettings() {
  try { return CS.merge((await chrome.storage.local.get(CS.KEY))[CS.KEY]); } catch (err) { return CS.merge({}); }
}

// One change to the record at a time, in order
let queue = Promise.resolve();
function withRecord(change) {
  const run = queue.catch(function () {}).then(async function () {
    const state = (await chrome.storage.local.get(RECORD))[RECORD] || R.emptyState();
    const out = await change(state);
    await chrome.storage.local.set({ [RECORD]: state });
    return out;
  });
  queue = run;
  return run;
}

// Each browser run is one session in the record, opened by a `session` receipt. `since` is when the first thing
// recorded in it happened (a pause box is recorded once answered), so the session never starts after it.
async function sessionId(state, since) {
  let id = null;
  try { id = (await chrome.storage.session.get('cs_session')).cs_session; } catch (err) { id = null; }
  const last = state.receipts[state.receipts.length - 1];
  if (id && last && last.session === id) return id;
  if (!id) {
    id = 'browser-' + crypto.randomUUID();
    try { await chrome.storage.session.set({ cs_session: id }); } catch (err) { /* kept for this wake-up only */ }
  }
  if (!state.receipts.some(function (r) { return r.type === 'session' && r.session === id; })) {
    const now = new Date();
    await R.append(state, { type: 'session', ts: R.nowIso(since && since < now ? since : now), session: id, source: 'countersign-browser', mode: null,
      browser: (navigator.userAgentData && navigator.userAgentData.brands || []).map(function (b) { return b.brand; }).filter(function (b) { return !/Not.A.Brand/i.test(b); }).join(', ') || 'Chromium' });
  }
  return id;
}

function text(value, max) { return String(value == null ? '' : value).slice(0, max || 200); }

function hostOf(sender) {
  try { return new URL(sender.url || (sender.tab && sender.tab.url) || '').hostname || 'unknown site'; } catch (err) { return 'unknown site'; }
}

async function onDecision(msg, sender) {
  const settings = await getSettings();
  if (!settings.keepRecord || !VERBS[msg.action] || CHOICES.indexOf(msg.choice) < 0) return;
  const risk = RISKS.indexOf(msg.risk) >= 0 ? msg.risk : 'secrets';
  const found = (Array.isArray(msg.found) ? msg.found : []).slice(0, 30).map(function (x) { return text(x, 120); });
  const host = hostOf(sender);
  const site = text(msg.site, 60);
  const by = settings.name.trim() || 'the person at the browser';
  const now = Date.now();
  const asked = new Date(Number.isFinite(msg.askedAt) && msg.askedAt <= now ? msg.askedAt : now);
  await withRecord(async function (state) {
    const session = await sessionId(state, asked);
    const command = VERBS[msg.action] + ' ' + host;
    const gate = await R.append(state, { type: 'gate', ts: R.nowIso(asked), session: session, tool: 'browser', decision: 'ask', risk: risk,
      command: command, what: found.join(', '), undo: null, site: site, host: host,
      reason_shown: 'Looks private: ' + found.join(', ') });
    if (msg.choice === 'cancel') {
      await R.append(state, { type: 'declined', session: session, gate: gate.hash, risk: risk, command: command, by: by, site: site, host: host });
    } else {
      await R.append(state, { type: 'action', session: session, tool: 'browser', command: command, risk: risk,
        what: msg.choice === 'hide' ? 'went ahead with them hidden' : 'went ahead as it was', hidden: msg.choice === 'hide',
        ok: true, site: site, host: host, approval: { gate: gate.hash, asked_at: gate.ts, by: by } });
    }
  });
}

async function onUse(msg, sender) {
  const settings = await getSettings();
  if (!settings.keepRecord || !settings.recordUse) return;
  const host = hostOf(sender);
  await withRecord(async function (state) {
    const session = await sessionId(state);
    await R.append(state, { type: 'turn', session: session, site: text(msg.site, 60), host: host });
  });
}

// The extension's own pages (settings, popup) as opposed to its script in a chat page; both can be in a tab
function fromOwnPage(sender) { return String(sender.url || '').indexOf(chrome.runtime.getURL('')) === 0; }

chrome.runtime.onMessage.addListener(function (msg, sender, reply) {
  if (!msg || sender.id !== chrome.runtime.id) return;
  const own = fromOwnPage(sender);
  if (msg.type === 'decision' && sender.tab && !own) { onDecision(msg, sender).then(function () { reply({ ok: true }); }, function (err) { reply({ ok: false, error: String(err) }); }); return true; }
  if (msg.type === 'used' && sender.tab && !own) { onUse(msg, sender).then(function () { reply({ ok: true }); }, function (err) { reply({ ok: false, error: String(err) }); }); return true; }
  if (msg.type === 'record:clear' && own) {
    withRecord(function (state) { state.receipts = []; state.dropped = 0; state.anchor = R.GENESIS; })
      .then(function () { reply({ ok: true }); }, function (err) { reply({ ok: false, error: String(err) }); });
    return true;
  }
});

function ask(tabId, message) {
  chrome.tabs.sendMessage(tabId, message).catch(function () { /* not a page Countersign runs on */ });
}

chrome.runtime.onInstalled.addListener(function () {
  chrome.contextMenus.removeAll(function () {
    chrome.contextMenus.create({ id: 'cs-check', title: 'Ask the assistant to check this', contexts: ['selection'], documentUrlPatterns: S.patterns() });
  });
});

chrome.contextMenus.onClicked.addListener(function (info, tab) {
  if (info.menuItemId === 'cs-check' && tab && tab.id >= 0) ask(tab.id, { type: 'check-this', text: info.selectionText || '' });
});

chrome.commands.onCommand.addListener(function (command, tab) {
  if (command === 'check-answer' && tab && tab.id >= 0) ask(tab.id, { type: 'check-this' });
});
