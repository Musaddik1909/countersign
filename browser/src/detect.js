// Countersign for chat assistants: finds keys, passwords and personal data in text, on this computer.
// Nothing here talks to the network. A finding keeps the matched value only so the page can hide it; the
// value is never stored or sent anywhere.
(function (root, factory) {
  'use strict';
  const node = typeof module === 'object' && module.exports;
  const api = factory(node ? require('./keys.js') : root.CountersignKeys);
  if (node) module.exports = api;
  else root.CountersignDetect = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function (KNOWN) {
  'use strict';

  // What the person can turn on and off. `risk` uses the Agent Receipt categories (spec/README.md).
  const KINDS = {
    keys: { label: 'Keys, tokens and passwords', risk: 'secrets' },
    card: { label: 'Card numbers', risk: 'secrets' },
    aadhaar: { label: 'Aadhaar numbers and Virtual IDs', risk: 'publish' },
    pan: { label: 'PAN numbers', risk: 'publish' },
    gstin: { label: 'GSTINs (business tax numbers)', risk: 'publish' },
    bank: { label: 'Bank account numbers', risk: 'publish' },
    ids: { label: 'Passport, voter ID and driving license numbers', risk: 'publish' },
    contacts: { label: 'Lists of email addresses or phone numbers', risk: 'publish' },
  };

  const LIST_SIZE = 5;            // this many different email addresses (or phone numbers) make a list worth asking about
  // What marks a number as an ID ("my Aadhaar is …") and how far before it the word may be: from the knowledge
  // file (bin/countersign_knowledge.json, id_labels), made into keys.js by browser/tools/build_keys.py. That build
  // refuses a missing or empty list; if one were missing anyway, numbers needing that word are not asked about.
  const LABELS = (KNOWN && KNOWN.idLabels) || {};
  const NEAR = Number.isInteger(LABELS.near) ? LABELS.near : 0;
  function words(name) {
    const list = Array.isArray(LABELS[name]) ? LABELS[name].filter(function (w) { return typeof w === 'string' && w; }) : [];
    return list.length ? list.map(function (w) { return '(?:' + w + ')'; }).join('|') : '(?!)';
  }
  const MAX_TEXT = 10000000;      // checked in about a second at most; past it, the rest is named, never let through unseen
  // Between the groups of a number: a space, a hyphen, or the no-break and thin spaces that text copied from web
  // pages, PDFs and Word documents often has
  const SEP = '[ \\u00a0\\u2007\\u2009\\u202f-]';

  // ── checksums ───────────────────────────────────────────────────────────────────────────────────

  const VD = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0]];
  const VP = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8]];

  // Aadhaar numbers and Virtual IDs end in a Verhoeff check digit
  function verhoeff(digits) {
    let c = 0;
    const s = String(digits);
    for (let i = 0; i < s.length; i++) c = VD[c][VP[i % 8][s.charCodeAt(s.length - 1 - i) - 48]];
    return c === 0;
  }

  // Card numbers end in a Luhn check digit
  function luhn(digits) {
    let sum = 0;
    const s = String(digits);
    for (let i = 0; i < s.length; i++) {
      let d = s.charCodeAt(s.length - 1 - i) - 48;
      if (i % 2 === 1) { d *= 2; if (d > 9) d -= 9; }
      sum += d;
    }
    return sum % 10 === 0;
  }

  const B36 = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  // A GSTIN's last character is a check character over the first fourteen
  function gstinValid(g) {
    if (!/^[0-9]{2}[A-Z0-9]{13}$/.test(g)) return false;
    let sum = 0;
    for (let i = 0; i < 14; i++) {
      const p = B36.indexOf(g[i]) * (i % 2 === 0 ? 1 : 2);
      sum += Math.floor(p / 36) + (p % 36);
    }
    return B36[(36 - (sum % 36)) % 36] === g[14];
  }

  // ── telling real values from examples ───────────────────────────────────────────────────────────

  const PLACEHOLDER = /example|dummy|sample|placeholder|redacted|removed|changeme|change_me|your[_-]|<[^>]*>|\$\{|\{\{|x{5,}|\*{4,}|•{3,}|\.{3,}|…/i;
  const WORDS_NOT_SECRET = /^(?:true|false|null|none|nil|undefined|string|required|optional|secret|password|passwd|token|empty|default|hidden|masked|test|testing)$/i;

  function distinct(s) { return new Set(String(s)).size; }

  function looksPlaceholder(value, prefixLength) {
    const tail = String(value).slice(prefixLength || 0);
    return PLACEHOLDER.test(value) || distinct(tail) <= 3;
  }

  // A value set for a secret-sounding name: is it a real secret or code, a path or a stand-in? (same idea as
  // _looks_secret in countersign.py)
  function looksSecretValue(value, sort) {
    if (value.length < 6 || value.length > 200) return false;
    if (/^(?:\[|\$|%|<|\{|@|\/|\.\/|~\/)/.test(value) || value.includes('://') || /^[A-Za-z]:[\\/]/.test(value)) return false;
    if (WORDS_NOT_SECRET.test(value) || looksPlaceholder(value)) return false;
    if (/^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?:\(.*\))?$|^[A-Za-z_][\w.]*\(.*\)?$/.test(value)) return false;   // req.body.token, getenv("X")
    if (/^[0-9]+$/.test(value)) return sort === 'password';       // TOKEN_TTL=100000 is a number, PASSWORD=123456 a password
    return /[0-9]|[^A-Za-z]/.test(value);
  }

  // Does a setting's name say it holds a secret? Names are split into words (DB_PASSWORD, clientSecret, APIKey)
  const SECRET_WORDS = new Set(['password', 'passwd', 'pass', 'passphrase', 'passcode', 'pwd', 'pw', 'secret', 'secrets',
    'token', 'apikey', 'credential', 'credentials', 'privatekey', 'secretkey', 'accesskey', 'authkey', 'pin']);
  const SECRET_PAIRS = new Set(['api key', 'access key', 'private key', 'signing key', 'encryption key', 'session key',
    'auth key', 'client secret', 'connection string', 'conn str', 'master key', 'secret key', 'auth token', 'access token',
    'refresh token', 'bearer token', 'app password']);
  const NOT_SECRET_LAST = new Set(['url', 'uri', 'type', 'name', 'id', 'ids', 'file', 'path', 'hint', 'field', 'label',
    'length', 'len', 'count', 'expiry', 'expires', 'ttl', 'endpoint', 'header', 'prefix', 'format', 'policy', 'mode',
    'required', 'enabled', 'limit', 'size', 'usage', 'param', 'placeholder', 'min', 'max', 'regex', 'pattern', 'rule',
    'rules', 'reset', 'confirm', 'strength', 'visible', 'icon', 'input', 'class', 'style', 'error', 'message', 'text',
    'location', 'dir', 'env', 'var', 'title', 'version', 'algorithm', 'algo', 'method', 'scheme', 'kind', 'hash', 'salt']);
  const NOT_SECRET_FIRST = new Set(['max', 'min', 'num', 'total', 'is', 'has', 'show', 'use', 'forgot', 'reset', 'no', 'allow', 'enable']);

  function nameWords(name) {
    return String(name).replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2').replace(/([a-z0-9])([A-Z])/g, '$1 $2')
      .toLowerCase().split(/[^a-z0-9]+/).filter(Boolean);
  }

  function secretName(name) {
    const w = nameWords(name);
    if (!w.length || NOT_SECRET_LAST.has(w[w.length - 1]) || NOT_SECRET_FIRST.has(w[0])) return null;
    let found = w.some(function (x) { return SECRET_WORDS.has(x); });
    for (let i = 0; !found && i + 1 < w.length; i++) found = SECRET_PAIRS.has(w[i] + ' ' + w[i + 1]);
    if (!found) return null;
    return w.some(function (x) { return /^(?:pass(?:word|wd|phrase|code)?|pwd|pw|pin)$/.test(x); }) ? 'password' : 'secret';
  }

  // ── scanning ────────────────────────────────────────────────────────────────────────────────────

  function mask(value, keepStart, keepEnd) {
    const v = String(value);
    if (v.length <= keepStart + keepEnd + 2) return '•'.repeat(Math.min(v.length, 8));
    return v.slice(0, keepStart) + '…' + v.slice(v.length - keepEnd);
  }

  function nearBefore(text, start, re) {
    return re.test(text.slice(Math.max(0, start - NEAR), start));
  }

  const KEY_RULES = ((KNOWN && KNOWN.keyFormats) || []).map(function (f) {
    return { what: f.what, hide: f.hide || 'match', re: new RegExp(f.pattern, 'g' + (f.flags || '')) };
  });

  const AADHAAR_WORD = new RegExp(words('aadhaar'), 'i');
  const VID_WORD = new RegExp(words('virtual_id'), 'i');
  const CARD_WORD = new RegExp(words('card'), 'i');
  const PASSPORT_WORD = new RegExp(words('passport'), 'i');
  const VOTER_WORD = new RegExp(words('voter_id'), 'i');
  const DL_WORD = new RegExp(words('driving_license'), 'i');
  const ACCOUNT = '(?:' + words('bank_account') + ')(?:\\s*(?:' + words('number_words') + '))?\\s*[:.\\-]?\\s*([0-9]{9,18})(?![0-9])';

  const TEST_CARDS = new Set([
    '4242424242424242', '4111111111111111', '4012888888881881', '4000056655665556', '4000000000000002',
    '4000000000009995', '4000000000000077', '5555555555554444', '5105105105105100', '5200828282828210',
    '2223003122003222', '378282246310005', '371449635398431', '6011111111111117', '6011000990139424',
    '3056930009020004', '36227206271667', '3566002020360505', '6200000000000005', '4917610000000000',
    '6070000000000000', '6521000000000000', '5123456789012346', '4000000000000010']);

  // 1234 5678 9012 and the like: a made-up example, not someone's number
  function sequential(d) {
    let up = true, down = true;
    for (let i = 1; i < d.length; i++) {
      const step = (d.charCodeAt(i) - d.charCodeAt(i - 1) + 10) % 10;
      if (step !== 1) up = false;
      if (step !== 9) down = false;
    }
    return up || down;
  }

  const MISTYPED = ' (its check digit is wrong: maybe mistyped)';

  function cardBrandOk(d) {
    if (/^3[47]/.test(d)) return d.length === 15;
    if (/^4/.test(d)) return d.length === 13 || d.length === 16 || d.length === 19;
    if (/^(?:5[1-5]|2(?:2[2-9]|[3-6][0-9]|7[01]|720))/.test(d)) return d.length === 16;
    if (/^(?:3(?:0[0-5]|[689])|6011|64[4-9]|65|62|60|81|82|508|35(?:2[89]|[3-8]))/.test(d)) return d.length >= 14 && d.length <= 19;
    return false;
  }

  function cardGroupsOk(value) {
    const seps = value.match(new RegExp(SEP, 'g'));
    if (!seps) return true;
    if (new Set(seps).size > 1 || new RegExp(SEP + '{2}').test(value)) return false;
    const groups = value.split(new RegExp(SEP)).map(function (g) { return g.length; }).join('-');
    return ['4-4-4-4', '4-4-4-4-3', '4-6-5', '4-6-4', '4-4-4-1', '4-4-4-4-2', '4-4-4-4-1', '4-4-4-3'].indexOf(groups) >= 0;
  }

  // Each rule adds candidates; `rank` decides between two that overlap (lower wins)
  function candidates(text, on) {
    const out = [];
    const add = function (kind, rank, what, start, end, replace, hint) {
      out.push({ kind: kind, rank: rank, what: what, start: start, end: end, value: text.slice(start, end), replace: replace, hint: hint });
    };
    let m;

    if (on.keys) {
      // Keys whose format gives them away (the same list the plugin checks commits for)
      KEY_RULES.forEach(function (rule, i) {
        rule.re.lastIndex = 0;
        while ((m = rule.re.exec(text)) !== null) {
          if (m[0].length === 0) { rule.re.lastIndex++; continue; }
          let start = m.index, end = m.index + m[0].length;
          if (rule.hide === 'block') {
            const tail = text.slice(end, end + 20000);
            const close = tail.search(/-----END [A-Z0-9 ]*-----/);
            const body = close >= 0 ? tail.slice(0, close) : tail.slice(0, 4000);
            if (body.replace(/\s/g, '').length < 40 || /\.\.\.|…|<[^>]*>/.test(body)) continue;      // a key in name only
            end = close >= 0 ? end + close + tail.slice(close).match(/^-----END [A-Z0-9 ]*-----/)[0].length : end + body.length;
            add('keys', 1, rule.what, start, end, '[' + rule.what.replace(/^an? /, '') + ' removed]', m[0].replace(/-/g, '').trim());
            continue;
          }
          if (rule.hide === 'password') {
            // scheme://user:password@host: hide only the password
            const colon = m[0].indexOf(':', m[0].indexOf('://') + 3);
            const at = m[0].lastIndexOf('@');
            const pw = m[0].slice(colon + 1, at);
            if (colon < 0 || at < colon || looksPlaceholder(pw) || WORDS_NOT_SECRET.test(pw) || /^(?:pass|pwd|pw|\*+)$/i.test(pw)) continue;
            start = m.index + colon + 1;
            end = m.index + at;
            add('keys', 2, rule.what, start, end, '[removed]', m[0].slice(0, colon + 1) + '••••' + m[0].slice(at));
            continue;
          }
          const prefix = (m[0].match(/^[A-Za-z]{2,6}[_-]|^[A-Za-z]{2,5}\.|^[0-9]{8,10}:/) || [''])[0].length;
          if (looksPlaceholder(m[0], prefix)) continue;
          add('keys', 3 + i / 100, rule.what, start, end, '[' + rule.what.replace(/^an? /, '').replace(/ \(.*\)$/, '') + ' removed]', mask(m[0], 6, 4));
        }
      });

      // Authorization headers: "Bearer <token>", "Basic <user:password in base64>"
      const bearer = /\b(Bearer|Basic)\s+([A-Za-z0-9._~+\/-]{16,}={0,2})/gi;
      while ((m = bearer.exec(text)) !== null) {
        const basic = m[1].toLowerCase() === 'basic';
        if (looksPlaceholder(m[2]) || !/[0-9]/.test(m[2]) || (basic && !/authori[sz]ation/i.test(text.slice(Math.max(0, m.index - 30), m.index)))) continue;
        const start = m.index + m[0].length - m[2].length;
        add('keys', 4, basic ? 'a password (Basic login)' : 'a login token (Bearer)', start, start + m[2].length, '[token removed]', mask(m[2], 4, 3));
      }

      // NAME=value, "name": "value", name: value, where the name says it's a secret (.env files, config, JSON)
      const assign = /(^|[\s;,{(\[`"'])([A-Za-z_][A-Za-z0-9_.-]{0,60})["']?[ \t]{0,5}(?::|=|=>)[ \t]{0,5}(["'`]?)([^\s"'`,;]{6,200})/g;
      while ((m = assign.exec(text)) !== null) {
        const name = m[2], value = m[4];
        const sort = secretName(name);
        if (!sort || !looksSecretValue(value, sort)) continue;
        const start = m.index + m[0].length - value.length;
        add('keys', 5, 'a ' + sort + ' (' + name + ')', start, start + value.length, '[removed]', name + '=' + mask(value, 2, 2));
      }
    }

    if (on.aadhaar) {
      // Virtual ID: 16 digits, only when labelled
      const vid = new RegExp('(?<![0-9]|[0-9]' + SEP + ')[0-9]{4}(' + SEP + '?)[0-9]{4}\\1[0-9]{4}\\1[0-9]{4}(?![0-9]|' + SEP + '[0-9])', 'g');
      while ((m = vid.exec(text)) !== null) {
        const d = m[0].replace(/[^0-9]/g, '');
        if (!nearBefore(text, m.index, VID_WORD) || distinct(d) <= 2 || sequential(d)) continue;
        add('aadhaar', 10, 'an Aadhaar Virtual ID', m.index, m.index + m[0].length, '[Virtual ID removed]', 'VID ending ' + d.slice(-4) + (verhoeff(d) ? '' : MISTYPED));
      }
      // Aadhaar: 12 digits. Given as an Aadhaar number ("my Aadhaar is …"): asked about even if its check digit is
      // wrong, since a mistyped number still gives most of it away. Otherwise it must start 2-9, pass the Verhoeff
      // check and be written 4-4-4, or sit in text that mentions Aadhaar.
      const mentioned = AADHAAR_WORD.test(text);
      const aad = new RegExp('(?<![0-9]|[0-9]' + SEP + ')[0-9]{4}(' + SEP + '?)[0-9]{4}\\1[0-9]{4}(?![0-9]|' + SEP + '[0-9])', 'g');
      while ((m = aad.exec(text)) !== null) {
        const d = m[0].replace(/[^0-9]/g, '');
        if (distinct(d) <= 2 || sequential(d)) continue;
        const valid = /^[2-9]/.test(d) && verhoeff(d);
        if (!(nearBefore(text, m.index, AADHAAR_WORD) || (valid && (m[1] || mentioned)))) continue;
        add('aadhaar', 11, 'an Aadhaar number', m.index, m.index + m[0].length, 'XXXX XXXX ' + d.slice(-4), 'XXXX XXXX ' + d.slice(-4) + (valid ? '' : MISTYPED));
      }
    }

    if (on.gstin) {
      const gst = /\b(?:0[1-9]|[1-3][0-9]|9[79])[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z][1-9A-Z][0-9A-Z][0-9A-Z]\b/g;
      while ((m = gst.exec(text)) !== null) {
        const state = Number(m[0].slice(0, 2));
        if ((state > 38 && state !== 97 && state !== 99) || !gstinValid(m[0])) continue;
        add('gstin', 12, 'a GSTIN', m.index, m.index + m[0].length, '[GSTIN removed]', m[0].slice(0, 4) + '…' + m[0].slice(-3));
      }
    }

    if (on.pan) {
      const pan = /\b[A-Z]{3}[ABCFGHJLPT][A-Z][0-9]{4}[A-Z]\b/g;
      while ((m = pan.exec(text)) !== null) {
        if (distinct(m[0].slice(0, 5)) === 1) continue;     // AAAAA0000A and the like
        add('pan', 13, 'a PAN', m.index, m.index + m[0].length, '[PAN removed]', m[0].slice(0, 3) + '••••••' + m[0].slice(-1));
      }
    }

    if (on.card) {
      const card = new RegExp('(?<![0-9A-Za-z]|[0-9]' + SEP + ')[0-9](?:' + SEP + '?[0-9]){12,18}(?![0-9A-Za-z]|' + SEP + '[0-9])', 'g');
      while ((m = card.exec(text)) !== null) {
        const d = m[0].replace(/[^0-9]/g, '');
        if (!cardGroupsOk(m[0]) || !cardBrandOk(d) || TEST_CARDS.has(d) || distinct(d) <= 2 || sequential(d)) continue;
        const valid = luhn(d);
        if (!valid && !nearBefore(text, m.index, CARD_WORD)) continue;     // given as a card number: asked about even if mistyped
        add('card', 14, 'a card number', m.index, m.index + m[0].length, '[card ending ' + d.slice(-4) + ']', '•••• ' + d.slice(-4) + (valid ? '' : MISTYPED));
      }
    }

    if (on.bank) {
      const acct = new RegExp(ACCOUNT, 'gi');
      while ((m = acct.exec(text)) !== null) {
        if (distinct(m[1]) <= 2) continue;
        const start = m.index + m[0].length - m[1].length;
        add('bank', 15, 'a bank account number', start, start + m[1].length, '[account ending ' + m[1].slice(-4) + ']', 'account ending ' + m[1].slice(-4));
      }
    }

    if (on.ids) {
      const labelled = [
        [/\b[A-Z][0-9]{7}\b/g, PASSPORT_WORD, 'a passport number', '[passport number removed]'],
        [/\b[A-Z]{3}[0-9]{7}\b/g, VOTER_WORD, 'a voter ID number', '[voter ID removed]'],
        [/\b[A-Z]{2}[0-9]{2}[ -]?(?:19|20)[0-9]{2}[ -]?[0-9]{7}\b/g, DL_WORD, 'a driving license number', '[driving license number removed]'],
      ];
      labelled.forEach(function (rule) {
        const re = rule[0];
        while ((m = re.exec(text)) !== null) {
          if (nearBefore(text, m.index, rule[1])) add('ids', 16, rule[2], m.index, m.index + m[0].length, rule[3], mask(m[0], 2, 2));
        }
      });
    }

    if (on.contacts) {
      // Numbered and counted after overlaps are settled (an address inside a database URL isn't a contact)
      const em = /[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}\b/g;
      while ((m = em.exec(text)) !== null) {
        add('contacts', 17, 'an email address', m.index, m.index + m[0].length, '', mask(m[0], 2, 4));
        out[out.length - 1].group = 'email';
        out[out.length - 1].norm = m[0].toLowerCase();
      }
      const ph = /(?<![0-9+])(?:(?:\+|00)?91[ -]?|0)?[6-9][0-9]{4}[ -]?[0-9]{5}(?![0-9])/g;
      while ((m = ph.exec(text)) !== null) {
        add('contacts', 17, 'a phone number', m.index, m.index + m[0].length, '', mask(m[0], 2, 3));
        out[out.length - 1].group = 'phone';
        out[out.length - 1].norm = m[0].replace(/[^0-9]/g, '').slice(-10);
      }
    }
    return out;
  }

  // Overlapping candidates: keep the better-ranked one
  function resolve(list) {
    list.sort(function (a, b) { return a.start - b.start || a.rank - b.rank || b.end - a.end; });
    const kept = [];
    list.forEach(function (c) {
      const last = kept[kept.length - 1];
      if (!last || c.start >= last.end) kept.push(c);
      else if (c.rank < last.rank) {
        kept[kept.length - 1] = c;
      }
    });
    // A replacement could have reached past the next one; drop anything that still overlaps
    return kept.filter(function (c, i) { return i === 0 || c.start >= kept[i - 1].end; });
  }

  function fingerprint(f) { return f.kind === 'unchecked' ? 'unchecked:' + f.end + ':' + f.tail : f.kind + ':' + f.value; }

  // A short fingerprint of a long text (FNV-1a), so approving one over-long text doesn't approve another
  function quickHash(text) {
    let h = 0x811c9dc5;
    for (let i = 0; i < text.length; i++) { h ^= text.charCodeAt(i); h = Math.imul(h, 0x01000193); }
    return (h >>> 0).toString(16);
  }

  // scan(text, {kinds: {keys: true, ...}, approved: Set}) -> {findings, approved: number, truncated}
  function scan(text, options) {
    options = options || {};
    const source = String(text || '');
    const checked = source.length > MAX_TEXT ? source.slice(0, MAX_TEXT) : source;
    const on = {};
    Object.keys(KINDS).forEach(function (k) { on[k] = !options.kinds || options.kinds[k] !== false; });
    const approved = options.approved;
    let skipped = 0;
    const kept = resolve(candidates(checked, on));
    // Contacts count only as a list: LIST_SIZE different ones or more, each hidden as [email 1], [email 2], …
    ['email', 'phone'].forEach(function (group) {
      const numbers = new Map();
      kept.forEach(function (f) { if (f.group === group && !numbers.has(f.norm)) numbers.set(f.norm, numbers.size + 1); });
      kept.forEach(function (f) {
        if (f.group === group) {
          if (numbers.size < LIST_SIZE) f.drop = true;
          else f.replace = '[' + group + ' ' + numbers.get(f.norm) + ']';
        }
      });
    });
    const findings = kept.filter(function (f) {
      if (f.drop) return false;
      if (approved && approved.has(fingerprint(f))) { skipped++; return false; }
      return true;
    }).map(function (f) {
      return { kind: f.kind, what: f.what, risk: KINDS[f.kind].risk, start: f.start, end: f.end, value: f.value, replace: f.replace, hint: f.hint };
    });
    // Past the limit nothing was looked at: say so, so it is asked about rather than let through unseen. Hiding it
    // leaves it out.
    if (source.length > MAX_TEXT) {
      const tail = { kind: 'unchecked', what: 'text too long to check in full', risk: 'secrets', start: MAX_TEXT, end: source.length,
        value: '', replace: '', tail: quickHash(source.slice(MAX_TEXT)), hint: 'the last ' + (source.length - MAX_TEXT).toLocaleString('en-IN') + ' characters weren\u2019t checked; hiding leaves them out' };
      if (approved && approved.has(fingerprint(tail))) skipped++;
      else findings.push(tail);
    }
    return { findings: findings, approved: skipped, truncated: source.length > MAX_TEXT };
  }

  // The text with every finding swapped for its stand-in
  function redact(text, findings) {
    let out = String(text);
    findings.slice().sort(function (a, b) { return b.start - a.start; }).forEach(function (f) {
      out = out.slice(0, f.start) + f.replace + out.slice(f.end);
    });
    return out;
  }

  // One line per kind of thing found: [{what, count, kind, risk, hints}]
  function summarize(findings) {
    const groups = new Map();
    findings.forEach(function (f) {
      const g = groups.get(f.what) || { what: f.what, kind: f.kind, risk: f.risk, count: 0, hints: [] };
      g.count++;
      if (g.hints.length < 3 && g.hints.indexOf(f.hint) < 0) g.hints.push(f.hint);
      groups.set(f.what, g);
    });
    return Array.from(groups.values());
  }

  // Plain words for a summary line: "an Aadhaar number", "3 email addresses", "2 GitHub tokens"
  const PLURALS = { 'a web address with a password in it': 'web addresses with a password in them' };
  function describe(group) {
    if (group.count === 1) return group.what;
    let plural = PLURALS[group.what];
    if (!plural) {
      const m = group.what.replace(/^an? /, '').match(/^(.*?)( \(.*\))?$/);
      plural = m[1].replace(/(ss|x|sh|ch)$/, '$1es').replace(/([^s])$/, '$1s') + (m[2] || '');
    }
    return group.count + ' ' + plural;
  }

  // ── files ───────────────────────────────────────────────────────────────────────────────────────

  const SECRET_FILE = /^(?:\.env(?:\.(?!example$|sample$|template$|dist$|defaults?$)[\w.-]+)?|id_(?:rsa|dsa|ecdsa|ed25519)|.*\.(?:pem|key|p12|pfx|jks|keystore|kdbx|ppk|asc|gpg)|credentials(?:\.\w+)?|.*service[-_]?account.*\.json|\.npmrc|\.pypirc|\.netrc|\.git-credentials|\.pgpass|\.htpasswd|secrets?\.(?:json|ya?ml|toml|txt))$/i;
  const TEXT_FILE = /\.(?:txt|text|md|csv|tsv|json|jsonl|ndjson|ya?ml|toml|ini|cfg|conf|config|env|properties|xml|html?|js|mjs|cjs|ts|tsx|jsx|py|rb|php|java|kt|go|rs|c|h|cc|cpp|hpp|cs|swift|sh|bash|zsh|ps1|bat|cmd|sql|log|r|scala|pl|lua|dart|vue|svelte|gradle|tf|tfvars|hcl|pem|key|asc|srt|vtt)$/i;
  const BINARY_KEY_FILE = /\.(?:p12|pfx|jks|keystore|kdbx|gpg)$/i;
  const MAX_FILE = 10 * 1024 * 1024;     // a text file larger than this isn't read, and the person is told

  // Is this a file worth reading before it's uploaded? {secretName, readable, tooBig}
  function fileInfo(name, type, size) {
    const base = String(name || '').split(/[\\/]/).pop();
    const textType = /^text\//.test(type || '') || /json|xml|javascript|yaml|x-sh|sql|toml|csv/.test(type || '');
    const text = textType || TEXT_FILE.test(base) || (SECRET_FILE.test(base) && !BINARY_KEY_FILE.test(base));
    return {
      secretName: SECRET_FILE.test(base),
      readable: text && (size || 0) <= MAX_FILE,
      tooBig: text && (size || 0) > MAX_FILE,
    };
  }

  return {
    KINDS: KINDS, scan: scan, redact: redact, summarize: summarize, describe: describe, fingerprint: fingerprint,
    fileInfo: fileInfo, verhoeff: verhoeff, luhn: luhn, gstinValid: gstinValid, MAX_FILE: MAX_FILE,
  };
});
