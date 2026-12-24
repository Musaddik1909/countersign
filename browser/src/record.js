// The extension's record: Agent Receipt format 0.1 (spec/README.md), the same fingerprint chain the plugin
// writes, so `countersign.py verify <bundle>` checks an exported browser record too. Receipts hold what kind of
// thing was found, where and what the person chose. Never the text itself.
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CountersignRecord = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const FORMAT = 'agent-receipt/0.1';
  const GENESIS = '0'.repeat(64);
  const KEEP = 5000;              // receipts kept on this computer; older ones drop off the start of the chain

  function clean(value) {
    if (typeof value === 'string') return typeof value.toWellFormed === 'function' ? value.toWellFormed() : value;
    if (Array.isArray(value)) return value.map(clean);
    if (value && typeof value === 'object') {
      const out = {};
      Object.keys(value).forEach(function (k) { if (value[k] !== undefined) out[k] = clean(value[k]); });
      return out;
    }
    if (typeof value === 'number' && !Number.isInteger(value)) return String(value);    // floats print differently in Python
    return value;
  }

  // JSON with sorted keys and no spaces: Python's json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
  function canonical(value) {
    if (value === null || typeof value !== 'object') return JSON.stringify(value);
    if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
    return '{' + Object.keys(value).sort().map(function (k) { return JSON.stringify(k) + ':' + canonical(value[k]); }).join(',') + '}';
  }

  async function sha256hex(text) {
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
    return Array.from(new Uint8Array(digest)).map(function (b) { return b.toString(16).padStart(2, '0'); }).join('');
  }

  function entryHash(prev, receipt) {
    const body = {};
    Object.keys(receipt).forEach(function (k) { if (k !== 'hash') body[k] = receipt[k]; });
    return sha256hex(prev + canonical(body));
  }

  // ISO 8601 with the local offset, to the second (what the plugin writes)
  function nowIso(date) {
    const d = date || new Date();
    const pad = function (n) { return String(Math.floor(Math.abs(n))).padStart(2, '0'); };
    const off = -d.getTimezoneOffset();
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' + pad(d.getHours()) + ':' +
      pad(d.getMinutes()) + ':' + pad(d.getSeconds()) + (off >= 0 ? '+' : '-') + pad(off / 60) + ':' + pad(off % 60);
  }

  function emptyState() { return { receipts: [], dropped: 0, anchor: GENESIS }; }

  // Add a receipt to `state` (changed in place) and return it with its fingerprint
  async function append(state, receipt) {
    const r = clean(Object.assign({ ts: nowIso() }, receipt));
    delete r.hash;
    const last = state.receipts[state.receipts.length - 1];
    r.prev = last ? last.hash : state.anchor;
    r.hash = await entryHash(r.prev, r);
    state.receipts.push(r);
    if (state.receipts.length > KEEP) {
      const cut = state.receipts.length - KEEP;
      state.receipts.splice(0, cut);
      state.dropped += cut;
      state.anchor = state.receipts[0].prev;
    }
    return r;
  }

  // Is the chain unbroken from its anchor? {intact, count, brokenAt (1-based) or null}
  async function verify(state) {
    let prev = state.anchor;
    for (let i = 0; i < state.receipts.length; i++) {
      const r = state.receipts[i];
      if (!r || r.prev !== prev || r.hash !== await entryHash(prev, r)) return { intact: false, count: state.receipts.length, brokenAt: i + 1 };
      prev = r.hash;
    }
    return { intact: true, count: state.receipts.length, brokenAt: null };
  }

  // The whole kept record as an Agent Receipt bundle
  async function bundle(state, version) {
    if (!state.receipts.length) throw new Error('The record is empty.');
    const check = await verify(state);
    const n = state.receipts.length;
    return {
      format: FORMAT,
      generator: { name: 'countersign-browser', version: String(version || '0') },
      exported_at: nowIso(),
      project: { name: 'chat assistants' },
      agent: { name: 'browser' },
      record: { intact: check.intact, entries: state.dropped + n },
      range: { first: state.dropped + 1, last: state.dropped + n, count: n, anchor: state.anchor, head: state.receipts[n - 1].hash },
      receipts: state.receipts,
    };
  }

  // Counts for the popup and the settings page
  function summary(receipts) {
    const s = { paused: 0, hidden: 0, asIs: 0, cancelled: 0, used: 0, sites: {} };
    receipts.forEach(function (r) {
      if (r.type === 'gate') s.paused++;
      else if (r.type === 'declined') s.cancelled++;
      else if (r.type === 'action') { if (r.hidden) s.hidden++; else s.asIs++; }
      else if (r.type === 'turn') s.used++;
      if (r.site && (r.type === 'turn' || r.type === 'gate')) s.sites[r.site] = (s.sites[r.site] || 0) + 1;
    });
    return s;
  }

  return { FORMAT: FORMAT, GENESIS: GENESIS, KEEP: KEEP, canonical: canonical, entryHash: entryHash, nowIso: nowIso,
    emptyState: emptyState, append: append, verify: verify, bundle: bundle, summary: summary };
});
