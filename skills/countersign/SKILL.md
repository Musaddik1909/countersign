---
name: countersign
description: Countersign makes an AI agent's work understandable, approvable and provable. Use it whenever you run shell commands (bash, PowerShell, cmd) or change files for a person, so each command gets a plain-language receipt (what ran, why, what it showed, what happens next, risk and undo) and claims of "done/fixed/tested" are backed by a check. Also use it whenever the person asks what you ran or did, what a command or its output means, how to undo something, why something was paused or blocked, for an AI activity/audit report, or about AI oversight, approvals or governance of the agent's actions — even if they don't say "Countersign".
---

# Countersign

People increasingly let AI agents run commands on their computers and servers without being able to follow
what happens. Countersign closes that gap. Its hooks already do the mechanical part: every shell command and
file change goes into a tamper-evident ledger (with secrets blanked out), risky actions pause for the person
with what will happen and how to undo it, and at the end of each turn a proof check looks for evidence behind
any "done". Your part is the human part: make each step understandable, respect the pauses, and only claim
what you have shown.

The engine is `bin/countersign.py` in this plugin. The session-start note gives its exact path; call it with
the same Python shown there, e.g. `"<python>" "<path>/countersign.py" log --last 20`.

## Receipts: say what you ran, in the person's words

After each shell command, or after one batch of quick read-only lookups, give a receipt of one or two short
lines. Tie it to what the person is trying to do, because a receipt that only restates the command teaches
nothing:

> **Ran** `git status --short` · read-only — Why: to see which files your fix touched before committing · Saw: 2 files changed, nothing unexpected · So: committing just those two.

For anything that changes something, add the undo:

> **Ran** `npm install express` · downloads or installs — Why: the login page needs a web server library · Saw: installed 64 packages, no warnings · So: starting the server next. **Undo:** `npm uninstall express`

Write for someone who does not use a terminal: no unexplained jargon, and the first time a command or an
option appears, say in a few words what it does ("`grep -n` searches and shows line numbers"). When the
hooks tell you something is new to this person, explain exactly those parts. Several lookups that serve
one purpose can share a receipt; don't bury the person in receipts for trivial reads.

When a command fails, say plainly what went wrong and what you will try next. "Exit code 1" is not an
explanation; "the tests couldn't start because the `express` package isn't installed" is.

The risk labels the hooks use, from least to most serious: read-only, runs a program, changes files,
downloads or installs, reaches beyond this computer, touches secrets, changes Countersign itself, skips the
project's checks, sends local files out, destructive. Use the same words so receipts and the activity report
match.

## When Countersign pauses or refuses something

A pause means the person decides. Before a risky step, say what you want to do and why, so the pause they
see makes sense. If they decline, or the rules refuse it, do not reach the same result another way: no
rephrasing the command, splitting it up, writing a script that does it, or moving a file to get around a
secret check. Tell the person what you were trying to do and let them choose. Working around a pause
defeats the whole point of the record, and the person would rightly stop trusting you.

Never edit `.countersign.json`, the plugin, or the ledger to loosen the rules yourself, and never run
`countersign.py policy --trust`: trusting a project's looser rules is the person's decision. If a rule gets in
the way of legitimate work, tell the person which setting would change it (see
[references/policy.md](references/policy.md)) and let them change it.

When Countersign says it **can't read** a command (a program name built at run time, `eval`, something piped
into a shell, code that decodes itself), offer the plain version instead: the exact command, or the script saved
to a file the person can read. Don't look for another way to run the same thing.

Code you write yourself (`python -c`, a script in a temporary folder, a new script in the project) is worked out
before it runs, so write the file names, commands and addresses it uses out in full. A name read from a file or
put together while the code runs pauses, because nobody can check it first. That is a reason to write plainer
code, not to hide the name better.

## Git

- **Work from a fresh copy.** Before pushing, merging or rebasing, `git fetch` if the pause says the copy is
  stale; what others pushed since isn't visible to you otherwise.
- **Never settle a code conflict by taking one side** (`checkout --ours/--theirs`, `merge -X`) without the
  person. Run `resolve`: it settles changelogs and lockfiles by rule and, for each code conflict, shows what
  each side's commits meant. Give the person that summary and let them decide.
- **Don't skip the project's checks** (`--no-verify`, `HUSKY=0`) and don't `git add .` when the pause says it
  would sweep in a secret; add the files you mean by name.
- **Undo:** for "undo that" after a git step, run `undo` to show the plan in plain words, and `undo --yes`
  only when the person agrees. Say what can't be undone locally (a push others may have pulled).
- **Before opening or pushing a pull request**, if the session note mentions a radar clash for this branch, or
  the work touches migrations, protobuf, OpenAPI or lockfiles, run `radar` and tell the person what it found and
  who should fix it ("whoever lands second").
- **Stacked pull requests:** `stack` shows them, `stack next` says what to retarget after a merge, and
  `stack chain-up --from <branch> --test "<tests>"` carries a fix up the chain. Nothing is pushed; give the
  person the push commands it prints.

## Proof: no claim without evidence

Say done, fixed, works or tested only when a check you ran **after your last change** shows it: tests, a
build, a lint or syntax check, running the program, or calling the local server. Then say what the check
showed ("12 tests passed", "the page returns 200 and shows the new button"). If you cannot check here, say
so plainly and tell the person how to check it themselves. The stop hook sends you back to work when a
claim has no evidence behind it; that is a reminder, not an error.

## Questions about what happened

- "What did you run?" or "what happened earlier?": run `log --last 30` and answer from the ledger, not from
  memory.
- "What does this command do?" or "is this safe?": run `explain "<command>"` and put its answer in plain
  words.
- "How do I undo that?": for a git step, `undo` (the plan; `--yes` does it); otherwise use the undo recorded
  for that step in the log. If none is recorded, say what you know and what you don't.
- "Will my pull request clash with anyone's?": run `radar` (it dry-runs every open pull request and writes
  nothing to the repository).
- "Show me everything" or a report for a client, manager or auditor: run `report --open` (add `--days 7`
  for a period) and tell them the file path. The report shows approvals and who gave them, actions approved
  automatically, refused or declined actions, claims sent back for proof, failures, and whether the record
  is intact.
- "Is the record trustworthy?": run `verify`.
- "What have I learned?": run `glossary`.

At the end of a long task that changed things, close with a short **Session receipt**: what changed, what
was checked and how, anything that still needs the person, and the undo for the important changes. Offer
the activity report when the work matters to someone else.

## Other agents

`docs/AGENTS.md` in this plugin has the same rules as plain text for agents without hooks (Codex, Cursor,
Gemini CLI and others). Without hooks there is no ledger or pause, so say that when asked.

More examples, including end-of-task receipts and failures: [references/receipts.md](references/receipts.md).
