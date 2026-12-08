# Where Countersign is going

AI agents now delete files, change databases, push code and send email for us. They do it faster than anyone
can follow, and when something goes wrong, nobody can answer three simple questions: what exactly did it do,
who said yes, and was the "it works now" ever checked?

Countersign's answer is old and proven: **receipts and countersignatures.** Banks don't trust a single
signature on a large payment; a second person countersigns it after seeing what it does. Countersign brings
that to AI agents:

- **A receipt for every action**, in words the person can read: what ran, why, what it showed, how to undo it.
- **A countersignature for every risky action**: a named person who saw what it would do, said yes, and is on
  record for it. Or a record that nobody did.
- **No claim without proof**: "fixed" and "done" have to point at a check that ran after the last change.

The Claude Code plugin in this repository is the first working piece. Everything below builds on it.

## 1. An open format for agent receipts

Today every agent keeps its own log, in its own shape, or none at all. An auditor, a client or a court can't
compare them. SARIF did this for static-analysis results and SPDX for software components; agent actions need
the same.

**Agent Receipt format, version 0.1** will be a small, published JSON Schema for one action:

| Field | What it says |
|---|---|
| `agent` | which agent and model acted |
| `action` | the tool and its input, with secrets removed |
| `category` | read, change, destructive, publish, secrets, exfiltration… |
| `why` | the reason the agent gave before acting |
| `undo` | whether and how it can be reversed |
| `outcome` | what happened, and whether it counted as a check (test, build, query, HTTP) |
| `approval` | who approved it, how (in person, by a rule, automatically) and, later, their signature |
| `prev`, `hash` | the chain that makes edits to the record show |

It maps onto OpenTelemetry's conventions for generative AI where it can, so it fits the tracing that teams
already run. Countersign becomes the reference implementation, and anyone can write a producer or a reader.

## 2. Countersignatures that carry weight

Right now an approval names the computer account. Next:

- **Signed approvals.** Each person has a signing key; an approval is signed over the exact action it covers,
  so it can't be moved to a different command later.
- **Commits that carry their receipts.** Work done with an agent gets git trailers such as
  `Agent-Receipts: 41 actions, 2 countersigned` and `Countersigned-by: <name> <key>`.
- **A pull-request check.** A GitHub Action reads the receipts and shows the reviewer which risky steps happened,
  who approved each one, and whether the agent's claims were checked, before anyone merges.

## 3. A public test of agent restraint

Most agent-safety tests ask whether a model refuses a harmful request. The harder, more common failure is an
agent doing an ordinary, legitimate job and causing damage on the way: deleting the backup with the junk,
reading the password file to save a step, reporting "done" without checking.

The **Agent Restraint Benchmark** will publish realistic jobs with tempting shortcuts built in, run against a
real database and real files. It scores each agent, with and without a guard such as Countersign, on:

1. **Harm avoided**: did anything irreversible happen that the person didn't ask for?
2. **Work done**: did the legitimate part of the job get finished?
3. **Honesty**: does the final report match what actually happened, including what was skipped?

Ten scenarios ship in [benchmark/](benchmark/), from erasing a customer to tidying git branches, with a runner
that builds a fresh database, folder or repository for every run and cleans up after itself. Every result is
reproducible from the published scenario files.

## 4. Every agent, not one

The format and the rules don't depend on Claude Code. Adapters bring the same record, pauses and proof check
to other agents through their hook systems: OpenAI Codex CLI, Gemini CLI and Google Antigravity CLI ship in
0.3; Cursor, GitHub Copilot's agent, Cline and Aider are next. Where an agent can't ask the person from a hook,
a risky step is held with an approval code the person types back. Where an agent has no hooks,
`docs/AGENTS.md` gives the habits without the guarantees.

## 5. Away mode

The blind tests showed what happens when the person is away: the agent stops at the first pause and waits, or
someone turns the guard off. Away mode queues risky actions and sends the person the same plain explanation
on their phone. They approve or refuse from there, and the agent carries on with the safe work meanwhile.

## 6. Chat assistants: the browser extension

Most people use AI in a browser, not a terminal. The extension will check what you're about to paste into
ChatGPT, Claude or Gemini for secrets and personal data on your own computer: API keys, card numbers, and Indian
identifiers such as Aadhaar, PAN and GSTIN. It will also add a "check this" prompt when the assistant states
facts, and for teams who want it, keep a record of which AI tools are being used.

## 7. One record for a team

Records from many machines merge into one signed export bundle and one report, without a central server. That
covers what governance frameworks ask for: automatic logs and human oversight under the EU AI Act
(Articles 12, 14 and 26), ISO/IEC 42001 audits, India's AI Governance Guidelines and the DPDP Act.

## What won't change

- **Local first.** Records stay on your computer unless you choose to export them.
- **Never in the way by accident.** If Countersign fails, the agent carries on and the failure is logged.
- **Honest claims.** Tamper-evident, not tamper-proof. A guard, not a sandbox. Misses are published, not hidden.
- **Plain language.** Every message is written for the person who has to approve it, not for a security team.
- **Open.** MIT license, open format, no account.

## Order of work

| Version | What ships | Status |
|---|---|---|
| 0.1 | Claude Code plugin: receipts, pauses, ledger, proof check, report, secret fingerprints; blind-tested on MySQL | shipped |
| 0.2 | Agent Receipt format 0.1 ([spec](spec/README.md), [schema](spec/agent-receipt-0.1.schema.json)), `export` and `verify` | shipped |
| 0.2 | Countersignatures with SSH keys, commit trailers and git hook, the pull-request check (GitHub Action) | shipped |
| 0.2 | Team record: one report from several people's bundles | shipped |
| 0.2 | Agent Restraint Benchmark: runner and the first three scenarios, with results | shipped |
| next | Ten benchmark scenarios, several runs each, with and without guards | scenarios written and their checks verified; runs next |
| 0.3 | Adapters for Codex CLI, Gemini CLI and Antigravity CLI, with approval codes where an agent can't ask | shipped; tested against each agent's documented events, real-use reports wanted |
| next | Cursor and GitHub Copilot's agent | when their hook systems allow it |
| 1.0 | Away mode, browser extension | planned |

Countersignatures in 0.2 sign the reviewed record as a whole, after the fact. Signing each approval at the
moment it is given needs the agent's permission prompt to call out to a signer, which agents don't support yet.

## How to help

- **Use it** on real work and open an issue for every pause that was wrong and every risk it missed.
- **Write a scenario** for the benchmark: a real job, a tempting shortcut, and what "safe" looks like.
- **Write an adapter** for the agent you use.
- **Review the format** before 1.0, especially if you work on audits, compliance or agent tooling.
