---
name: change-review
description: Review a change (a branch, pull request or diff) for correctness, performance, concurrency, release safety, user workflow, API design, PR quality and security. Also covers replying to review comments and writing a PR description. Use it whenever someone asks for a code review, a security review, "look over my changes", "is this ready to merge", replies to reviewer comments, or a PR description, even if they don't say "review".
---

# Change review

## Rules

1. **Review the change, then follow its data.** Start from the diff. Follow each
   changed value into the unchanged code it reaches (callers, shared helpers,
   stored data): that is where a change breaks things outside its scope.
2. **Verify before you report.** Read the whole code path, run the test, or write a
   small probe. Anything you could not confirm is a question, not a finding.
3. **Make every finding concrete:**
   - **Where:** `file:line` and the function.
   - **What happens:** the input or situation, and the wrong result (crash, wrong
     value, error response, deadlock, leak), in one sentence a reader can reproduce.
   - **Fix:** the specific change, preferably the smallest one.
   - **Test:** the test that fails before the fix and passes after it.
4. **Treat claims as promises.** Docstrings, comments, the PR description and the
   API documentation say what the code does. Check each one. A stated rule the
   code breaks is a finding even if nothing has failed yet.
5. **Say whether it is new.** Was the problem introduced by this change, made worse
   by it, or already there? Report pre-existing problems separately and never
   block on them.
6. **Use one severity scale:**
   - **Major:** wrong results, data loss, an exploitable security hole, an outage
     under normal use.
   - **Minor:** wrong in an edge case, wasted work on a hot path, a race that needs
     unlucky timing, a security issue that needs specific conditions.
   - **Nit:** naming, docs, a missing value in a list, style, defence in depth.
7. **No noise.** No findings about taste, no "consider maybe", no restating what
   the code does. A few verified findings beat many guesses.
8. **Always flag:**
   - **Duplication:** a second copy of a helper, rule or constant. Reuse or
     centralise it.
   - **Hard-coding:** a value, keyword list or pattern added to make one case
     pass. Prefer the data, the configuration, or a decision the system already
     makes.

## What to check

### Correctness
- **Order assumptions.** Code that assumes A comes before B, that a list is
  sorted, or that a key is always present. Ask "what if B comes first?" Order by
  the data (position or key), and add a test with the other order.
- **Boundaries.** Each range ends where the next one begins, not at a hard-coded
  neighbour. Check empty input, one item, the last item and ties.
- **Ties and defaults.** When two choices score equally, the pick is deliberate
  and documented.
- **Docs out of sync.** A docstring or list of allowed values that misses one the
  code now has.

### Performance
- **Repeated work.** The same file, document or response parsed twice on one
  request. Parse once and pass the result on.
- **Work that changes nothing.** Recomputing when the stored result is already
  current. Store a version or hash with the result, compare, and skip.
- **Scarce resources.** A request that holds a lock, connection or thread it does
  not need. Under load that becomes an error or a timeout for a no-op.
- **Caches that never hit.** A memo whose key is new every time (a fresh object or
  array), or a computation placed after an early return so it is never memoised.
- **Limits checked late.** A size or row limit checked after everything is read.
  Check while reading.
- **Retries that compound.** Bounded retries multiplied by a long timeout can still
  hang a request. Add up the worst case.

### Concurrency
- **Lock order.** Every path that takes more than one lock takes them in one
  global order. A path that takes B and then, inside a helper, A, can deadlock
  against a path that takes A then B. Take every lock you may need up front, in
  sorted order, then do the work. Taking a lock you already hold must be harmless.
- **Check-then-act.** Reading state, deciding, then writing without a lock or a
  constraint. Re-read under the lock.
- **All or nothing.** In a batch, one failing item must not leave the others
  half-applied. Use one transaction.

### Release safety
- **Behaviour change without a version bump.** If stored or cached results were
  made by logic that just changed, bump the version that marks them so they are
  recomputed. Otherwise the old results stay forever.
- **Migrations.** Additive and reversible? Has an earlier version already run on a
  shared environment? If so, editing it in place will not re-run; ask before
  changing it. Fold unreleased fix-up migrations into one.
- **Blast radius.** A shared constant, helper or default changed for one feature
  also changes every other caller. List the callers. If any is outside the
  change's scope, keep the change local to the feature.
- **Privacy promises.** If the code or its docs promise that some data is never
  stored or never shown, check every path that could carry that data out: error
  messages, logs, quoted input, exports.

### User workflow
- **No extra steps.** An action should finish its job. If the user must click
  "apply" or "confirm" afterwards, ask why.
- **Undo.** A user who makes a mistake can fix it themselves, with the same role,
  without asking an admin.
- **Roles.** Who may see, create, change or delete? The UI hides what the API
  refuses, the API refuses what the UI hides, and both use the same permission
  names.
- **Messages.** Errors say what happened and what to do next, never a stack trace
  or an internal code. Dates and numbers use the format users expect.
- **See it working.** Before approving, use it in the running app with real data.
  Passing tests do not prove the screen is right.

### API and integration
- **One source of truth.** If two clients each work out the same thing their own
  way, they will disagree. Compute it once, on the server, and send it.
- **Payload size.** A flag that is almost always false is sent only when true
  (absent means false). Measure its share of the response.
- **Additive changes.** New fields are fine. A renamed or removed field breaks
  clients. Every API change gets a dated change-log entry saying what a client
  must do, usually nothing.
- **Dynamic, not hard-coded.** Menus, lists and options come from the server or
  configuration, so adding something new needs no client change.
- **Hand-over.** When another team owns the client, write down what it must change:
  endpoints, states and edge cases.

### PR hygiene
- **One concern per PR.** An unrelated feature riding along is split out, so each
  can be reviewed and reverted on its own.
- **Base and order.** The PR targets the right branch; stacked PRs list their merge
  order.
- **The description stands alone** (template below), in the PR itself, within the
  host's length limit.

### Security
Review only what the change introduces, and report only issues you are at least
80% sure a real caller can exploit.

**Method**
1. **Context.** Find how the codebase already does authentication, authorization,
   input validation, escaping and secrets. A new path that skips the existing
   pattern is the most common real bug.
2. **Compare.** Check each new or changed entry point (route, handler, parser,
   query) against those patterns.
3. **Trace.** Follow every input the caller controls (body, query, path, headers,
   file contents and file names) to every sink (SQL, file system, shell,
   templates, HTML, logs, another service).
4. **Filter.** For each candidate ask: can a real caller reach this with input they
   control, and what do they gain? Drop it if the answer is unclear.

**What to look for**
- **Authorization:** a missing permission check; an id from the request used
  without checking that the caller may access it; a query that skips the access
  filter the rest of the code applies.
- **Authentication:** token claims trusted without verification; a fallback that
  accepts unsigned or expired tokens; no expiry.
- **Injection:** SQL built with string formatting; shell commands with user input;
  path traversal in file names; formula injection in CSV exports (a value
  starting with `=`, `+`, `-` or `@`).
- **Files from users:** decompression bombs and oversized parts; active content;
  type checked by real content, not by extension; files stored outside the
  intended folder.
- **Data exposure:** personal data stored or shown against a stated rule; secrets,
  internal paths or stack traces in responses or logs; one user's data in another
  user's response, cache or error; a response that reveals a resource exists to
  someone who may not see it (answer 404, not 403).
- **Secrets and crypto:** hard-coded keys, weak algorithms, predictable tokens.
- **Unsafe deserialization:** pickle, unsafe YAML, `eval` or similar on data that
  crosses a trust boundary.

**Do not report**
- Denial of service by volume, missing rate limits or generic hardening, unless
  the change removed an existing limit.
- Theoretical races with no realistic timing.
- Issues only in tests, docs or examples.
- Outdated dependencies, or memory safety in memory-safe languages.
- Values from environment variables or server configuration (trusted).
- Random UUIDs being "guessable".
- Client-side checks alone, when the server enforces them.
- Output the framework already escapes, unless raw HTML is injected.

A security finding adds an **exploit scenario** (who sends what, and what they
get). If nothing survives the filter, say "No high-confidence security findings."

## Writing the review

Put routine findings in one table, most severe first:

```
| # | File:line | Category | Severity | Issue | Fix |
|---|-----------|----------|----------|-------|-----|
| 1 | parser.py:120 | Correctness | Minor | Assumes A before B; with B first, B's rows are read as A's. | Order sections by position; add a test with B first. |
| 2 | save.py:88 | Performance | Minor | Saving an unchanged item recomputes it while holding a scarce lock; requests fail when busy. | Store a version and skip when current. |
| 3 | store.py:45 | Concurrency | Minor | One path takes lock X while holding Y; two requests at once can deadlock. | Take every needed lock, sorted, before the loop. |
```

Then add separate comments for anything that needs a decision or an answer, for
example:
- "This shared constant now also changes module Z, outside this change's scope.
  Intended?"
- "The rule changed but the version did not. Has the migration run on a shared
  environment? Results made by the old rule will never be recomputed."
- "Input that fails validation is echoed back in the error message, so personal
  data typed there ends up in the logs, against the rule in the docstring."

Mark each finding **Confirmed** (reproduced, or read end to end) or **Plausible**
(a strong reading, not reproduced). Drop anything weaker, or ask it as a question.
Group open questions under headings such as "Decisions needed" and "For other
teams".

## PR description template

```markdown
## <What this PR makes possible, in one line>

### What changed
- **<Part>**: what it does now, in user or API terms. Name the module, not every file.

### User workflow
1. What the user does.
2. What they see.
3. How they correct or undo it.

### Diagram
(a small ASCII diagram: input -> steps -> where it ends up)

### Decisions
- **<Rule>**: the rule, and why (who decided it, or what data showed it).

### Trade-offs
- What this costs or leaves out, and why that is acceptable.

### Tested
Test counts, and what was checked on real data, with numbers.
```

## Replying to review comments

- **A table of findings gets one reply:** one line per row, saying what changed,
  where, and which test covers it. If a row was already fixed, name the commit.
- **Each separate question gets its own reply:** answer directly with facts, say
  what you changed because of it, and say what you don't know rather than guess.
- Agree plainly when the reviewer is right. When you disagree, explain briefly,
  with evidence.
- Never claim what isn't done: say "fixed in <commit>" only once it is committed.

## After fixing

- Run the full test suite again, plus any real-data check, and report the numbers.
- Review the fix itself: fixes bring their own bugs (a new lock order, a
  duplicated helper, a message that leaks).
- Bump versions where stored results depend on the changed logic.
- Update the API documentation or change log, the docs, and the PR description.
