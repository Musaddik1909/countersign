// Made from bin/countersign_knowledge.json (key_formats and id_labels) by browser/tools/build_keys.py.
// Don't edit by hand: change the knowledge file and run the script again.
(function (root) {
  'use strict';
  const KNOWN = {
    "keyFormats": [
      {
        "what": "a private key",
        "pattern": "-----BEGIN [A-Z ]*PRIVATE KEY-----",
        "flags": "",
        "browserOnly": false,
        "hide": "block"
      },
      {
        "what": "a GitHub token",
        "pattern": "\\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a GitLab token",
        "pattern": "\\bglpat-[A-Za-z0-9_-]{20,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "an API key (sk-…)",
        "pattern": "\\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a live payment key",
        "pattern": "\\b[rs]k_live_[A-Za-z0-9]{10,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a webhook signing secret",
        "pattern": "\\bwhsec_[A-Za-z0-9]{24,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "an AWS access key",
        "pattern": "\\b(?:AKIA|ASIA)[0-9A-Z]{16}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "an Azure storage key",
        "pattern": "AccountKey=[A-Za-z0-9+/]{40,}={0,2}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Google API key",
        "pattern": "\\bAIza[0-9A-Za-z_-]{30,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Google OAuth client secret",
        "pattern": "\\bGOCSPX-[A-Za-z0-9_-]{24,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Slack token",
        "pattern": "\\bxox[abposr]-[A-Za-z0-9-]{10,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "an npm token",
        "pattern": "\\bnpm_[A-Za-z0-9]{36}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a PyPI token",
        "pattern": "\\bpypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{40,}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Hugging Face token",
        "pattern": "\\bhf_[A-Za-z0-9]{30,}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a SendGrid key",
        "pattern": "\\bSG\\.[A-Za-z0-9_-]{16,32}\\.[A-Za-z0-9_-]{30,64}",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Shopify token",
        "pattern": "\\bshp(?:at|ss|ca|pa)_[a-fA-F0-9]{32}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a DigitalOcean token",
        "pattern": "\\bdo[por]_v1_[a-f0-9]{64}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a Telegram bot token",
        "pattern": "\\b[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\\b",
        "flags": "",
        "browserOnly": false,
        "hide": "match"
      },
      {
        "what": "a login token (JWT)",
        "pattern": "\\beyJ[A-Za-z0-9_-]{8,}\\.eyJ[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}",
        "flags": "",
        "browserOnly": true,
        "hide": "match"
      },
      {
        "what": "a web address with a password in it",
        "pattern": "\\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\\s:/@\"'<>]{1,64}:[^\\s/@\"'<>]{3,128}@[^\\s/\"'<>]{2,}",
        "flags": "",
        "browserOnly": true,
        "hide": "password"
      }
    ],
    "idLabels": {
      "near": 48,
      "aadhaar": [
        "\\ba{1,2}dhaa?r",
        "uidai",
        "\\buid\\b",
        "आधार"
      ],
      "virtual_id": [
        "\\bvid\\b",
        "virtual\\s*id",
        "वीआयडी",
        "वीआईडी"
      ],
      "card": [
        "\\bcard\\b",
        "\\bcc\\b",
        "कार्ड"
      ],
      "passport": [
        "passport",
        "पासपोर्ट"
      ],
      "voter_id": [
        "voter",
        "\\bepic\\b",
        "election\\s*(?:card|id)",
        "मतदार",
        "मतदाता"
      ],
      "driving_license": [
        "driving\\s*licen[cs]e",
        "\\bd\\.?l\\.?\\s*(?:no|number|#)",
        "licen[cs]e\\s*(?:no|number|#)",
        "वाहन\\s*चालक",
        "ड्रायव्हिंग",
        "ड्राइविंग"
      ],
      "bank_account": [
        "\\ba/c",
        "\\bacct",
        "\\baccount",
        "खाते",
        "खाता"
      ],
      "number_words": [
        "no\\.?",
        "number",
        "num",
        "#",
        "क्रमांक",
        "नंबर"
      ]
    }
  };
  if (typeof module === 'object' && module.exports) module.exports = KNOWN;
  else root.CountersignKeys = KNOWN;
})(typeof globalThis !== 'undefined' ? globalThis : this);
