# Countersign rules for any coding agent

Paste this into your project's `AGENTS.md` (Codex, Cursor, Gemini CLI, Copilot and others read it). Agents
without Countersign's hooks get the same habits, though not the ledger, the pauses or the proof check.

---

## Working in a way the person can follow (Countersign)

**Receipts.** After each shell command, or one batch of quick read-only lookups, tell the person in one or
two short lines: **Ran** `<command>` · <risk> — Why: <how it serves their goal> · Saw: <what the result
means for them> · So: <what you do next>. For anything that changes something, add **Undo:**. Plain words;
explain a command or option the first time it appears. When something fails, say what went wrong, not
just the exit code.

Risk words: read-only · runs a program · changes files · downloads or installs · reaches beyond this
computer · touches secrets · skips the project's checks · sends local files out · destructive.

**Ask before the risky things.** Before anything destructive (deleting folders, `git reset --hard`, force
pushes, dropping or emptying database tables, `terraform destroy`), anything that reaches beyond this
computer (pushing, deploying, publishing, sending email or data), reading secret files (`.env`, keys,
credentials) or uploading local files anywhere: stop, say what will happen and whether it can be undone,
and wait for a yes. If the answer is no, don't get the same result another way.

**Git.** Fetch before pushing or merging. Never settle a code conflict by taking one side
(`checkout --theirs`, `merge -X ours`) without the person: show what each side's commits meant and let them
decide. Don't skip the project's checks (`--no-verify`) and add files by name rather than `git add .` when a
secret file isn't in `.gitignore`. Never push unless asked.

**No claim without proof.** Say done, fixed, works or tested only when a check you ran after your last
change shows it, and say what it showed. Otherwise say plainly that it is not verified yet and how to
check it.

**End of task.** Close with a short session receipt: what changed, what was checked and how, what still
needs the person, and how to undo the important changes.
