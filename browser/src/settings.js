// Settings, kept in chrome.storage.local on this computer only (never synced).
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CountersignSettings = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const KEY = 'cs_settings';

  const PROMPTS = {
    selection: 'Check this part of your answer: "{quote}"\n\nIs it right? Say how sure you are, what it is based on, ' +
      'and what I should check for myself before I rely on it.',
    answer: 'Check your last answer. List each fact it states, say how sure you are of each one, and point out anything ' +
      'that may be wrong, out of date or made up. Tell me which ones I should check against an original source.',
  };

  const DEFAULTS = {
    kinds: { keys: true, card: true, aadhaar: true, pan: true, gstin: true, bank: true, ids: true, contacts: true },
    paste: true,          // check what is pasted or dropped into a chat
    send: true,           // check a message when it is sent
    files: true,          // check text files before they are uploaded
    checkThis: true,      // show "Check this" when text in an answer is selected
    keepRecord: true,     // keep a record of pauses on this computer (what kind of thing, where, what you chose)
    recordUse: false,     // also record each message sent to a chat assistant, for a team that wants to know which are used
    name: '',             // who is at this browser, for a team record ("the person at the browser" when empty)
    prompts: { selection: PROMPTS.selection, answer: PROMPTS.answer },
  };

  function merge(stored) {
    const s = stored && typeof stored === 'object' ? stored : {};
    const out = JSON.parse(JSON.stringify(DEFAULTS));
    Object.keys(DEFAULTS).forEach(function (k) {
      if (k === 'kinds' || k === 'prompts') return;
      if (typeof s[k] === typeof DEFAULTS[k]) out[k] = s[k];
    });
    if (s.kinds && typeof s.kinds === 'object') {
      Object.keys(out.kinds).forEach(function (k) { if (typeof s.kinds[k] === 'boolean') out.kinds[k] = s.kinds[k]; });
    }
    if (s.prompts && typeof s.prompts === 'object') {
      ['selection', 'answer'].forEach(function (k) {
        if (typeof s.prompts[k] === 'string' && s.prompts[k].trim()) out.prompts[k] = s.prompts[k].slice(0, 2000);
      });
    }
    out.name = String(out.name).slice(0, 80);
    return out;
  }

  return { KEY: KEY, DEFAULTS: DEFAULTS, PROMPTS: PROMPTS, merge: merge };
});
