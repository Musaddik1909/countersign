// node --test browser/tests
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const D = require('../src/detect.js');

// Valid-looking values are built here, never written out whole, so this file holds no real-looking secret
function withVerhoeff(base) { for (let c = 0; c < 10; c++) if (D.verhoeff(base + c)) return base + c; }
function withLuhn(base) { for (let c = 0; c < 10; c++) if (D.luhn(base + c)) return base + c; }
function withGstCheck(base) { for (const c of '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ') if (D.gstinValid(base + c)) return base + c; }
const rnd = (n, chars) => { let s = ''; let x = 7; for (let i = 0; i < n; i++) { x = (x * 48271) % 2147483647; s += chars[x % chars.length]; } return s; };
const ALNUM = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';

const AADHAAR = withVerhoeff('49871234567');
const CARD = withLuhn('453201511283036');
const GSTIN = withGstCheck('27AAPFU0939F1Z');

const kinds = (text, opts) => D.scan(text, opts).findings.map((f) => f.what);
const one = (text) => { const f = D.scan(text).findings; assert.equal(f.length, 1, JSON.stringify(f.map((x) => x.what))); return f[0]; };

test('checksums', () => {
  assert.equal(D.verhoeff(AADHAAR), true);
  assert.equal(D.verhoeff(AADHAAR.slice(0, 11) + ((Number(AADHAAR[11]) + 1) % 10)), false);
  assert.equal(D.luhn('4111111111111111'), true);
  assert.equal(D.luhn('4111111111111112'), false);
  assert.equal(D.gstinValid('27AAPFU0939F1ZV'), true);     // the example GSTIN in the GST portal's own help
  assert.equal(D.gstinValid('27AAPFU0939F1ZW'), false);
});

test('keys in a format that gives them away', () => {
  const cases = {
    'a GitHub token': 'ghp_' + rnd(36, ALNUM),
    'a GitLab token': 'glpat-' + rnd(20, ALNUM),
    'an API key (sk-…)': 'sk-proj-' + rnd(40, ALNUM),
    'an AWS access key': 'AKIA' + rnd(16, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'),
    'a Google API key': 'AIza' + rnd(35, ALNUM),
    'a Slack token': 'xoxb-' + rnd(24, '0123456789') + '-' + rnd(24, ALNUM),
    'a live payment key': 'sk_' + 'live_' + rnd(24, ALNUM),
    'a Hugging Face token': 'hf_' + rnd(34, ALNUM),
    'an npm token': 'npm_' + rnd(36, ALNUM),
    'a Telegram bot token': '123456789:AA' + rnd(33, ALNUM),
    'a login token (JWT)': 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.' + rnd(30, ALNUM),
  };
  for (const [what, value] of Object.entries(cases)) {
    const f = one('here it is: ' + value + ' thanks');
    assert.equal(f.what, what, value);
    assert.equal(f.kind, 'keys');
    assert.equal(f.risk, 'secrets');
    assert.ok(!D.redact('x ' + value, D.scan('x ' + value).findings).includes(value));
  }
});

test('examples and stand-ins are not keys', () => {
  for (const text of ['AKIAIOSFODNN7EXAMPLE', 'sk-xxxxxxxxxxxxxxxxxxxxxxxx', 'ghp_XXXXXXXXXXXXXXXXXXXXXXXXXXXX',
    'sk-your-key-here-1234567890', 'OPENAI_API_KEY=<your key>', 'API_KEY=${API_KEY}', 'token: process.env.TOKEN',
    'password = req.body.password', 'PASSWORD=changeme', 'secret: "****"', 'max_tokens=100000', 'TOKEN_URL=https://example.com/token',
    'password: hunter', 'export GITHUB_TOKEN=$(gh auth token)', 'postgres://user:password@localhost/db',
    '-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----']) {
    assert.deepEqual(kinds(text), [], text);
  }
});

test('secret settings: .env, JSON, YAML and code', () => {
  assert.deepEqual(kinds('DB_PASSWORD=Marigold@2024'), ['a password (DB_PASSWORD)']);
  assert.deepEqual(kinds('{"client_secret": "a8f3K9x2Lq"}'), ['a secret (client_secret)']);
  assert.deepEqual(kinds('  apiKey: Zx81pqLm77'), ['a secret (apiKey)']);
  assert.deepEqual(kinds('PASSWORD=123456'), ['a password (PASSWORD)']);
  assert.deepEqual(kinds('passport_no: K1234567'), ['a passport number']);   // "pass" inside another word isn't a password
  assert.deepEqual(kinds('bypass_cache: x9y8z7w6'), []);
  const text = 'DB_USER=app\nDB_PASSWORD=Marigold@2024\nDEBUG=true\n';
  assert.equal(D.redact(text, D.scan(text).findings), 'DB_USER=app\nDB_PASSWORD=[removed]\nDEBUG=true\n');
});

test('private keys are hidden whole', () => {
  const block = '-----BEGIN OPENSSH PRIVATE KEY-----\n' + rnd(70, ALNUM) + '\n' + rnd(70, ALNUM) + '\n-----END OPENSSH PRIVATE KEY-----';
  const text = 'my key:\n' + block + '\nthanks';
  const f = one(text);
  assert.equal(f.what, 'a private key');
  assert.equal(D.redact(text, [f]), 'my key:\n[private key removed]\nthanks');
});

test('only the password of a web address is hidden', () => {
  const text = 'DATABASE_URL=postgres://admin:S3cret!x9@db.internal:5432/app';
  const f = one(text);
  assert.equal(f.what, 'a web address with a password in it');
  assert.equal(D.redact(text, [f]), 'DATABASE_URL=postgres://admin:[removed]@db.internal:5432/app');
});

test('Aadhaar numbers', () => {
  const spaced = AADHAAR.slice(0, 4) + ' ' + AADHAAR.slice(4, 8) + ' ' + AADHAAR.slice(8);
  assert.deepEqual(kinds('ID ' + spaced), ['an Aadhaar number']);
  assert.deepEqual(kinds('ID ' + spaced.replace(/ /g, '-')), ['an Aadhaar number']);
  assert.equal(D.redact(spaced, D.scan(spaced).findings), 'XXXX XXXX ' + AADHAAR.slice(8));
  assert.deepEqual(kinds('order ' + AADHAAR), []);                                  // twelve digits on their own
  assert.deepEqual(kinds('Aadhaar no: ' + AADHAAR), ['an Aadhaar number']);         // …unless the text is about Aadhaar
  assert.deepEqual(kinds('name,aadhaar\nRam,' + AADHAAR), ['an Aadhaar number']);
  const bad = AADHAAR.slice(0, 11) + ((Number(AADHAAR[11]) + 1) % 10);
  const badSpaced = bad.slice(0, 4) + ' ' + bad.slice(4, 8) + ' ' + bad.slice(8);
  assert.deepEqual(kinds('ID ' + badSpaced), []);                                    // fails the check digit, no label
  const mistyped = D.scan('my Aadhaar is ' + badSpaced).findings;                    // given as an Aadhaar number: asked anyway
  assert.deepEqual(mistyped.map((f) => f.what), ['an Aadhaar number']);
  assert.match(mistyped[0].hint, /mistyped/);
  // a number typed by hand after the label, in the spellings people use
  for (const t of ['my Aadhaar is 435645674567', 'my aadhar is 435645674567', 'adhar no 4356 4567 4567', 'Adhaar: 435645674567',
    'AADHAAR CARD NO. 4356 4567 4567', 'मेरा आधार 435645674567', 'माझा आधार क्रमांक 435645674567', 'UID 435645674567']) {
    assert.deepEqual(kinds(t), ['an Aadhaar number'], t);
  }
  assert.deepEqual(kinds('Adarsh 435645674567'), []);                                // a name, not the label
  assert.deepEqual(kinds('radar 435645674567'), []);
  assert.deepEqual(kinds('Aadhaar 1234 5678 9012'), []);                             // the usual made-up example
  assert.deepEqual(kinds('Aadhaar format: 0000 0000 0000'), []);
  assert.deepEqual(kinds('ID 1' + AADHAAR.slice(1, 4) + ' ' + AADHAAR.slice(4, 8) + ' ' + AADHAAR.slice(8)), []); // can't start with 0 or 1
  const vid = withVerhoeff('912345678901234');
  assert.deepEqual(kinds('VID: ' + vid), ['an Aadhaar Virtual ID']);
});

test('the words that mark an ID come from the knowledge file', () => {
  const K = require('../src/keys.js');
  for (const name of ['aadhaar', 'virtual_id', 'card', 'passport', 'voter_id', 'driving_license', 'bank_account', 'number_words']) {
    assert.ok(Array.isArray(K.idLabels[name]) && K.idLabels[name].length, name + ' is missing');
  }
  assert.ok(Number.isInteger(K.idLabels.near) && K.idLabels.near > 0);
  // Load the detector the way the browser does, with changed words: a new word counts, a removed list asks nothing
  const vm = require('node:vm');
  const src = require('node:fs').readFileSync(require('node:path').join(__dirname, '..', 'src', 'detect.js'), 'utf8');
  const load = (labels) => {
    const ctx = { CountersignKeys: { keyFormats: K.keyFormats, idLabels: labels } };
    vm.createContext(ctx);
    vm.runInContext(src, ctx);
    const detect = ctx.CountersignDetect;
    return (text) => Array.from(detect.scan(text).findings, (f) => f.what);     // arrays from this test's own realm
  };
  const added = load(Object.assign({}, K.idLabels, { aadhaar: K.idLabels.aadhaar.concat(['pehchaan']) }));
  assert.deepEqual(added('pehchaan 435645674567'), ['an Aadhaar number']);
  assert.deepEqual(D.scan('pehchaan 435645674567').findings, []);
  const without = Object.assign({}, K.idLabels);
  delete without.passport;
  assert.deepEqual(load(without)('Passport No. K1234567'), []);
  assert.deepEqual(load(Object.assign({}, K.idLabels, { near: 3 }))('my Aadhaar is 435645674567'), []);   // too far away
  assert.deepEqual(load(K.idLabels)('my Aadhaar is 435645674567'), ['an Aadhaar number']);
});

test('PAN and GSTIN', () => {
  assert.deepEqual(kinds('PAN ABCPE1234F'), ['a PAN']);
  assert.deepEqual(kinds('ABCDE1234F'), []);              // the usual example: D isn't a holder type
  assert.deepEqual(kinds('AAAAA1234A'), []);
  assert.deepEqual(kinds('GSTIN: ' + GSTIN), ['a GSTIN']); // and not also the PAN inside it
  assert.deepEqual(kinds('GSTIN: 27AAPFU0939F1ZW'), []);   // wrong check character
  assert.deepEqual(kinds('GSTIN: 45AAPFU0939F1ZV'), []);   // no state 45
  assert.deepEqual(kinds('GSTIN: ' + GSTIN, { kinds: { gstin: false } }), []);
});

test('card numbers', () => {
  assert.deepEqual(kinds('card ' + CARD), ['a card number']);
  assert.deepEqual(kinds('card ' + CARD.replace(/(\d{4})(?=\d)/g, '$1 ')), ['a card number']);
  assert.deepEqual(kinds('card ' + CARD.replace(/(\d{4})(?=\d)/g, '$1-')), ['a card number']);
  assert.equal(D.scan(CARD).findings[0].replace, '[card ending ' + CARD.slice(-4) + ']');
  assert.deepEqual(kinds('test card 4242 4242 4242 4242'), []);
  const badCard = CARD.slice(0, 15) + ((Number(CARD[15]) + 1) % 10);
  assert.deepEqual(kinds('order ' + badCard), []);                                                     // fails Luhn, no label
  assert.deepEqual(kinds('my card is ' + badCard), ['a card number']);                                 // given as a card: asked anyway
  assert.match(D.scan('my card is ' + badCard).findings[0].hint, /mistyped/);
  assert.deepEqual(kinds('id ' + CARD + '1234'), []);                                                   // part of a longer number
  assert.deepEqual(kinds('1234 ' + CARD.replace(/(\d{4})(?=\d)/g, '$1 ')), []);                        // …even with spaces
  assert.deepEqual(kinds('card ' + CARD.slice(0, 4) + ' ' + CARD.slice(4, 9) + ' ' + CARD.slice(9)), []); // not grouped like a card
});

test('labelled IDs and bank accounts', () => {
  assert.deepEqual(kinds('DL no MH12 2015 1234567'), ['a driving license number']);     // written with spaces
  assert.deepEqual(kinds('Passport No. K1234567'), ['a passport number']);
  assert.deepEqual(kinds('K1234567'), []);
  assert.deepEqual(kinds('Voter ID: ABC1234567'), ['a voter ID number']);
  assert.deepEqual(kinds('Driving license no MH14 20110062821'), ['a driving license number']);
  assert.deepEqual(kinds('A/c No: 123456789012, IFSC SBIN0001234'), ['a bank account number']);
  assert.deepEqual(kinds('invoice 123456789012'), []);
});

test('lists of contacts, not one address', () => {
  assert.deepEqual(kinds('write to me at asha@example.in or call 98765 43210'), []);
  const list = ['a1@x.in', 'b2@x.in', 'c3@x.in', 'd4@x.in', 'e5@x.in', 'a1@x.in'].join(', ');
  const found = D.scan(list).findings;
  assert.equal(found.length, 6);
  assert.equal(D.redact(list, found), '[email 1], [email 2], [email 3], [email 4], [email 5], [email 1]');
  assert.deepEqual(D.summarize(found).map(D.describe), ['6 email addresses']);
  const phones = '9876543210\n+91 98765 43211\n09876543212\n98765-43213\n919876543214';
  assert.equal(D.scan(phones).findings.length, 5);
});

test('summaries in plain words', () => {
  const text = 'ghp_' + rnd(36, ALNUM) + ' ghp_' + rnd(37, ALNUM) + ' PAN ABCPE1234F';
  assert.deepEqual(D.summarize(D.scan(text).findings).map(D.describe), ['2 GitHub tokens', 'a PAN']);
  assert.equal(D.describe({ what: 'a web address with a password in it', count: 2 }), '2 web addresses with a password in them');
  assert.equal(D.describe({ what: 'an email address', count: 3 }), '3 email addresses');
});

test('approved values are not asked about again', () => {
  const text = 'PAN ABCPE1234F';
  const first = D.scan(text).findings;
  const approved = new Set(first.map(D.fingerprint));
  const again = D.scan(text + ' and ABCPF5678G', { approved });
  assert.deepEqual(again.findings.map((f) => f.value), ['ABCPF5678G']);
  assert.equal(again.approved, 1);
});

test('turned-off kinds are skipped', () => {
  const text = 'PAN ABCPE1234F, card ' + CARD;
  assert.deepEqual(kinds(text, { kinds: { pan: false } }), ['a card number']);
  assert.deepEqual(kinds(text, { kinds: { pan: false, card: false } }), []);
});

test('hidden text is clean when checked again', () => {
  const text = ['OPENAI_API_KEY=sk-proj-' + rnd(40, ALNUM), 'Aadhaar ' + AADHAAR, 'card ' + CARD, 'GSTIN ' + GSTIN,
    'postgres://admin:S3cret!x9@db/app', 'Authorization: Bearer ' + rnd(30, ALNUM) + '9'].join('\n');
  const found = D.scan(text).findings;
  assert.equal(found.length, 6);
  assert.deepEqual(D.scan(D.redact(text, found)).findings, []);
});

test('text past what is checked is named, never let through unseen', () => {
  const key = 'sk-proj-' + rnd(40, ALNUM);
  const long = 'a '.repeat(3e6) + key;                       // 6 million characters: all of it is checked
  assert.deepEqual(D.scan(long).findings.map((f) => f.what), ['an API key (sk-\u2026)']);
  const huge = 'a '.repeat(6e6) + 'tail ' + key;             // past 10 million characters
  const found = D.scan(huge).findings;
  assert.deepEqual(found.map((f) => f.kind), ['unchecked']);
  assert.match(found[0].hint, /weren\u2019t checked/);
  assert.equal(D.redact(huge, found).length, 10000000);      // hiding leaves the unchecked part out
  const approved = new Set([D.fingerprint(found[0])]);
  assert.deepEqual(D.scan(huge, { approved }).findings, []);
  const other = 'a '.repeat(6e6) + 'tail ' + key.slice(0, -1) + (key.endsWith('Z') ? 'Y' : 'Z');   // as long, a different end
  assert.equal(other.length, huge.length);
  assert.deepEqual(D.scan(other, { approved }).findings.map((f) => f.kind), ['unchecked']);
});

test('numbers with the spaces copied text carries', () => {
  for (const sep of ['\u00a0', '\u202f', '\u2009', '\u2007']) {
    assert.deepEqual(kinds('ID ' + AADHAAR.slice(0, 4) + sep + AADHAAR.slice(4, 8) + sep + AADHAAR.slice(8)), ['an Aadhaar number'], JSON.stringify(sep));
    assert.deepEqual(kinds('card ' + CARD.replace(/(\d{4})(?=\d)/g, '$1' + sep)), ['a card number'], JSON.stringify(sep));
  }
  const text = 'Aadhaar 3864\u00a02097\u00a05319';
  assert.equal(D.redact(text, D.scan(text).findings), 'Aadhaar XXXX XXXX 5319');
  assert.deepEqual(kinds('ID ' + AADHAAR.slice(0, 4) + '\u00a0' + AADHAAR.slice(4, 8) + ' ' + AADHAAR.slice(8) + '7'), []);   // part of a longer number
});

test('long and hostile text stays quick', () => {
  const blob = rnd(400000, ALNUM + '_.-');
  const digits = '1'.repeat(200000) + ' ' + '9'.repeat(200000);
  const names = ('a'.repeat(59) + '=').repeat(4000);
  for (const text of [blob, digits, names, ('x@y.' + 'a'.repeat(30) + ' ').repeat(20000)]) {
    const t0 = Date.now();
    D.scan(text);
    assert.ok(Date.now() - t0 < 3000, 'took ' + (Date.now() - t0) + ' ms');
  }
});

test('which files are worth reading', () => {
  const info = (name, type, size) => { const i = D.fileInfo(name, type, size); return [i.secretName, i.readable, i.tooBig]; };
  assert.deepEqual(info('.env', '', 200), [true, true, false]);
  assert.deepEqual(info('.env.example', '', 200), [false, false, false]);
  assert.deepEqual(info('config/.env.production', '', 200), [true, true, false]);
  assert.deepEqual(info('id_ed25519', '', 400), [true, true, false]);
  assert.deepEqual(info('cert.p12', 'application/x-pkcs12', 4000), [true, false, false]);
  assert.deepEqual(info('notes.txt', 'text/plain', 1000), [false, true, false]);
  assert.deepEqual(info('photo.jpg', 'image/jpeg', 1000), [false, false, false]);
  assert.deepEqual(info('big.csv', 'text/csv', 6 * 1024 * 1024), [false, true, false]);     // a 6 MB file is read
  assert.deepEqual(info('huge.csv', 'text/csv', 60 * 1024 * 1024), [false, false, true]);   // too big: named, not passed unseen
});
