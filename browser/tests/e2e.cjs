// End-to-end test: loads the extension into a real Chromium browser (Edge by default; branded Chrome no longer
// loads unpacked extensions from the command line) and drives local test pages shaped like chat sites: a plain
// text box, an editor that handles its own pastes, a form, a file picker and a drop zone. Nothing leaves this
// computer: the pages are served from 127.0.0.1 and the extension makes no network requests.
//
//   node browser/tests/e2e.cjs                 (CS_BROWSER=chromium|msedge|chrome, CS_HEADED=1 to watch)
//
// It needs Playwright (`npm install -g playwright`, or the copy inside @playwright/cli) and Python for the last
// step, which checks the exported record with `countersign.py verify`.
'use strict';
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const { execSync, spawnSync } = require('node:child_process');

const ROOT = path.join(__dirname, '..');
const REPO = path.join(ROOT, '..');

function loadPlaywright() {
  const tries = [process.env.PLAYWRIGHT, 'playwright', 'playwright-core'];
  try {
    const g = execSync('npm root -g', { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    tries.push(path.join(g, 'playwright'), path.join(g, '@playwright/cli/node_modules/playwright'), path.join(g, '@playwright/test/node_modules/playwright'));
  } catch (err) { /* npm not on PATH */ }
  for (const t of tries.filter(Boolean)) {
    try { return require(t); } catch (err) { /* next */ }
  }
  console.log('SKIP: Playwright is not installed (npm install -g playwright).');
  process.exit(0);
}

// ── the test build: the extension as it ships, plus 127.0.0.1 as a "chat site" ─────────────────────

function testBuild() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'countersign-ext-'));
  for (const item of ['manifest.json', 'popup.html', 'popup.js', 'options.html', 'options.js', 'ui.css', 'src', 'icons']) {
    fs.cpSync(path.join(ROOT, item), path.join(dir, item), { recursive: true });
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(dir, 'manifest.json'), 'utf8'));
  manifest.content_scripts[0].matches.push('http://127.0.0.1/*');
  fs.writeFileSync(path.join(dir, 'manifest.json'), JSON.stringify(manifest, null, 2));
  return dir;
}

// ── test pages ──────────────────────────────────────────────────────────────────────────────────────

const PAGES = {
  '/textarea': `
    <div id="answer"><p id="fact">The Eiffel Tower is about 330 metres tall and was finished in 1889.</p></div>
    <textarea id="composer" rows="4" cols="60"></textarea>
    <button id="send" type="button" aria-label="Send message">Send</button>
    <ul id="sent"></ul>
    <div><div><form id="other"><input id="nick" value="Asha"><button type="submit" id="save">Save</button></form></div></div>
    <p id="saves">0</p>
    <div class="chat"><div class="bar"><textarea id="side" rows="2"></textarea></div><div class="tools"><button type="submit" id="side-send">Submit</button></div></div>
    <ul id="side-sent"></ul>
    <script>
      document.getElementById('other').addEventListener('submit', (e) => { e.preventDefault(); const n = document.getElementById('saves'); n.textContent = String(Number(n.textContent) + 1); });
      document.getElementById('side-send').addEventListener('click', () => { const t = document.getElementById('side'); const li = document.createElement('li'); li.textContent = t.value; document.getElementById('side-sent').append(li); t.value = ''; });
      const box = document.getElementById('composer');
      function send() { if (!box.value) return; const li = document.createElement('li'); li.textContent = box.value; document.getElementById('sent').append(li); box.value = ''; }
      box.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
      document.getElementById('send').addEventListener('click', send);
    </script>`,
  // An editor that handles pastes itself (as ProseMirror, Quill and Lexical do) and sends on Enter
  '/editor': `
    <div id="composer" contenteditable="true" style="min-height:60px;border:1px solid #999"></div>
    <ul id="sent"></ul><ul id="files"></ul>
    <script>
      const ed = document.getElementById('composer');
      ed.addEventListener('paste', (e) => {
        e.preventDefault();
        for (const f of e.clipboardData.files) { const li = document.createElement('li'); li.textContent = f.name; document.getElementById('files').append(li); }
        const t = e.clipboardData.getData('text/plain');
        if (!t) return;
        const sel = getSelection(); const r = sel.getRangeAt(0); r.deleteContents();
        const node = document.createTextNode(t); r.insertNode(node); r.setStartAfter(node); r.collapse(true);
        sel.removeAllRanges(); sel.addRange(r);
      });
      ed.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); const li = document.createElement('li'); li.textContent = ed.innerText; document.getElementById('sent').append(li); ed.textContent = ''; }
      });
    </script>`,
  '/form': `
    <form id="f"><textarea id="composer" name="q"></textarea><button id="send" type="submit">Send</button></form>
    <ul id="sent"></ul>
    <script>
      document.getElementById('f').addEventListener('submit', (e) => {
        e.preventDefault(); const li = document.createElement('li'); li.textContent = document.getElementById('composer').value;
        document.getElementById('sent').append(li); document.getElementById('composer').value = '';
      });
    </script>`,
  '/upload': `
    <input type="file" id="picker" multiple>
    <div id="zone" style="width:300px;height:120px;border:2px dashed #999">Drop here</div>
    <pre id="got"></pre><pre id="dropped"></pre><pre id="inputs"></pre>
    <textarea id="composer"></textarea>
    <script>
      const picker = document.getElementById('picker');
      picker.addEventListener('input', () => { document.getElementById('inputs').textContent += 'input;'; });
      picker.addEventListener('change', async () => {
        let out = ''; for (const f of picker.files) out += f.name + ':' + (await f.text()) + '|';
        document.getElementById('got').textContent = out;
      });
      const zone = document.getElementById('zone');
      zone.addEventListener('dragover', (e) => e.preventDefault());
      zone.addEventListener('drop', async (e) => {
        e.preventDefault(); let out = '';
        for (const f of e.dataTransfer.files) out += f.name + ':' + (await f.text()) + '|';
        document.getElementById('dropped').textContent = out;
      });
    </script>`,
  // A message box inside a web component (its own shadow root), as some sites build theirs
  '/component': `
    <chat-box></chat-box>
    <ul id="sent"></ul>
    <script>
      customElements.define('chat-box', class extends HTMLElement {
        constructor() {
          super();
          const r = this.attachShadow({ mode: 'open' });
          r.innerHTML = '<textarea id="inner" rows="3" cols="50"></textarea><button id="go" aria-label="Send message">Send</button>';
          const box = r.getElementById('inner'), go = r.getElementById('go');
          go.addEventListener('click', () => { const li = document.createElement('li'); li.textContent = box.value; document.getElementById('sent').append(li); box.value = ''; });
          box.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); go.click(); } });
        }
      });
    </script>`,
  // One whose own watcher takes out anything new under <html> the moment it appears
  '/watcher': `
    <textarea id="composer" data-own></textarea>
    <pre id="ticks" data-own></pre>
    <script data-own>
      new MutationObserver(() => {
        for (const el of Array.from(document.documentElement.children)) if (el.tagName !== 'HEAD' && el.tagName !== 'BODY') el.remove();
      }).observe(document.documentElement, { childList: true });
      let n = 0; setInterval(() => { document.getElementById('ticks').textContent = String(++n); }, 20);
    </script>`,
  // A page that fights the extension: its own code takes out anything it didn't put there, its styles try to hide the
  // box, and it reads the file picker on its own instead of waiting for the change event
  '/hostile': `
    <style data-own>
      countersign-ui { display: none !important; visibility: hidden !important; opacity: 0 !important; }
      html > :not(head):not(body) { display: none !important; }
    </style>
    <textarea id="composer" data-own></textarea>
    <input type="file" id="picker" data-own>
    <pre id="seen" data-own></pre>
    <script data-own>
      setInterval(() => {
        for (const el of Array.from(document.documentElement.children)) if (el.tagName !== 'HEAD' && el.tagName !== 'BODY') el.remove();
        for (const el of Array.from(document.body.children)) if (!el.hasAttribute('data-own')) el.remove();
        const ui = document.querySelector('countersign-ui'); if (ui) ui.setAttribute('inert', '');
      }, 50);
      const picker = document.getElementById('picker'), seen = document.getElementById('seen');
      setInterval(() => { for (const f of picker.files) if (!seen.textContent.includes(f.name)) seen.textContent += f.name + ';'; }, 10);
    </script>`,
};

function serve() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const body = PAGES[req.url.split('?')[0]];
      if (!body) { res.writeHead(404); res.end(); return; }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Test chat</title></head><body>' + body + '</body></html>');
    });
    server.listen(0, '127.0.0.1', () => resolve(server));
  });
}

// ── checks ──────────────────────────────────────────────────────────────────────────────────────────

let failed = 0, passed = 0;
async function check(name, fn) {
  try { await fn(); passed++; console.log('ok   ' + name); } catch (err) { failed++; console.log('FAIL ' + name + '\n     ' + String(err && err.stack || err).split('\n').slice(0, 4).join('\n     ')); }
}
function expect(cond, message) { if (!cond) throw new Error(message); }

const rnd = (n, seed) => { let s = '', x = seed || 11; const c = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'; for (let i = 0; i < n; i++) { x = (x * 48271) % 2147483647; s += c[x % c.length]; } return s; };
const KEY = 'sk-proj-' + rnd(40);
const KEY2 = 'ghp_' + rnd(36);
const KEY3 = 'sk-proj-' + rnd(40, 23);       // keys not used before on the page, so not yet approved
const KEY4 = 'ghp_' + rnd(36, 37);
const KEY5 = 'sk-proj-' + rnd(40, 51);
const KEY6 = 'ghp_' + rnd(36, 61);
const KEY7 = 'sk-proj-' + rnd(40, 71);

(async () => {
  const { chromium } = loadPlaywright();
  const ext = testBuild();
  const server = await serve();
  const base = 'http://127.0.0.1:' + server.address().port;
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'countersign-profile-'));
  const channel = process.env.CS_BROWSER || 'msedge';
  const context = await chromium.launchPersistentContext(profile, {
    channel: channel === 'chromium' ? undefined : channel,
    headless: !process.env.CS_HEADED,
    args: ['--disable-extensions-except=' + ext, '--load-extension=' + ext, '--no-first-run', '--no-default-browser-check'],
    viewport: { width: 1100, height: 800 },
  });
  let worker = context.serviceWorkers()[0];
  if (!worker) worker = await context.waitForEvent('serviceworker', { timeout: 15000 });
  const extId = new URL(worker.url()).host;
  await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: base });
  console.log('browser: ' + channel + (process.env.CS_HEADED ? ' (headed)' : ' (headless)') + ', extension ' + extId);

  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  const dialog = () => page.locator('countersign-ui').getByRole('alertdialog');
  const choose = async (label) => { await dialog().getByRole('button', { name: label }).click(); await dialog().waitFor({ state: 'detached' }); };
  async function paste(selector, text) {
    await page.evaluate((t) => navigator.clipboard.writeText(t), text);
    await page.locator(selector).click();
    await page.keyboard.press('Control+V');
  }
  // Typed one key at a time, as a person types (text that lands in one go is checked before it goes in, so
  // fill() would be held back at once)
  async function typeIn(sel, text) { await page.locator(sel).fill(''); await page.locator(sel).pressSequentially(text); }
  const value = (sel) => page.locator(sel).evaluate((el) => (el.value !== undefined && el.tagName !== 'DIV' ? el.value : el.innerText));
  const sent = () => page.locator('#sent li').allInnerTexts();
  const settle = () => page.waitForTimeout(250);
  async function options() {
    const p = await context.newPage();
    await p.goto('chrome-extension://' + extId + '/options.html');
    return p;
  }
  async function setSettings(change) {
    const p = await options();
    await p.evaluate(async (c) => {
      const cur = (await chrome.storage.local.get('cs_settings')).cs_settings || {};
      await chrome.storage.local.set({ cs_settings: Object.assign(cur, c) });
    }, change);
    await p.close();
    await page.waitForTimeout(150);
  }

  // ── a plain text box ──
  await page.goto(base + '/textarea');

  await check('a clean paste goes straight in', async () => {
    await paste('#composer', 'hello there');
    await settle();
    expect(await dialog().count() === 0, 'a pause box opened');
    expect(await value('#composer') === 'hello there', 'got ' + JSON.stringify(await value('#composer')));
  });

  await check('pasting a key pauses, and "hidden" adds a stand-in', async () => {
    await page.fill('#composer', '');
    await paste('#composer', 'my key ' + KEY);
    await dialog().waitFor();
    const text = await dialog().innerText();
    expect(/an API key/.test(text) && /ChatGPT|Test page/.test(text), text);
    expect(await value('#composer') === '', 'the paste went in before the answer');
    await choose('Add it with them hidden');
    expect(await value('#composer') === 'my key [API key removed]', 'got ' + JSON.stringify(await value('#composer')));
  });

  await check('cancelling a paste adds nothing', async () => {
    await page.fill('#composer', '');
    await paste('#composer', KEY);
    await dialog().waitFor();
    await page.keyboard.press('Escape');
    await dialog().waitFor({ state: 'detached' });
    expect(await value('#composer') === '', 'got ' + JSON.stringify(await value('#composer')));
  });

  await check('text that lands in one go without a paste (dictation, autofill) is checked before it goes in', async () => {
    await page.fill('#composer', '');
    await page.locator('#composer').click();
    await page.keyboard.insertText('dictated ' + KEY5);
    await dialog().waitFor();
    expect(await value('#composer') === '', 'it went in before the answer: ' + JSON.stringify(await value('#composer')));
    await choose('Add it with them hidden');
    expect(await value('#composer') === 'dictated [API key removed]', 'got ' + JSON.stringify(await value('#composer')));
    await page.fill('#composer', '');
    await page.locator('#composer').click();
    await page.keyboard.insertText(KEY5);
    await dialog().waitFor();
    await page.keyboard.press('Escape');
    await dialog().waitFor({ state: 'detached' });
    expect(await value('#composer') === '', 'cancelling added it: ' + JSON.stringify(await value('#composer')));
    await page.keyboard.insertText('plain words, nothing private');
    await settle();
    expect(await dialog().count() === 0, 'plain text was held back');
    expect(await value('#composer') === 'plain words, nothing private', 'got ' + JSON.stringify(await value('#composer')));
    await page.fill('#composer', '');
  });

  await check('keys pressed while the box is open go to it, not the page: Enter in the box behind sends nothing', async () => {
    await page.fill('#composer', 'draft');
    await paste('#composer', ' ' + KEY);
    await dialog().waitFor();
    const before = (await sent()).length;
    await page.locator('#composer').evaluate((el) => el.focus());       // as if focus had stayed in the message box
    await page.keyboard.type('xyz');
    await page.keyboard.press('Enter');                                  // picks the first choice, never sends
    await dialog().waitFor({ state: 'detached' });
    expect((await sent()).length === before, 'it sent');
    expect(await value('#composer') === 'draft [API key removed]', JSON.stringify(await value('#composer')));
  });

  await check('"as it is" pastes the key, and sending it then isn\u2019t asked again', async () => {
    await page.fill('#composer', '');
    await paste('#composer', 'use ' + KEY);
    await dialog().waitFor();
    await choose('Add it as it is');
    expect(await value('#composer') === 'use ' + KEY, 'got ' + JSON.stringify(await value('#composer')));
    await page.locator('#composer').press('Enter');
    await settle();
    expect(await dialog().count() === 0, 'asked again');
    expect((await sent()).pop() === 'use ' + KEY, 'not sent: ' + JSON.stringify(await sent()));
  });

  await check('a typed card number pauses on Enter; "hide them and send" sends the stand-in', async () => {
    await typeIn('#composer', 'pay with 4532 0151 1283 0366 please');
    await page.locator('#composer').press('Enter');
    await dialog().waitFor();
    expect(/a card number/.test(await dialog().innerText()), await dialog().innerText());
    await choose('Hide them and send');
    await settle();
    expect((await sent()).pop() === 'pay with [card ending 0366] please', JSON.stringify(await sent()));
  });

  await check('an Aadhaar number typed by hand after "my Aadhaar is" pauses on Enter, even with a wrong check digit', async () => {
    await typeIn('#composer', 'my Aadhaar is 435645674567');
    await page.locator('#composer').press('Enter');
    await dialog().waitFor();
    const text = await dialog().innerText();
    expect(/an Aadhaar number/.test(text) && /mistyped/.test(text), text);
    await choose('Hide them and send');
    await settle();
    expect((await sent()).pop() === 'my Aadhaar is XXXX XXXX 4567', JSON.stringify(await sent()));
  });

  await check('the send button pauses too; "go back" keeps the message', async () => {
    await typeIn('#composer', 'PAN ABCPE1234F');
    await page.click('#send');
    await dialog().waitFor();
    const before = (await sent()).length;
    await choose('Go back');
    expect(await value('#composer') === 'PAN ABCPE1234F', 'message changed');
    expect((await sent()).length === before, 'it was sent');
  });

  await check('the send button with "send as it is" sends it', async () => {
    await page.click('#send');
    await dialog().waitFor();
    await choose('Send as it is');
    await settle();
    expect((await sent()).pop() === 'PAN ABCPE1234F', JSON.stringify(await sent()));
  });

  await check('a submit button elsewhere on the page doesn\u2019t count as sending the message', async () => {
    await typeIn('#composer', 'PAN ABCPH2468L, not sent yet');      // values not approved earlier on this page
    await page.click('#save');
    await settle();
    expect(await dialog().count() === 0, 'paused for the settings form');
    expect(await page.locator('#saves').innerText() === '1', 'the form wasn\u2019t saved');
    await page.locator('#composer').fill('');
  });

  await check('a general "Submit" button right next to a box counts as sending it', async () => {
    await typeIn('#side', 'PAN ABCPG4321K');
    await page.click('#side-send');
    await dialog().waitFor();
    await choose('Hide them and send');
    await settle();
    expect((await page.locator('#side-sent li').allInnerTexts()).pop() === 'PAN [PAN removed]', JSON.stringify(await page.locator('#side-sent li').allInnerTexts()));
    await typeIn('#composer', 'PAN ABCPH2468L');
    await page.click('#save');                                           // …and the same value next to the real send button still pauses
    await settle();
    expect(await dialog().count() === 0, 'the settings form paused');
    await page.click('#send');
    await dialog().waitFor();
    await choose('Go back');
    await page.locator('#composer').fill('');
  });

  await check('the pause box answers to the keyboard (Tab, Enter)', async () => {
    await typeIn('#composer', 'DB_PASSWORD=Marigold@2024');
    await page.locator('#composer').press('Enter');
    await dialog().waitFor();
    await page.keyboard.press('Tab');                 // from "Hide them and send" to "Send as it is"
    await page.keyboard.press('Enter');
    await dialog().waitFor({ state: 'detached' });
    await settle();
    expect((await sent()).pop() === 'DB_PASSWORD=Marigold@2024', JSON.stringify(await sent()));
  });

  await check('a page can\u2019t answer the pause box with made-up key presses', async () => {
    await typeIn('#composer', 'PAN ABCPF5678G');
    await page.locator('#composer').press('Enter');
    await dialog().waitFor();
    await page.evaluate(() => {
      const host = document.querySelector('countersign-ui');
      for (const key of ['Tab', 'Enter']) host.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, composed: true }));
    });
    await settle();
    expect(await dialog().count() === 1, 'the page closed it');
    await choose('Go back');
  });

  await check('"Check this" on selected text writes a request to check it', async () => {
    await page.locator('#composer').fill('');
    await page.locator('#fact').click({ clickCount: 3 });
    const chip = page.locator('countersign-ui').getByRole('button', { name: 'Check this' });
    await chip.waitFor();
    await chip.click();
    await settle();
    const v = await value('#composer');
    expect(v.startsWith('Check this part of your answer: "The Eiffel Tower is about 330 metres tall'), JSON.stringify(v));
    expect((await sent()).every((s) => !s.startsWith('Check this')), 'it sent the request by itself');
  });

  await check('the keyboard shortcut path (background to page) asks about the whole answer', async () => {
    await page.locator('#composer').fill('');
    await worker.evaluate(async () => {
      for (const t of await chrome.tabs.query({})) chrome.tabs.sendMessage(t.id, { type: 'check-this' }).catch(() => {});
    });
    await settle();
    expect((await value('#composer')).startsWith('Check your last answer.'), JSON.stringify(await value('#composer')));
  });

  await check('a paste that carries only formatted text is checked too', async () => {
    await page.fill('#composer', '');
    await page.locator('#composer').focus();
    await page.evaluate((k) => {
      const dt = new DataTransfer();
      dt.setData('text/html', '<p>key: <b>' + k + '</b></p>');
      document.getElementById('composer').dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    }, KEY3);
    await dialog().waitFor();
    await choose('Add it with them hidden');
    expect(await value('#composer') === 'key: [API key removed]', JSON.stringify(await value('#composer')));
  });

  await check('a second paste while one is waiting is held back, and says so', async () => {
    await page.fill('#composer', '');
    await paste('#composer', KEY4);
    await dialog().waitFor();
    await page.evaluate((k) => {
      const dt = new DataTransfer();
      dt.setData('text/plain', 'again ' + k);
      document.getElementById('composer').dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    }, KEY3);
    const note = page.locator('countersign-ui').getByRole('status').filter({ hasText: 'still checking' });
    await note.waitFor();
    expect(/still checking/.test(await note.innerText()), await note.innerText());
    expect(await dialog().count() === 1, 'a second pause box opened');
    await choose('Cancel');
    expect(await value('#composer') === '', JSON.stringify(await value('#composer')));
  });

  await check('turning paste checks off lets a key through', async () => {
    await setSettings({ paste: false });
    await page.fill('#composer', '');
    await paste('#composer', KEY2);
    await settle();
    expect(await dialog().count() === 0, 'it still paused');
    expect(await value('#composer') === KEY2, JSON.stringify(await value('#composer')));
    await setSettings({ paste: true });
    await page.fill('#composer', '');
  });

  // ── an editor that handles pastes itself ──
  await page.goto(base + '/editor');

  await check('editor: a paste the page handles itself is hidden, then sends clean', async () => {
    await paste('#composer', 'token ' + KEY2 + ' ok');
    await dialog().waitFor();
    await choose('Add it with them hidden');
    await settle();
    expect(await value('#composer') === 'token [GitHub token removed] ok', JSON.stringify(await value('#composer')));
    await page.locator('#composer').press('Enter');
    await settle();
    expect((await sent()).pop() === 'token [GitHub token removed] ok', JSON.stringify(await sent()));
  });

  await check('editor: a typed Aadhaar number is hidden in place before sending', async () => {
    // the right check digit for 4987 1234 567x
    const aad = await page.evaluate(() => {
      const d = [[0,1,2,3,4,5,6,7,8,9],[1,2,3,4,0,6,7,8,9,5],[2,3,4,0,1,7,8,9,5,6],[3,4,0,1,2,8,9,5,6,7],[4,0,1,2,3,9,5,6,7,8],[5,9,8,7,6,0,4,3,2,1],[6,5,9,8,7,1,0,4,3,2],[7,6,5,9,8,2,1,0,4,3],[8,7,6,5,9,3,2,1,0,4],[9,8,7,6,5,4,3,2,1,0]];
      const p = [[0,1,2,3,4,5,6,7,8,9],[1,5,7,6,2,8,3,0,9,4],[5,8,0,3,7,9,6,1,4,2],[8,9,1,6,0,4,3,5,2,7],[9,4,5,3,1,2,6,8,7,0],[4,2,8,6,5,7,3,9,0,1],[2,7,9,3,8,0,6,4,1,5],[7,0,4,6,9,1,3,2,5,8]];
      for (let c = 0; c < 10; c++) { const s = '49871234567' + c; let x = 0; for (let i = 0; i < 12; i++) x = d[x][p[i % 8][+s[11 - i]]]; if (x === 0) return s; }
    });
    await page.locator('#composer').evaluate((el, a) => { el.textContent = 'my Aadhaar is ' + a.slice(0, 4) + ' ' + a.slice(4, 8) + ' ' + a.slice(8); }, aad);
    await page.locator('#composer').click();
    await page.keyboard.press('End');
    await page.keyboard.press('Enter');
    await dialog().waitFor();
    await choose('Hide them and send');
    await settle();
    expect((await sent()).pop() === 'my Aadhaar is XXXX XXXX ' + aad.slice(8), JSON.stringify(await sent()));
  });

  await check('editor: a key split across styles is still hidden', async () => {
    await page.locator('#composer').evaluate((el, k) => { el.innerHTML = 'key: ' + k.slice(0, 12) + '<b>' + k.slice(12, 20) + '</b>' + k.slice(20); }, KEY);
    await page.locator('#composer').click();
    await page.keyboard.press('End');
    await page.keyboard.press('Enter');
    await dialog().waitFor();
    await choose('Hide them and send');
    await settle();
    const last = (await sent()).pop();
    expect(last === 'key: [API key removed]', JSON.stringify(last));
  });

  await check('editor: text that lands in one go is checked there too', async () => {
    await page.locator('#composer').evaluate((el) => { el.textContent = ''; });
    await page.locator('#composer').click();
    await page.keyboard.insertText('said ' + KEY6);
    await dialog().waitFor();
    expect(!(await value('#composer')).includes(KEY6), 'it went in before the answer');
    await choose('Add it with them hidden');
    await settle();
    expect((await value('#composer')).trim() === 'said [GitHub token removed]', JSON.stringify(await value('#composer')));
    await page.locator('#composer').evaluate((el) => { el.textContent = ''; });
  });

  await check('editor: a pasted .env file is checked; hiding passes a cleaned copy', async () => {
    await page.locator('#composer').click();
    await page.evaluate(() => {
      const dt = new DataTransfer();
      dt.items.add(new File(['DB_PASSWORD=Marigold@2024\nDEBUG=true\n'], '.env', { type: 'text/plain' }));
      document.getElementById('composer').dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
    });
    await dialog().waitFor();
    expect(/\.env: a password \(DB_PASSWORD\)/.test(await dialog().innerText()), await dialog().innerText());
    await choose('Add it with them hidden');
    await settle();
    const names = await page.locator('#files li').allInnerTexts();
    expect(names.pop() === '.env', JSON.stringify(names));
  });

  // ── a form ──
  await page.goto(base + '/form');

  await check('form: Enter in the box pauses; "send as it is" submits the form', async () => {
    await typeIn('#composer', 'GSTIN 27AAPFU0939F1ZV');
    await page.locator('#composer').press('Enter');
    await dialog().waitFor();
    await choose('Send as it is');
    await settle();
    expect((await sent()).pop() === 'GSTIN 27AAPFU0939F1ZV', JSON.stringify(await sent()));
  });

  await check('form: the submit button pauses; hiding submits the stand-in', async () => {
    await typeIn('#composer', 'Voter ID: ABC1234567');
    await page.click('#send');
    await dialog().waitFor();
    await choose('Hide them and send');
    await settle();
    expect((await sent()).pop() === 'Voter ID: [voter ID removed]', JSON.stringify(await sent()));
  });

  // ── file picker and drop zone ──
  await page.goto(base + '/upload');
  const envFile = { name: '.env', mimeType: 'text/plain', buffer: Buffer.from('DB_PASSWORD=Marigold@2024\nDEBUG=true\n') };

  await check('upload: a clean text file goes straight through', async () => {
    await page.setInputFiles('#picker', { name: 'notes.txt', mimeType: 'text/plain', buffer: Buffer.from('just notes') });
    await page.locator('#got').filter({ hasText: 'notes.txt' }).waitFor({ timeout: 3000 });
    expect(await dialog().count() === 0, 'paused');
  });

  await check('upload: a .env file pauses; hiding uploads a cleaned copy', async () => {
    await page.setInputFiles('#picker', envFile);
    await dialog().waitFor();
    expect(/This file has something that looks private/.test(await dialog().innerText()), await dialog().innerText());
    await choose('Upload with them hidden');
    await page.locator('#got').filter({ hasText: '[removed]' }).waitFor({ timeout: 3000 });
    expect(await page.locator('#got').innerText() === '.env:DB_PASSWORD=[removed]\nDEBUG=true\n|', JSON.stringify(await page.locator('#got').innerText()));
  });

  await check('upload: "don\u2019t upload" leaves the page without the file', async () => {
    await page.evaluate(() => { document.getElementById('got').textContent = ''; document.getElementById('inputs').textContent = ''; });
    await page.setInputFiles('#picker', envFile);
    await dialog().waitFor();
    await choose('Don\u2019t upload');
    await settle();
    expect(await page.locator('#got').innerText() === '', 'the page got it');
    expect(await page.locator('#inputs').innerText() === '', 'the page saw an input event');
    expect(await page.locator('#picker').evaluate((el) => el.files.length) === 0, 'the picker still holds it');
  });

  await check('upload: a key file it can\u2019t read is left out when hiding', async () => {
    await page.setInputFiles('#picker', [{ name: 'cert.p12', mimeType: 'application/x-pkcs12', buffer: Buffer.from([0, 1, 2, 3]) },
      { name: 'readme.txt', mimeType: 'text/plain', buffer: Buffer.from('hello') }]);
    await dialog().waitFor();
    expect(/cert\.p12: a file that usually holds keys/.test(await dialog().innerText()), await dialog().innerText());
    await choose('Upload with them hidden');
    await page.locator('#got').filter({ hasText: 'readme.txt' }).waitFor({ timeout: 3000 });
    expect(await page.locator('#got').innerText() === 'readme.txt:hello|', JSON.stringify(await page.locator('#got').innerText()));
  });

  await check('drop: a dropped .env file pauses; hiding drops a cleaned copy', async () => {
    await page.evaluate(() => {
      const dt = new DataTransfer();
      dt.items.add(new File(['API_KEY=Zx81pqLm77\n'], 'settings.env', { type: 'text/plain' }));
      document.getElementById('zone').dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }));
    });
    await dialog().waitFor();
    await choose('Add it with them hidden');
    await page.locator('#dropped').filter({ hasText: 'settings.env' }).waitFor({ timeout: 3000 });
    expect(await page.locator('#dropped').innerText() === 'settings.env:API_KEY=[removed]\n|', JSON.stringify(await page.locator('#dropped').innerText()));
  });

  // ── the record, the settings page and the popup ──
  // ── a message box inside a web component ──
  await page.goto(base + '/component');

  await check('a message box inside a web component is checked: paste, Enter and its send button', async () => {
    await paste('#inner', 'key ' + KEY7);
    await dialog().waitFor();
    await choose('Add it with them hidden');
    expect(await value('#inner') === 'key [API key removed]', JSON.stringify(await value('#inner')));
    await page.locator('#inner').press('Enter');
    await settle();
    expect((await sent()).pop() === 'key [API key removed]', JSON.stringify(await sent()));
    await typeIn('#inner', 'PAN ABCPJ9753K');
    await page.click('#go');
    await dialog().waitFor();
    await choose('Hide them and send');
    await settle();
    expect((await sent()).pop() === 'PAN [PAN removed]', JSON.stringify(await sent()));
  });

  // ── a page that fights the extension ──
  await page.goto(base + '/hostile');

  await check('a page that keeps taking the box out and hiding it can\u2019t: the box stays, and the mouse answers it', async () => {
    await paste('#composer', 'key ' + KEY);
    await dialog().waitFor();
    await page.waitForTimeout(400);                           // several rounds of the page removing it
    expect(await dialog().isVisible(), 'the box was hidden');
    await choose('Add it with them hidden');                 // a real click: the page made it inert
    expect(await value('#composer') === 'key [API key removed]', JSON.stringify(await value('#composer')));
  });

  await check('a page that reads the file picker on its own gets nothing until the person answers', async () => {
    await page.setInputFiles('#picker', envFile);
    await dialog().waitFor();
    await page.waitForTimeout(300);
    expect(await page.locator('#seen').innerText() === '', 'the page read it while asking: ' + await page.locator('#seen').innerText());
    await choose('Don\u2019t upload');
    await page.waitForTimeout(200);
    expect(await page.locator('#seen').innerText() === '', 'the page read it after "don\u2019t upload"');
    await page.setInputFiles('#picker', envFile);
    await dialog().waitFor();
    await choose('Upload as it is');
    await page.locator('#seen').filter({ hasText: '.env' }).waitFor({ timeout: 3000 });
  });

  await check('a page whose own watcher keeps taking the box out doesn\u2019t hang, and the keyboard still answers', async () => {
    await page.goto(base + '/watcher');
    await paste('#composer', 'key ' + KEY);
    await page.waitForTimeout(500);
    const t1 = await page.locator('#ticks').innerText();
    await page.waitForTimeout(300);
    const t2 = await page.locator('#ticks').innerText();
    expect(Number(t2) > Number(t1), 'the page stopped running: ' + t1 + ' then ' + t2);
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
    expect(await value('#composer') === '', 'cancel added it: ' + JSON.stringify(await value('#composer')));
  });

  await check('a text file too big to read is named, not passed on unseen', async () => {
    await page.goto(base + '/upload');
    await page.evaluate(() => {
      const big = new File([new Uint8Array(51 * 1024 * 1024).fill(97)], 'huge.log', { type: 'text/plain' });
      const dt = new DataTransfer(); dt.items.add(big);
      const picker = document.getElementById('picker');
      picker.files = dt.files;
      picker.dispatchEvent(new Event('input', { bubbles: true })); picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await page.locator('countersign-ui').locator('.toast').filter({ hasText: 'didn\u2019t check 1 file' }).waitFor({ timeout: 5000 });
  });

  await check('the record holds what was found and chosen, never the text', async () => {
    const p = await options();
    const state = await p.evaluate(async () => (await chrome.storage.local.get('cs_record')).cs_record);
    await p.close();
    const all = JSON.stringify(state);
    expect(state && state.receipts.length > 10, 'only ' + (state && state.receipts.length) + ' receipts');
    for (const secret of [KEY, KEY2, 'Marigold@2024', 'ABCPE1234F', '4532 0151', 'Zx81pqLm77', 'ABC1234567']) expect(!all.includes(secret), 'the record holds ' + secret);
    const types = state.receipts.map((r) => r.type);
    expect(types[0] === 'session', 'first: ' + types[0]);
    for (let i = 0; i + 1 < state.receipts.length; i++) {
      const r = state.receipts[i], next = state.receipts[i + 1];
      if (r.type === 'session') expect(Date.parse(r.ts) <= Date.parse(next.ts), 'session ' + r.ts + ' starts after ' + next.type + ' ' + next.ts);
    }
    expect(!all.includes('435645674567'), 'the record holds the typed Aadhaar number');
    expect(types.includes('gate') && types.includes('action') && types.includes('declined'), types.join(','));
    const gate = state.receipts.find((r) => r.type === 'gate');
    expect(gate.host === '127.0.0.1' && gate.decision === 'ask' && /an API key/.test(gate.what), JSON.stringify(gate));
  });

  await check('the exported record passes countersign.py verify, and an edit to it fails', async () => {
    const p = await options();
    const bundle = await p.evaluate(async () => CountersignRecord.bundle((await chrome.storage.local.get('cs_record')).cs_record, chrome.runtime.getManifest().version));
    await p.close();
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'countersign-bundle-'));
    const file = path.join(dir, 'bundle.json');
    fs.writeFileSync(file, JSON.stringify(bundle, null, 1));
    const python = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
    const env = Object.assign({}, process.env, { COUNTERSIGN_HOME: path.join(dir, 'home'), PYTHONIOENCODING: 'utf-8' });
    const good = spawnSync(python, [path.join(REPO, 'bin', 'countersign.py'), 'verify', file], { encoding: 'utf8', env });
    expect(good.status === 0 && /Bundle intact/.test(good.stdout), 'verify: ' + good.status + ' ' + good.stdout + good.stderr);
    bundle.receipts[2].what = 'nothing';
    fs.writeFileSync(file, JSON.stringify(bundle, null, 1));
    const bad = spawnSync(python, [path.join(REPO, 'bin', 'countersign.py'), 'verify', file], { encoding: 'utf8', env });
    expect(bad.status !== 0 && /doesn't match its fingerprint/.test(bad.stdout), 'edited bundle: ' + bad.status + ' ' + bad.stdout);
    fs.rmSync(dir, { recursive: true, force: true });
  });

  await check('the settings page: "Try it", the record table and the record check', async () => {
    const p = await options();
    await p.locator('#try').fill('PAN ABCPE1234F and ' + KEY);
    expect(/an API key/.test(await p.locator('#try-out').innerText()) && /a PAN/.test(await p.locator('#try-out').innerText()), await p.locator('#try-out').innerText());
    await p.locator('#rows tr').first().waitFor();
    expect((await p.locator('#rows tr').count()) > 5, 'record table is short');
    await p.click('#verify');
    expect(/Record intact/.test(await p.locator('#record-status').innerText()), await p.locator('#record-status').innerText());
    const kindBoxes = await p.locator('#kinds input').count();
    expect(kindBoxes === 8, kindBoxes + ' kind switches');
    await p.close();
  });

  await check('recording which assistants are used is off until turned on', async () => {
    const count = async () => { const p = await options(); const n = await p.evaluate(async () => (await chrome.storage.local.get('cs_record')).cs_record.receipts.filter((r) => r.type === 'turn').length); await p.close(); return n; };
    await page.goto(base + '/textarea');
    const before = await count();
    await typeIn('#composer', 'what is the capital of India?');
    await page.locator('#composer').press('Enter');
    await settle();
    expect(await count() === before, 'recorded while off');
    await setSettings({ recordUse: true });
    await typeIn('#composer', 'and of Maharashtra?');
    await page.locator('#composer').press('Enter');
    await page.waitForTimeout(400);
    expect(await count() === before + 1, 'not recorded when on');
    await setSettings({ recordUse: false });
  });

  await check('the popup opens and shows the counts', async () => {
    const p = await context.newPage();
    await p.goto('chrome-extension://' + extId + '/popup.html');
    await p.waitForTimeout(400);
    expect(Number(await p.locator('#n-paused').innerText()) > 5, 'paused count ' + await p.locator('#n-paused').innerText());
    expect(/doesn\u2019t check this page/.test(await p.locator('#status').innerText()), await p.locator('#status').innerText());
    await p.close();
  });

  await check('clearing the record empties it', async () => {
    const p = await options();
    p.on('dialog', (d) => d.accept());
    await p.click('#clear');
    await p.locator('#record-status').filter({ hasText: 'cleared' }).waitFor();
    const n = await p.evaluate(async () => (await chrome.storage.local.get('cs_record')).cs_record.receipts.length);
    expect(n === 0, n + ' receipts left');
    await p.close();
  });

  await check('no script errors on the test pages', async () => { expect(!pageErrors.length, pageErrors.join('\n')); });
  await context.close();
  server.close();
  fs.rmSync(profile, { recursive: true, force: true });
  fs.rmSync(ext, { recursive: true, force: true });
  console.log('\n' + passed + ' passed, ' + failed + ' failed');
  process.exit(failed ? 1 : 0);
})().catch((err) => { console.error(err); process.exit(2); });
