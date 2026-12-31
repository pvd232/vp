# Retaining regional runtimes

[RC-05](../contracts/regional-runtime.md#rc-05--retain-and-retire-safely) applies
to [configured regional launches](runtime-admission.md). On successful
verification VP records the boot image ID, source revision, region and exact
regional manifests. The launch JSON contains `runtime.scope` and
`runtime.runtime_id`. The latter is a digest of the recorded evidence. A
successful replay never changes the current runtime.

## Operator workflow

Use the same operator configuration and directory zone on every launcher in
a scope. Replace the uppercase placeholders with their full 64-character IDs.
The commands return JSON. They do not load settings from a checkout.

```sh
vp cache list SCOPE
vp cache promote SCOPE RUNTIME --profile gpu
vp cache pin SCOPE RUNTIME
vp cache pin SCOPE RUNTIME --recovery
vp cache unpin SCOPE RUNTIME --recovery
vp cache unpin SCOPE RUNTIME
vp cache collect SCOPE asia-east1
```

Choose a stable profile name for each environment you want to maintain.
Promotion verifies all regional references again and replaces the current
runtime for that profile in the runtime's region. To roll back, promote the
previous runtime before sending it work. A collected runtime must be
rebuilt and verified first. Promotion changes retention only. The project
checkout and locked dependencies still determine what VP launches.

| State | Retention |
| --- | --- |
| Current for one or more profiles | Indefinite |
| Pinned or marked for recovery | Indefinite until the corresponding protection is explicitly removed |
| Verified but never promoted | Preserved. No supersession date exists |
| Last current reference replaced | At least 30 days from that replacement |
| Launch, fill, live or stopped worker | Protected during preparation, through the original deadline and while any recorded VM still exists |
| Shared layer | Preserved until the last dependent runtime in the region can be removed |

A pin and a recovery reference are separate switches. Set recovery protection
before relying on a runtime for a restore. Removing a switch does not reset
the retirement date. An already expired runtime can therefore become
eligible immediately after its last protection is removed. A rollback clears
the date and the next supersession starts another 30 days. Keep operator
clocks synchronized. This policy uses Unix seconds and rounds retirement up.

## Collecting safely

Run the preview outside startup and retain its JSON with your maintenance
records. It reports eligible runtime IDs, exact target generations, retained
layer IDs, active reader count, untracked objects, candidates and the bucket's
soft delete period. To apply, use `vp cache collect SCOPE asia-east1 --apply`.
VP recomputes eligibility on every invocation. Each batch handles up to 16
runtimes. Repeat the preview to check remaining work.

Only the operator needs list and delete access for maintenance. Ordinary
launches do not grant these permissions. Collection is confined to the
verified regional bucket's committed payloads and their manifests. It never
deletes buckets, Compute images, project data, results, candidates or
untracked files. Investigate candidate and orphan ownership separately
before any cleanup. Bucket versioning blocks collection. GCS soft deletion
can retain billable bytes after a successful logical deletion.

## Concurrency and recovery

The scope has one generation-checked record, `control/retention.json`, in
its directory bucket. Readers register before preparing a launch or filling
a layer. Multiple readers can coexist. Collection pauses across the scope
while any reader exists. The launch transfers protection to the worker
record before emitting success. The host's name and zone allow collection
to check for stopped or extended VMs after the original deadline.

The collector reads both prefixes to exhaustion and verifies each managed
manifest against the layer directory, generation and live payload. It
publishes a deletion intent only if the registry generation still matches.
A racing pin or reader invalidates that write. Once a deletion intent wins,
new readers and reference changes fail closed. The collector rechecks
protection, generations and regional ownership, removes regional pointers
conditionally, then deletes only the specified generations. It creates an
immutable receipt under `control/receipts/` before clearing the intent.
A receipt records completed removal of the listed live generations, including
objects already absent on retry. It does not attest physical erasure.

If interrupted, inspect `vp cache list SCOPE` and repeat collection with
`--apply` in the original region. A changed generation or conflicting policy
requires operator investigation. A reader left by a crashed launcher has
no timeout. Confirm that the launcher, build and worker no longer rely on
the cache before reconciling a stranded reader under a generation precondition.
Do not clear an intent or replace the registry to bypass a failed check.
The registry is bounded at 4 MiB and receipts at 64 KiB. A full registry
requires coordinated maintenance before further admissions.

All launchers that share a directory must participate in this protocol.
Drain older launchers and check existing recovery dependencies before
enabling maintenance. Pre-existing objects without a verified registration
are inventory only. The system image contributes its identity, while only GCS
layers are managed here. Existing image lifecycle rules still apply.

## Verification

[Retention.lean](../lean/Retention.lean) proves the eligibility equivalence,
the protection and stale-generation vetoes, and the failed claim when the
registry generation changes. The file checks theorem axioms. Run
`python3 -B tools/check_retention.py` to compare 240 decoded cases with
the [Python predicate](../vp/cache_retention.py). The adapter independently
checks inventory completeness, ownership and generation equality. Invalid
evidence aborts the operation. The proof assumes accurate observations,
a trustworthy clock and unique GCS generations. It cannot establish provider
behavior. See the [reference tests](../tests/test_retention.py),
[interruption tests](../tests/test_collection.py) and
[transport tests](../tests/test_retention_objects.py).

## Live review on December 30, 2026

Two private Spot CPU workers launched VIPER revision
`ef80dff0abc01483a09e856d41106f4581ac705f` in `us-central1-a` and
`us-central1-b`. Both reported a verified receipt, source generation
`1798688823428566` and zero seconds waiting for builds. We imported VIPER
through the gateway over IAP on each worker. The registry listed both
workers under runtime
`6285519fe63b2faa22f06da8dfe29de6129571ff1a128d1a9d8c1dddc66183b5`
with no remaining readers and no implicit promotion. The second launch
used the final test wheel, SHA-256
`5eed4703e3545c169022540789b1dfa62930686fb63b1a82a4a84f96b7628843`.

We tested deletion separately in a disposable regional GCS bucket with
small synthetic payloads. Only the retention clock advanced. One second
before day 30 the superseded runtime was protected. At day 30 a pin and
an active reader each blocked collection. GCS rejected a stale generation.
We interrupted collection after its first conditional deletion, checked
that a late pin failed, resumed, and read back receipt
`e8269254ad2fa158610cb78b435b95d1`. Repeating collection preserved all
four objects belonging to the current and shared layers. We also set and
cleared the recovery flag through the installed CLI and checked both
responses. No production runtime was promoted or collected.
