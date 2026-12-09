# Agent Receipt format, version 0.1

A small, open format for recording what an AI agent did on a person's behalf, who approved the risky parts,
and whether its claims of "done" were checked. Any tool can write it or read it. Countersign is the
reference implementation; the JSON Schema is [agent-receipt-0.1.schema.json](agent-receipt-0.1.schema.json).

## Receipts

A **receipt** is one JSON object. Its `type` says what happened:

| `type` | Meaning | Key fields |
|---|---|---|
| `session` | an agent session started | `source`, `mode` (the agent's permission mode) |
| `turn` | the person asked for something | `asked` (the start of the request, secrets removed; optional) |
| `action` | the agent ran a command or changed a file | `tool`, `command`, `why`, `risk`, `what`, `undo`, `ok`, `exit`, `output`, `changed`, `files`, `evidence`, `approval` |
| `gate` | a risky action was paused for a person (`decision: ask`) or refused by the rules (`deny`) | `risk`, `why`, `undo`, `command`, `reason_shown` |
| `declined` | a paused action never ran | `command`, `by` |
| `proof` | the agent claimed success; was it backed by a check? | `outcome` (`backed`, `said unverified`, `challenged`), `claim`, `evidence` |
| `countersign` | a person reviewed the record and signed it | `statement`, `signature`, `public_key`, `key` |

Every receipt also has `ts` (ISO 8601 time with offset), `session`, `prev` and `hash`.

`risk` is one of `read`, `run`, `change`, `network`, `publish`, `secrets`, `policy`, `bypass` (skips the
project's own checks), `exfiltration`, `destructive`. An action that went ahead after a pause carries
`approval.by`: a named person, or `automatic (permission mode: …)` when no person was asked.

Optional, added in 0.1 without changing the fingerprint rule: `rule` on actions and gates (the rule that let
it run, paused or refused it, and where that rule comes from); and on git steps `git_level` (how reversible the
step is), `git` (each ref's value before and after, HEAD, the stash, and snapshots of uncommitted work the step
threw away, so a tool can undo it) and `undo_of` (the receipt an undo reversed); and `unknown` on actions
(programs the producer has no rules for, so a reader knows what went unchecked).

**Secrets must be removed before a receipt is written**, because the fingerprint covers its content and
can't be recomputed after an edit.

## Fingerprints

Receipts form a chain. Each one's `hash` is:

```
hash = hex( SHA-256( prev + canonical(receipt without "hash") ) )
```

- `prev` is the previous receipt's `hash` as 64 lower-case hex characters; the first receipt in a record
  uses 64 zeros.
- `canonical` is the receipt as JSON with keys sorted, no whitespace (separators `,` and `:`), and
  non-ASCII characters written as UTF-8 rather than escaped. In Python:
  `json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))`.
- `prev + canonical` is encoded as UTF-8 before hashing.

Editing, removing, inserting or reordering any receipt breaks every fingerprint from that point on. This
makes the record **tamper-evident, not tamper-proof**: someone with write access could rebuild the whole
chain. Bundles that leave the computer (a pull request, a client, a signed countersignature) pin it.

## Bundles

A **bundle** is a contiguous run of receipts cut from one record, plus where it sits:

```json
{
  "format": "agent-receipt/0.1",
  "generator": { "name": "countersign", "version": "0.2.0" },
  "exported_at": "2026-11-29T12:00:00+05:30",
  "project": { "name": "shop" },
  "agent": { "name": "claude-code" },
  "record": { "intact": true, "entries": 212 },
  "range": { "first": 180, "last": 212, "count": 33, "anchor": "<prev of the first>", "head": "<hash of the last>" },
  "receipts": [ … ]
}
```

To verify a bundle:

1. `format` is `agent-receipt/0.1`.
2. Starting from `range.anchor`, each receipt's `prev` equals the running fingerprint, and its `hash`
   equals the fingerprint computed as above. The running fingerprint becomes that `hash`.
3. After the last receipt, the running fingerprint equals `range.head`.
4. Every `countersign` receipt passes the check below.

Readers must ignore fields they don't know. Unknown fields are still covered by the fingerprint.

## Countersignatures

A countersignature says: "I reviewed this record up to here." It uses SSH signatures, the same mechanism
git uses for signed commits, so people sign with keys they already have.

The `statement` is:

```json
{
  "format": "agent-receipt/0.1", "kind": "countersignature", "project": "shop",
  "head": "<hash of the last receipt reviewed>", "entries": 212, "session": null,
  "signer": "asha@example.com", "signed_at": "2026-11-29T12:05:00+05:30",
  "says": "I reviewed this record of AI agent activity and countersign it.",
  "summary": { "actions": 41, "paused": 3, "approved_by_person": 2, … }
}
```

The signer signs `canonical(statement)` (as above, UTF-8) in the namespace `agent-receipt@countersign`:

```
ssh-keygen -Y sign -f ~/.ssh/id_ed25519 -n agent-receipt@countersign < statement.json > statement.sig
```

The receipt stores the armored `signature`, the signer's `public_key` (`ssh-ed25519 AAAA…`) and its `key`
fingerprint. A verifier:

1. checks that `statement.head` is the `hash` of a receipt earlier in the same bundle;
2. checks the signature against the embedded public key (this proves the key signed exactly this statement);
3. to trust the signer, checks it against an `allowed_signers` file the team controls, in the same format git
   uses: `ssh-keygen -Y verify -f allowed_signers -I <signer> -n agent-receipt@countersign -s statement.sig < statement.json`.

## OpenTelemetry

Where a team already traces its agents, an `action` receipt maps onto the OpenTelemetry semantic
conventions for generative AI like this:

| Receipt | OpenTelemetry |
|---|---|
| `action` | a span named `execute_tool {tool}` |
| — | `gen_ai.operation.name` = `execute_tool` |
| `tool` | `gen_ai.tool.name` |
| `tool_use_id` | `gen_ai.tool.call.id` |
| `session` | `gen_ai.conversation.id` |
| the producing agent | `gen_ai.agent.name` |
| `ts` | span start time |
| `ok: false`, `exit` | span status `ERROR`, `error.type` |
| `risk`, `approval.by`, `evidence`, `hash` | `agent_receipt.risk`, `agent_receipt.approved_by`, `agent_receipt.evidence`, `agent_receipt.hash` |

The receipt stays the record of truth: traces are sampled and rotated, receipts are chained and kept.

## Versioning

The `format` string carries the version. Within 0.x, new optional fields and new receipt types may be added;
readers ignore what they don't understand. A change to the fingerprint rule or to the meaning of an existing
field gets a new version.
