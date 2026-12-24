# Security

Countersign stands between an AI agent and your computer, so a way past it is a security problem for
everyone who relies on it. Please report those privately.

## How to report

Use GitHub's private report form: **[Report a vulnerability](https://github.com/Musaddik1909/countersign/security/advisories/new)**
(or the **Security** tab, then **Report a vulnerability**). Only the maintainer can see it.

Please include:

- the Countersign version (`python bin/countersign.py --version`) and the agent or browser you used
- the exact command, file or text that got past it, and what it did
- what you expected Countersign to do (pause, record, blank a secret)

Leave out real keys, passwords and personal data. Made-up values work just as well.

## What counts

- a destructive, secret-reading or data-sending step that runs without a pause
- a secret that reaches the record, a receipt or an export
- a change to the record that `countersign verify` doesn't notice
- the browser extension letting a key, card number, Aadhaar, PAN or GSTIN through, or sending anything off
  your computer

Countersign is not a sandbox, and the README lists the limits it already knows about
([Honest limits](README.md#honest-limits)). A new way around one of those is still worth reporting.

## What happens next

You'll get a reply. Once a fix is out, the miss is described in the README
like every earlier one (the [red-team rounds](README.md#red-team-tests-what-it-doesnt-know) show how), with
credit to you if you want it.
