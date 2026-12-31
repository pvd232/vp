# Regional runtime implementation checklist

[Contract and baseline](../contracts/regional-runtime.md) · [Existing release gates](../docs/contract.md)

**Finish line.** A packaged VP launches a real locked VIPER CPU project and a RICO Spot GPU project privately, repeats them across zones, survives a region change, and completes verified publication without routing payloads through the launcher. Retention and recovery survive interruptions. The design is ready for review. Track implementation and certification separately from live deployment.

## Delivery order

Each row owns its requirement once. Work top to bottom except that storage setup can proceed alongside identity design. Use one branch per reviewable change, include the IDs in commits, and replace each dash with the tested commit and evidence links. Do not mark a row verified on prototype evidence.

| Requirement and owner | Depends on | Implementation and acceptance cases | State | Revision and evidence |
|---|---|---|---|---|
| [RC-01 — Resolve a reproducible launch](../contracts/regional-runtime.md#rc-01--resolve-a-reproducible-launch) · VP seed, CLI and receipts | Existing image and source identities | Extend seed fingerprints. **Pass** a source-only edit reuses Python, a Lean-only edit invalidates only the affected build and source, and changed input pins leave runtime layers intact. **Reject** ambiguous commits, unsupported ABI, changed lock or extras presented as a hit. Compare plan and actual receipt. Assert no plan writes. | pending | — |
| [RC-02 — Isolate regional storage](../contracts/regional-runtime.md#rc-02--isolate-regional-storage) · VP buckets and cloud administrator | Existing project and identity resolution | Document required permissions and report IAM changes at closeout. **Pass** first creation and same-region reuse under approved access. **Reject** wrong project, region, public policy, unauthorized reader and missing permissions. Trace API calls to exclude launch-time IAM grants. | active | [RC-02](https://github.com/pvd232/vp/tree/RC-02) · [boundary](../docs/runtime-storage.md) · [proof](../lean/Storage.lean) · [replay](../tools/check_storage.py) · [tests](../tests/test_cache_storage.py) |
| [RC-03 — Fill once and publish verified bytes](../contracts/regional-runtime.md#rc-03--fill-once-and-publish-verified-bytes) · VP source cache and Cloud Build | RC-01, RC-02 | Add direct cloud fetch, locked build and GCS replication. **Pass** two simultaneous misses produce one committed manifest, another region copies identical bytes, a source edit fetches only source. **Reject** stale writer, bad digest, partial upload, unauthorized private Git access and launcher payload transfer. Kill a builder and recover without duplicate submission. | pending | — |
| [RC-04 — Admit and start a worker offline](../contracts/regional-runtime.md#rc-04--admit-and-start-a-worker-offline) · VP CLI, worker and scripts | RC-03 | Wire selection and bootstrap into the existing private launch path. **Pass** exact image, regional zstd, local reuse and stockout reroute. **Reject** moved generation, corrupt local files, escaping link, truncated archive, low disk and failed CUDA check. Confirm no execution before validation, no silent NAT, no GPU history traversal and no orphan after failure. | pending | — |
| [RC-05 — Retain and retire safely](../contracts/regional-runtime.md#rc-05--retain-and-retire-safely) · VP cache ownership and cleanup | RC-03, RC-04 lease semantics | Add promotion, pins and collection with controllable time. **Pass** retain current indefinitely, collect only unreferenced eligible versions at or after day 30. **Reject** deletion just before expiry, a concurrent pin, changed generation, shared layer, active reader or incomplete inventory. Repeat cleanup and rollback safely. | pending | — |
| [RC-06 — Complete the existing VIPER lifecycle](../contracts/regional-runtime.md#rc-06--complete-the-existing-viper-lifecycle) · VP lifecycle and VIPER offload | RC-04 and existing VIPER handoff | Exercise the real save, recovery and cloud publication path. **Pass** release after seal, verify immutable readback and retry idempotently. **Reject** release with missing required state, success on failed publication, checkpoint download to launcher and cache cleanup touching results. Preserve pending evidence during HF failures. | pending | — |

## Verification attached to every row

Keep one small policy model beside [Worker.lean](../lean/Worker.lean) and [Release.lean](../lean/Release.lean). Follow [check_worker.py](../tools/check_worker.py) for correspondence. Proposed theorem names below describe obligations, not completed proofs.

| Row | Policy obligation | Independent production observer |
|---|---|---|
| 01 | `resolve` preserves the exact declared equivalence and invalidation rules, including invalid inputs | Committed checkout fixtures, one-field mutations and plan API trace |
| 02 | `authorize` only admits the permitted scope and operations | Effective access checks, separate principals and denied operations |
| 03 | `publish` admits a single verified winner per generation and excludes stale transitions | Concurrent writers, build IDs, hashes, generation receipts and failure injection |
| 04 | `admit` requires complete compatible evidence for the actual placement before any use | Compare real admission decisions and event order against the model, then test the installed wheel on private workers |
| 05 | `collect` excludes every protected reference through races and the time boundary | Frozen clock, interleaved pin and lease events, real conditional deletes in disposable storage |
| 06 | `handoff` permits release and publication success only with their respective evidence | VIPER seal, release events, interruption replay and remote byte comparison |

For each ID retain the full proposition and domain, justified assumptions, proof replay, axiom audit, decoder and production mapping, and both success and rejection results at the same revision. Show reachable cases. A proof of the decision rule cannot certify provider responses, physical deletion, network isolation or latency. Keep any unproved correspondence open. Recheck affected consumers after edits.

## Integration and rollout

- [ ] **Before live runs** record the VP wheel digest, Python and Lean versions, pinned project commits, test inputs, project, principal, resource limits and cleanup owner. Review IAM deltas and flag organization policy changes before applying them. Confirm an authorized VIPER publication destination with capacity. HF runtime storage is unnecessary.
- [ ] **Offline CI** extend [seed tests](../tests/test_project_seed.py), [source tests](../tests/test_source_cache.py), [network tests](../tests/test_network.py), [worker tests](../tests/test_worker.py) and [access tests](../tests/test_regional_access.py). Exercise both legacy exact-image and new regional decisions. Run the existing worker and release checkers, new policy replay, wheel installation, CLI examples and Linux/macOS checks. Confirm the worker package includes every new module.
- [ ] **Private CPU first** use an empty authorized region and a real locked VIPER project. Verify the first fill, a second zone with no build, a new source revision, a dependency change, private Git authentication and IAP access. Demonstrate CPU recovery and publication. Stop the rollout if the launcher moves archive bytes.
- [ ] **Spot GPU next** run a bounded RICO CUDA workload. Verify GPU type, driver, offline packages and applicable compiled code. Test fresh regional extraction, local reuse, a second region, forced stockout, loss of the original worker and gateway MCP access. Check no public worker egress, NAT creation or automatic checkpoint download.
- [ ] **Measure** record raw per-attempt queue, build, replication, VM, worker, first synchronized CUDA, seal, release and publication timestamps. Separate empty region, populated region on new VM and extracted local reuse. Report failures, retries, bytes, CPU/GPU and storage consumption. Label estimates separately from posted charges. Compare against the Taiwan pilot without claiming a latency guarantee.
- [ ] **Close** reconcile VM, disk, staging, temporary IAM and retained runtime inventories. Verify current and pinned coverage, publication readback and a dry-run collection. Retain one small sanitized evidence index per tested revision. Obtain independent review and record rollout approval separately from package release.

**Rollback.** Stop new regional admissions, drain existing readers and preserve manifests, pins and recovery state. Use the prior verified exact-image path where compatible. Fail private launches clearly when it cannot serve them. Never switch networking or destroy a cache to make rollback succeed.

**Deferred.** Eager global replication, a separate runtime HF mirror, custom GPU images per source revision, stripped CUDA libraries and parallel transfer optimizations are outside this rollout.
