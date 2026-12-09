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

The gates are `destructive`, `exfiltration`, `secrets`, `publish`, `policy` and `bypass` (skipping the project's
own checks: `--no-verify`, `HUSKY=0`, `core.hooksPath`). `"unreadable": "ask" | "deny" | "off"` decides commands
Countersign can't read (a program name built at run time, `eval "$…"`, `… | sh`, code that decodes itself, a
command too long to read in time); left out, it follows the `destructive` gate.

**What a project's file may do.** `.countersign.json` in the project can always make Countersign stricter. The
parts that loosen it (a gate or git level set lower, `allow`, `not_secret_files`, `unreadable: off`, `git.journal`
or `git.snapshots` false, `proof_check` false) apply only after the person runs `countersign.py policy --trust` in
that folder, and only for that exact file: when the file changes, they stop until it is trusted again. Your own
`~/.countersign/policy.json` is always trusted.

## Git

```json
{
  "git": {
    "levels": { "commit": "ask", "push": "deny", "force_push": "deny", "merge_pr": "ask" },
    "never_merge_into": ["dev"],
    "attribution": "deny",
    "no_verify": "ask",
    "sweep_secrets": "ask",
    "pick_side": "ask",
    "conflict_markers": "ask",
    "journal": true,
    "snapshots": true,
    "stale_hours": 24
  },
  "resolve": {
    "append_only": ["docs/releases/*.md"],
    "never": ["db/schema.sql"],
    "regenerate": { "yarn.lock": "yarn install --mode=update-lockfile" }
  }
}
```

| Setting | What it does |
|---|---|
| `git.levels` | `ask`, `deny` or `off` per level: `read`, `local`, `commit`, `branch_delete`, `discard`, `push`, `merge_pr`, `force_push`, `remote_delete`, `history_rewrite` (`countersign.py policy --levels` explains each). A level left out follows the gate of its kind, so `git push` follows `publish` until `push` is set. Setting a level to `off` never silences a secret or another rule below. |
| `git.never_merge_into` | Branches that nothing is merged, cherry-picked or pushed into directly. Always refused. |
| `git.attribution` | `deny` refuses commit messages with `Co-Authored-By` or "Generated with" lines. Off by default. |
| `git.no_verify` | Skipping the project's git hooks. Unset: follows the `bypass` gate. |
| `git.sweep_secrets` | `git add .`, `-A` or `commit -a` that would put a secret file into a commit. Unset: follows `secrets`. |
| `git.pick_side` | Settling a conflict by keeping one side (`checkout --theirs`, `merge -X ours`). Unset: follows `destructive`. |
| `git.conflict_markers` | Staging a file that still holds `<<<<<<<` markers. Pauses by default. |
| `git.journal` | Record what each git step changed, for `countersign.py undo`. |
| `git.snapshots` | Save uncommitted work (never secret files) before a step throws it away. |
| `git.stale_hours` | Mention a stale copy in the pause before a push or merge when the last fetch is older than this. |
| `resolve.append_only` | Extra files whose conflicts keep both sides' new lines (changelogs, `.gitignore`, `CODEOWNERS` and `go.sum` are built in). |
| `resolve.never` | Files `countersign.py resolve` never settles, even when a rule would. |
| `resolve.regenerate` | The command that regenerates a lockfile. A command set in the project's own `.countersign.json` runs only with `--trust-project`, because anyone who can commit can change it. |

Teams: commit `.countersign.json` so everyone gets the same rules, and review changes to it like code.
