'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const S = require('../src/sites.js');
const CS = require('../src/settings.js');
const D = require('../src/detect.js');

const root = path.join(__dirname, '..');
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8'));

test('the manifest lists the same sites as sites.js', () => {
  assert.deepEqual(manifest.content_scripts[0].matches.slice().sort(), S.patterns().sort());
});

test('every file the manifest and pages name exists', () => {
  const files = [manifest.background.service_worker, manifest.action.default_popup, manifest.options_ui.page]
    .concat(manifest.content_scripts[0].js, Object.values(manifest.icons), Object.values(manifest.action.default_icon));
  for (const f of files) assert.ok(fs.existsSync(path.join(root, f)), f);
  for (const page of ['popup.html', 'options.html']) {
    const html = fs.readFileSync(path.join(root, page), 'utf8');
    for (const m of html.matchAll(/(?:src|href)="([^"#:]+)"/g)) assert.ok(fs.existsSync(path.join(root, m[1])), page + ': ' + m[1]);
    assert.doesNotMatch(html, /<script>(?!<\/script>)|\son[a-z]+="/, page + ' has inline script, which the CSP blocks');
  }
  const bg = fs.readFileSync(path.join(root, manifest.background.service_worker), 'utf8');
  for (const m of bg.matchAll(/importScripts\(([^)]*)\)/g)) {
    for (const f of m[1].split(',').map((x) => x.trim().replace(/['"]/g, ''))) assert.ok(fs.existsSync(path.join(root, 'src', f)), f);
  }
});

test('nothing in the extension talks to the network', () => {
  assert.match(manifest.content_security_policy.extension_pages, /connect-src 'none'/);
  assert.deepEqual(manifest.permissions.sort(), ['contextMenus', 'storage']);
  assert.equal(manifest.host_permissions, undefined);
  const code = ['src/content.js', 'src/background.js', 'src/detect.js', 'src/record.js', 'src/sites.js', 'src/settings.js', 'popup.js', 'options.js']
    .map((f) => fs.readFileSync(path.join(root, f), 'utf8')).join('\n');
  assert.doesNotMatch(code, /\bfetch\(|XMLHttpRequest|WebSocket|sendBeacon|EventSource|navigator\.connection|\.src\s*=\s*['"]https?:/);
});

test('the manifest version is the plugin version', () => {
  const plugin = JSON.parse(fs.readFileSync(path.join(root, '..', '.claude-plugin', 'plugin.json'), 'utf8'));
  assert.equal(manifest.version, plugin.version);
});

test('finding sites', () => {
  assert.equal(S.find('chatgpt.com', '/c/1').name, 'ChatGPT');
  assert.equal(S.find('CLAUDE.AI', '/').name, 'Claude');
  assert.equal(S.find('huggingface.co', '/chat/x').name, 'HuggingChat');
  assert.equal(S.find('huggingface.co', '/models'), null);
  assert.equal(S.find('example.com', '/'), null);
  assert.equal(S.testSite('example.com'), null);
});

test('settings: stored values are checked, missing ones take the defaults', () => {
  const s = CS.merge({ paste: false, kinds: { pan: false, bogus: true }, recordUse: 'yes', prompts: { answer: '  ' }, name: 'x'.repeat(200) });
  assert.equal(s.paste, false);
  assert.equal(s.send, true);
  assert.equal(s.kinds.pan, false);
  assert.equal(s.kinds.card, true);
  assert.ok(!('bogus' in s.kinds));
  assert.equal(s.recordUse, false);
  assert.equal(s.prompts.answer, CS.PROMPTS.answer);
  assert.equal(s.name.length, 80);
  assert.deepEqual(Object.keys(CS.DEFAULTS.kinds).sort(), Object.keys(D.KINDS).sort());
  assert.deepEqual(CS.merge(null), CS.merge({}));
});
