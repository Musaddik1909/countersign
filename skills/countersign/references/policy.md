# Countersign rules (.countersign.json)

The person sets the rules; the agent never edits them. Rules come from three places, later ones adding to
earlier ones: the built-in defaults, `~/.countersign/policy.json` (or the plugin's data folder) for every
project, and `.countersign.json` in the project folder. `countersign.py policy` prints the rules in force;
`countersign.py policy --init` writes a starter `.countersign.json`.

```json
{
  "gates": {
    "destructive": "ask",
    "exfiltration": "ask",
    "secrets": "ask",
    "publish": "ask",
    "policy": "ask"
  },
  "allow": ["^rm -rf (build|dist)/?$"],
  "rules": {
    "destructive": ["prod[-_]db", "--env=production"],
    "publish": ["\\bfirebase deploy\\b"]
  },
  "protected_branches": ["main", "master", "production"],
  "secret_files": ["*.ovpn"],
  "teach": true,
  "proof_check": true,
  "record_prompts": true
}
```

| Setting | What it does |
|---|---|
| `gates` | For each kind of risky action: `ask` (pause and explain), `deny` (refuse) or `off` (just record it). |
| `allow` | Regular expressions for commands that never pause (they are still recorded). Keep them narrow. |
| `rules` | Your own patterns that put a command in a category, e.g. anything mentioning your production database. |
| `protected_branches` | Pushes to these are called out in the pause message. |
| `secret_files` | Extra file names to treat as secrets (added to the built-in list: `.env`, keys, credentials…). |
| `teach` | Tell the agent when a command or option is new to this person. |
| `proof_check` | Send the agent back when it claims done/fixed/tested with no check after its last change. |
| `record_prompts` | Keep the first 160 characters of each request in the ledger (secrets blanked). |

Teams: commit `.countersign.json` so everyone gets the same rules, and review changes to it like code.
