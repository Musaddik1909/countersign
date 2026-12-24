// The chat assistants Countersign checks, and where each one keeps its message box and send button. Sites change
// their pages often: when a selector stops matching, the general ones at the end still find most message boxes,
// and what you paste is checked whatever the page looks like. The manifest's content_scripts.matches must list
// the same addresses (tests/sites.test.js checks).
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CountersignSites = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const SITES = [
    { name: 'ChatGPT', hosts: ['chatgpt.com', 'chat.openai.com'],
      composer: ['#prompt-textarea', 'div.ProseMirror[contenteditable="true"]', 'textarea[name="prompt"]'],
      send: ['#composer-submit-button', 'button[data-testid="send-button"]'] },
    { name: 'Claude', hosts: ['claude.ai'],
      composer: ['div.ProseMirror[contenteditable="true"]', '[data-testid="chat-input"]'],
      send: ['button[aria-label="Send message"]', 'button[aria-label="Send Message"]'] },
    { name: 'Gemini', hosts: ['gemini.google.com'],
      composer: ['rich-textarea .ql-editor', 'div.ql-editor[contenteditable="true"]'],
      send: ['button.send-button', 'button[aria-label="Send message"]'] },
    { name: 'Google AI Studio', hosts: ['aistudio.google.com'],
      composer: ['ms-prompt-input-wrapper textarea', 'textarea[aria-label*="prompt" i]'],
      send: ['run-button button', 'button[aria-label="Run"]'] },
    { name: 'NotebookLM', hosts: ['notebooklm.google.com'],
      composer: ['textarea.query-box-input', 'textarea'],
      send: ['button.submit-button', 'button[aria-label="Submit"]'] },
    { name: 'Microsoft Copilot', hosts: ['copilot.microsoft.com'],
      composer: ['textarea#userInput', 'textarea[data-testid="composer-input"]'],
      send: ['button[data-testid="submit-button"]', 'button[aria-label="Submit message"]'] },
    { name: 'Perplexity', hosts: ['www.perplexity.ai', 'perplexity.ai'],
      composer: ['#ask-input', 'div[data-lexical-editor="true"]', 'textarea[placeholder]'],
      send: ['button[data-testid="submit-button"]', 'button[aria-label="Submit"]'] },
    { name: 'DeepSeek', hosts: ['chat.deepseek.com'],
      composer: ['textarea#chat-input', 'textarea'],
      send: [] },
    { name: 'Grok', hosts: ['grok.com'],
      composer: ['textarea[aria-label*="Grok" i]', 'div.tiptap[contenteditable="true"]'],
      send: ['button[type="submit"]'] },
    { name: 'Le Chat', hosts: ['chat.mistral.ai'],
      composer: ['textarea', 'div.ProseMirror[contenteditable="true"]'],
      send: ['button[type="submit"]'] },
    { name: 'Meta AI', hosts: ['www.meta.ai', 'meta.ai'],
      composer: ['textarea', 'div[contenteditable="true"][role="textbox"]'],
      send: ['div[aria-label="Send Message"]', 'div[aria-label="Send message"]'] },
    { name: 'Poe', hosts: ['poe.com'],
      composer: ['textarea[class*="GrowingTextArea"]', 'textarea'],
      send: ['button[data-button-send="true"]', 'button[aria-label="Send message"]'] },
    { name: 'HuggingChat', hosts: ['huggingface.co'], path: '/chat',
      composer: ['form textarea'],
      send: ['button[name="submit"]', 'button[type="submit"]'] },
    { name: 'Qwen Chat', hosts: ['chat.qwen.ai'],
      composer: ['textarea#chat-input', 'textarea'],
      send: ['button#send-message-button'] },
  ];

  // Used on every site after its own selectors
  const ANY_COMPOSER = ['textarea', '[contenteditable="true"]', '[contenteditable="plaintext-only"]', '[role="textbox"]'];
  const ANY_SEND = ['button[type="submit"]', '[aria-label^="send" i]', '[aria-label*="send message" i]', '[aria-label*="submit" i]',
    '[data-testid*="send" i]', '[data-testid*="submit" i]', 'button[title^="send" i]', '[aria-label="भेजें"]', '[aria-label="पाठवा"]'];

  function find(hostname, pathname) {
    const host = String(hostname || '').toLowerCase();
    for (let i = 0; i < SITES.length; i++) {
      const s = SITES[i];
      if (s.hosts.indexOf(host) >= 0 && (!s.path || String(pathname || '').indexOf(s.path) === 0)) return s;
    }
    return null;
  }

  // The match patterns these sites need in the manifest
  function patterns() {
    const out = [];
    SITES.forEach(function (s) {
      s.hosts.forEach(function (h) { out.push('https://' + h + (s.path ? s.path + '*' : '/*')); });
    });
    return out;
  }

  // A page served by the extension's own tests (tests/e2e.mjs) acts like a chat site
  function testSite(hostname) {
    return hostname === '127.0.0.1' ? { name: 'Test page', hosts: ['127.0.0.1'], composer: ['#composer'], send: ['#send'], test: true } : null;
  }

  return { SITES: SITES, ANY_COMPOSER: ANY_COMPOSER, ANY_SEND: ANY_SEND, find: find, patterns: patterns, testSite: testSite };
});
