# Countersign for chat assistants

A browser extension that pauses before keys, passwords and personal data go into a chat assistant, and checks
everything on your own computer.

It works in Chrome, Edge, Brave and other Chromium browsers, on ChatGPT, Claude, Gemini, Google AI Studio,
NotebookLM, Microsoft Copilot, Perplexity, DeepSeek, Grok, Le Chat, Meta AI, Poe, HuggingChat and Qwen Chat.

## What it does

When something that looks private is about to reach the chat, a box asks first:

```
Countersign
This message has 2 things that look private
  an API key (sk-…)          sk-pro…Uv8x
  an Aadhaar number          XXXX XXXX 0124
If you go on, they go to ChatGPT.
[ Hide them and send ]  [ Send as it is ]  [ Go back ]
Checked on this computer by Countersign. Nothing has been sent yet.
```

**Hide them** swaps each one for a stand-in (`[API key removed]`, `XXXX XXXX 0124`, `[card ending 0366]`,
`DB_PASSWORD=[removed]`) so the assistant can still follow the question. **As it is** lets it through and doesn't
ask about the same value again on that page.

It checks:

- **what you paste or drag** into the chat, before it lands in the message box;
- **text that lands in one go** without a paste (dictation, autofill, a text expander), also before it lands;
- **what you send** (Enter, the send button or the form), which catches what you typed;
- **text files you upload** (picker, drag and drop, or paste): `.env`, `.txt`, `.csv`, JSON, YAML, code and the
  like. Hiding uploads a cleaned copy. Key files it can't read inside (`.p12`, `.pfx`, `.jks`) are named and left
  out when hiding.

It looks for:

| Kind | How it tells |
|---|---|
| Keys and tokens | Formats that give them away: OpenAI and Anthropic (`sk-…`), GitHub, GitLab, AWS, Google, Slack, Stripe, npm, PyPI, Hugging Face, SendGrid, Shopify, DigitalOcean, Telegram, private key blocks, login tokens (JWT, `Bearer …`), web addresses with a password in them. The list is the plugin's own (`bin/countersign_knowledge.json`, `key_formats`) |
| Passwords and secret settings | `NAME=value`, `"name": "value"` or `name: value` where the name says secret (`DB_PASSWORD`, `clientSecret`, `API_KEY`) and the value isn't a stand-in like `<your key>`, `${X}` or `changeme` |
| Aadhaar numbers | 12 digits starting 2 to 9 with a valid Verhoeff check digit, written 4-4-4 or in text that mentions Aadhaar. A number given as one ("my Aadhaar is …", Aadhar, Adhar, आधार, UID) is asked about even if its check digit is wrong, since a mistyped number still gives most of it away. Virtual IDs (16 digits) when labelled |
| PAN | `AAAPA1234A` shape with a real holder type in the fourth place |
| GSTIN | State code, a PAN inside, and a valid check character |
| Card numbers | 13 to 19 digits with a valid Luhn check and a real card prefix, or labelled as a card even if the check fails; well-known test cards are ignored |
| Bank accounts, passport, voter ID, driving license | Only when labelled ("A/c no", "Passport No.", "Voter ID", "Driving license no") |
| Lists of contacts | Five or more different email addresses or phone numbers (one address on its own is not asked about) |

Each kind can be turned off in the settings, where a **Try it** box shows what would be found in any text.

The key formats and the words that mark a number as an ID (Aadhaar, Aadhar, आधार, card, passport, voter ID, A/c no and
the rest), with how close before the number they must be, are data, not code: `key_formats` and `id_labels` in
`bin/countersign_knowledge.json`. The checks themselves (Verhoeff, Luhn, the GSTIN check character, the shapes of the
numbers) stay in code, since they are fixed rules from the issuers.

## "Check this"

Select a sentence in an answer and a **Check this** button appears; or right-click it and choose **Ask the
assistant to check this**; or press **Alt+Shift+K** to check the whole last answer. Countersign writes a request in
the message box (is it right, how sure are you, what is it based on, what should I check myself) and leaves it for
you to read and send. The wording can be changed in the settings, in any language.

## The record

The extension keeps a record of each pause on this computer: what kind of thing was found, on which site, and what
you chose. **Never the text itself.** For a team that needs to know which AI tools are used, it can also record
each message sent to a chat assistant (off unless turned on; again only the site, never the text), with your name
if you give one.

The record uses the [Agent Receipt format](../spec/README.md), the same as the Countersign plugin: each entry is
fingerprinted and chained to the one before. The settings page checks it, and **Export** saves a bundle that the
plugin's command line checks too:

```
python bin/countersign.py verify countersign-browser-20261224-181500.json
Bundle intact: 38 receipts, none edited, removed or reordered.
```

## Privacy

- Nothing leaves your computer because of Countersign. The extension makes no network requests; its own pages and
  background script are not allowed to (`connect-src 'none'`), and its page script has no code that sends anything.
- It runs only on the chat sites listed above. Its permissions are `storage` (settings and the record) and
  `contextMenus` (the right-click item).
- Settings and the record stay in this browser's storage for extensions and are not synced. Removing the extension
  removes them.

## Install

Not yet in the Chrome Web Store or Edge Add-ons. To install:

1. Download `countersign-browser-0.7.2.zip` from the [latest release](https://github.com/Musaddik1909/countersign/releases/latest)
   and unzip it. (If you cloned this repository, you can use this `browser` folder instead.)
2. Open `chrome://extensions` (Chrome, Brave) or `edge://extensions` (Edge).
3. Turn on **Developer mode**.
4. Click **Load unpacked** and choose the unzipped folder.
5. Reload any chat page that was already open.

To update, unzip the new release over the old folder and click the reload arrow on the extension's card. Your
record and settings stay.

`python browser/tools/package.py` makes the release zip (in `browser/dist/`).

## Honest limits

- **A guard, not a guarantee.** It finds what looks like the patterns above. A password with no name next to it
  (`hunter2` on its own line), a name and address, a medical detail or a client's secret plan in plain words look
  like ordinary text and go through.
- **Typed text is checked when you send it, and some sites read it sooner.** Some sites send the message box to
  their servers while you type, to suggest how to finish it; in a check on 24 December 2026, Grok and Perplexity did.
  On those sites something private typed by hand has reached them before Countersign sees it. A paste is checked
  before the page gets it, so paste such things and have them hidden. (Stopping at the last digit wouldn't help: an
  Aadhaar or card number's last digit can be worked out from the others.)
- **Sites change their pages.** If a site's send button changes so it isn't recognised, Enter is still checked, and
  so is everything you paste. The selectors are in `src/sites.js`; when one stops matching, please open an issue.
- **Files**: PDFs, Word and Excel files and pictures aren't read. Text files up to 10 MB each, and 50 MB in all per
  upload, are read; bigger ones go through unchecked, and a note says how many. Text longer than 10 million
  characters is checked that far (about a second), and the box names the rest as not checked (hiding leaves it out).
- **The site itself sees what it is sent.** Countersign keeps the box on top even when a page's own code removes or
  restyles it, and holds a picked file away from the page until you answer; but it guards against mistakes, not
  against a chat site that sets out to read your screen.
- **Hiding inside a rich editor** works by replacing the text in place; if an editor refuses, Countersign says so
  and doesn't send.
- **Where it was tested.** In Edge, on local pages built like these sites (a plain text box, an editor that
  handles its own pastes, a form, a file picker and a drop zone): 37 checks. And on 24 December 2026 on the real
  sites, signed out, with the test browser blocking anything that carried the test text: on ChatGPT, Gemini,
  Perplexity, Grok, Le Chat and Qwen Chat, pasting, text in one go, Enter, "Go back" and "Hide them and send" all
  worked, and what the sites tried to send held only the stand-ins. On HuggingChat the paste check worked (sending
  there needs an account). Claude, Copilot, DeepSeek, Meta AI, Poe, Google AI Studio and NotebookLM show no message
  box until you sign in, so they haven't been tried yet. Reports of what works on each site are welcome.
- Chromium browsers only for now. Firefox needs a different background script; not done yet.

## Development

```
node --test browser/tests/detect.test.js browser/tests/record.test.js browser/tests/sites.test.js
node browser/tests/e2e.cjs                      # drives a real browser; needs Playwright and Edge (or CS_BROWSER=chromium)
python -m unittest discover -s tests -p test_browser.py   # from the repository root; COUNTERSIGN_E2E=1 adds the browser run
python browser/tools/build_keys.py              # after changing key_formats or id_labels in bin/countersign_knowledge.json
```

The browser test serves its own pages from `127.0.0.1` and loads a test copy of the extension that also runs
there; the extension itself never runs on local pages.

Adding a site: add it to `SITES` in `src/sites.js` (its message box and send button), and its address to
`content_scripts.matches` in `manifest.json`; `tests/sites.test.js` checks the two agree.
