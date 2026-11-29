# Receipt examples

Receipts are short. The test: could the person, reading only the receipts, explain to a colleague what the
agent did and why? Each example below shows the situation and the receipt that fits it.

## A batch of lookups for one purpose

Situation: three quick reads to find where the login check lives.

> **Ran** `grep -rn "function login" src/` and opened two matches · read-only — Why: to find where the password is checked · Saw: it's in `src/auth.php`, line 42; the other match is an old copy nobody uses · So: changing `auth.php` only.

## A change, with its undo

> **Ran** `git commit -m "Check password length"` · changes files — Why: to save a checkpoint before the bigger change · Saw: 1 file, 6 lines · So: moving on to the sign-up form. **Undo:** `git reset --soft HEAD~1` (keeps your edits)

## A failure

> **Ran** `npm test` · runs a program — Why: to check the fix · Saw: it failed before any test ran, because the `jest` tool isn't installed on this computer · So: installing it as a development tool (`npm install --save-dev jest`) and running the tests again.

Avoid: "Command failed with exit code 1." That names the symptom, not the problem.

## A risky step, before the pause

Say it before you run it, so the pause the person sees makes sense:

> Next I need to delete the old `build/` folder (about 1,200 generated files) so the new build starts clean. It isn't in git, so the deletion can't be undone, but the build recreates everything. Countersign will ask you to confirm.

If they decline:

> Understood, I'll leave `build/` alone. The new build will still work, but old files may linger in it; you can delete the folder yourself later.

## A first-time option (the hooks flagged it as new)

> **Ran** `git log --oneline -5` · read-only — `--oneline` shows each commit on one line, `-5` only the last five — Why: to check nobody else changed this file today · Saw: your last commit is from yesterday · So: safe to edit.

## Proof at the end

With evidence:

> The fix works: I ran the test suite after the change (`pytest -q`): 14 passed, 0 failed, including the new test for empty passwords.

Without a way to check:

> I've changed the email template, but I couldn't send a real email from here, so it is **not verified yet**. To check: open Admin → Email Marketing, send a test to yourself, and look at the button.

## Session receipt (end of a task that changed things)

> **Session receipt**
> - Changed: `src/auth.php` (password length check), `tests/test_auth.py` (2 new tests). Committed as "Check password length".
> - Checked: `pytest -q` → 14 passed, after the last change.
> - Needs you: nothing pushed; run `git push` when you're happy.
> - Undo: `git reset --soft HEAD~1` brings back the uncommitted state.
> - Full record: `countersign.py report --open`

## Words to use for risk

| Label | Meaning for the person |
|---|---|
| read-only | looks, changes nothing |
| runs a program | runs code; usually harmless, depends on the program |
| changes files | edits, creates, moves or deletes single files on this computer |
| downloads or installs | fetches from the internet or installs software |
| reaches beyond this computer | pushes, deploys, posts or emails: other people or systems see it |
| touches secrets | reads or moves passwords, keys or tokens |
| changes Countersign itself | edits its rules or records |
| sends local files out | uploads files from this computer somewhere else |
| destructive | deletes or overwrites in a way that is hard or impossible to undo |
