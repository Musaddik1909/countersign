'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const R = require('../src/record.js');

test('canonical JSON matches the format: sorted keys, no spaces, UTF-8 left as it is', () => {
  assert.equal(R.canonical({ b: 1, a: [true, null, 'x'], c: { z: 'é', y: '\n\u0001"' } }),
    '{"a":[true,null,"x"],"b":1,"c":{"y":"\\n\\u0001\\"","z":"é"}}');
});

test('fingerprints chain from 64 zeros, as spec/README.md says', async () => {
  const state = R.emptyState();
  const r = await R.append(state, { type: 'session', ts: '2026-12-24T10:00:00+05:30', session: 's', source: 'countersign-browser', mode: null });
  const body = '{"mode":null,"prev":"' + '0'.repeat(64) + '","session":"s","source":"countersign-browser","ts":"2026-12-24T10:00:00+05:30","type":"session"}';
  assert.equal(r.prev, '0'.repeat(64));
  assert.equal(r.hash, crypto.createHash('sha256').update('0'.repeat(64) + body, 'utf8').digest('hex'));
});

test('editing, removing or reordering a receipt shows', async () => {
  const state = R.emptyState();
  for (let i = 0; i < 5; i++) await R.append(state, { type: 'gate', decision: 'ask', risk: 'secrets', command: 'paste into chatgpt.com', what: 'a PAN ' + i });
  assert.deepEqual(await R.verify(state), { intact: true, count: 5, brokenAt: null });
  const edited = JSON.parse(JSON.stringify(state));
  edited.receipts[2].what = 'nothing';
  assert.equal((await R.verify(edited)).brokenAt, 3);
  const removed = JSON.parse(JSON.stringify(state));
  removed.receipts.splice(1, 1);
  assert.equal((await R.verify(removed)).brokenAt, 2);
  const swapped = JSON.parse(JSON.stringify(state));
  swapped.receipts.reverse();
  assert.equal((await R.verify(swapped)).brokenAt, 1);
});

test('old receipts drop off the start and the chain still checks from its anchor', async () => {
  const state = R.emptyState();
  for (let i = 0; i < R.KEEP + 3; i++) await R.append(state, { type: 'turn', site: 'ChatGPT', n: i });
  assert.equal(state.receipts.length, R.KEEP);
  assert.equal(state.dropped, 3);
  assert.notEqual(state.anchor, R.GENESIS);
  assert.equal((await R.verify(state)).intact, true);
  const b = await R.bundle(state, '0.7.0');
  assert.deepEqual([b.range.first, b.range.last, b.range.count, b.record.entries], [4, R.KEEP + 3, R.KEEP, R.KEEP + 3]);
  assert.equal(b.range.anchor, state.anchor);
});

test('a bundle has what the schema requires', async () => {
  const state = R.emptyState();
  await R.append(state, { type: 'session', session: 's', source: 'countersign-browser', mode: null });
  const b = await R.bundle(state, '0.7.0');
  for (const k of ['format', 'generator', 'exported_at', 'range', 'receipts']) assert.ok(k in b, k);
  assert.equal(b.format, 'agent-receipt/0.1');
  assert.match(b.exported_at, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$/);
  assert.equal(b.range.head, state.receipts[0].hash);
  await assert.rejects(R.bundle(R.emptyState(), '0.7.0'));
});

test('time is local with its offset', () => {
  assert.match(R.nowIso(new Date(Date.UTC(2026, 0, 2, 3, 4, 5))), /^2026-01-0[12]T\d\d:\d\d:05[+-]\d\d:\d\d$/);
});

test('values that print differently in Python are made safe', async () => {
  const state = R.emptyState();
  const r = await R.append(state, { type: 'turn', site: 'x', ratio: 0.5, lone: 'a\ud800b', gone: undefined });
  assert.equal(r.ratio, '0.5');
  assert.equal(r.lone, 'a\ufffdb');
  assert.ok(!('gone' in r));
});

test('summary counts', () => {
  const s = R.summary([{ type: 'gate', site: 'ChatGPT' }, { type: 'action', hidden: true }, { type: 'gate', site: 'Claude' },
    { type: 'declined' }, { type: 'turn', site: 'ChatGPT' }]);
  assert.deepEqual(s, { paused: 2, hidden: 1, asIs: 0, cancelled: 1, used: 1, sites: { ChatGPT: 2, Claude: 1 } });
});
