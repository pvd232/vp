# Regional runtime cache

Design for review · execution_mode = "relaxed" · schema_version = 1

[Execution checklist](../checklists/regional-runtime.md) · [Release contract](../docs/contract.md) · [Worker rules](../AGENTS.md)

## Outcome

An ordinary project launch can start offline on a private CPU or GPU. A change to application code alone fetches the new commit and reuses the verified dependency bytes. The first launch in a region fills only the missing layers. Every zone there shares that cache. A later launch can reproduce the same environment after the original VM is gone.

The approved policy is lazy regional GCS, separate layer identities, cloud-only transfers, indefinite current and pinned retention, and 30 days for superseded runtimes. The storage layout, synchronization protocol and rollout below are proposals. Existing release and recovery guarantees remain in force.

## Provisioning boundary

RC-07 supersedes the original RC-04 seed preference. The earlier dual-path
implementation remains available at [runtime-ignore-01](https://github.com/pvd232/vp/tree/runtime-ignore-01).
The [migration checklist](../checklists/RC-07.md) tracks retirement and verification.

## Layer boundaries

Each immutable descriptor records a schema, layer kind, scope, input fingerprint and verified output identity. For archived bytes record SHA-256, size, bucket, object and generation. Hash a canonical, versioned encoding of build inputs. The input key answers what to request. The byte digest answers what arrived. A regional replica changes location and generation only. Keep credentials and expiring URLs out of identities and receipts.

| Owner and layer | Identity and invalidation | Startup action |
|---|---|---|
| VP system | Immutable image ID, OS and architecture, driver compatibility | Verify the actual boot image and capabilities. |
| VP tools | Offline tools recipe, platform and pinned builder | Verify the gzip archive before using its Git, curl, rsync, zstd and uv binaries. |
| VP Python | Committed lock, Python version and ABI, platform, package selection, build backends, uv and recipe versions, CPU or CUDA target | Restore the locked third-party environment. Bind editable sources separately. A changed lock conservatively misses, even if only a Git pin changed. |
| VP Lean | Per project or VIPER Lean tree, toolchain, dependency manifest, targets, platform and recipe | Reuse each matching build independently. Record when Lean is inapplicable. |
| VP source | Canonical origin and immutable commits for project, VIPER and any other source dependencies | Verify checkout and committed manifests. Rebuild any source-dependent wheels or extensions against the selected runtime. |
| VIPER inputs | Resolved spec and pinned input identities | Resolve only required inputs. Keep historical data outside readiness. |
| VIPER outputs | Run identity, sealed manifest and publication receipt | Never a startup cache key. Recover and publish through the existing handoff. |

Example — a RICO Python edit changes its source identity. A change to a Lean file changes source and the affected Lean identity. A CUDA lock update invalidates Python and any compiled consumers. A dataset revision updates the input selection alone.

## Requirements

### RC-01 — Resolve a reproducible launch

Resolve the principal, project, repository permissions, immutable revisions and layer keys before allocation. Use committed files only. Extend the existing plan and JSON receipt with region, per-layer reason, expected bytes, known charges or missing quote reason and applicable build or copy. Planning is read-only. Unknown access, stale evidence and a true miss must be distinguishable. An unsupported platform or incomplete dependency closure fails before allocating under private policy.

### RC-02 — Isolate regional storage

Scope caches by project, trust boundary and region. Derive the region from actual placement. Share across its zones. Create a private Standard bucket on first use only under an administrator-prepared policy. Verify project ownership, location, allowed readers and writers, public access prevention and uniform access before use. Separate workers with incompatible source permissions. Never serve private source to a broader runtime audience.

Report IAM changes at closeout. Flag organization policy changes before applying them. Ordinary launches never grant access, alter shared firewalls or weaken policy. If inherited access is insufficient, return an actionable setup error. A pre-created bucket is supported. Workers read immutable inputs. A narrowly scoped builder writes candidates. Only a trusted publisher commits cache metadata. Keep HF credentials with the artifact publisher. Do not reuse a broad Editor identity for project builds.

### RC-03 — Fill once and publish verified bytes

Perform an exact regional lookup. On a miss, copy an authorized verified generation from an existing region within GCS. If no verified copy exists, use Cloud Build to fetch pinned sources and build missing layers with locked dependencies. Never route archives, package payloads, build outputs or checkpoints through a Mac or gateway. A launcher may send small control metadata and receive receipts. Reject unpushed local-only commits with a clear reason. Never expose secrets to untrusted build code.

Coordinate concurrent requests by scope and key with a recoverable lease and generation preconditions. Waiters reuse the winner. Expired owners cannot commit. Reconcile ambiguous submissions by durable build ID before retry. Verify size, content and offline usability before publishing an immutable manifest last. An interrupted upload is invisible to readers. A corrupt hit is an error, never an authorization to trust a replacement. A rebuilt digest cannot silently replace a pinned digest.

### RC-04 — Admit and start a worker offline

Require a verified system image and a complete private regional manifest before project allocation. Recheck scope and placement on a stockout. A restore or transfer uses the same admission policy. Reject unsupported networking and direct project tunnels before allocation. Preserve bare machines and gateway MCP over IAP.

Fetch exact generations with one stream per archive. Hash compressed bytes while extracting gzip for tools or zstd for other layers into a fresh confined directory with path, link, size and disk checks. Reject unexpected special files, traversal, truncation and decoder errors. Never import, execute or promote unverified content. Promote atomically after validation. Revalidate local reuse against the receipt and file integrity. Run the real offline locked sync, package checks, applicable Lean checks and a synchronized CUDA operation for GPU readiness. No historical snapshot listing or background catalog work on GPU. Record separate build, provisioning, transfer, extraction and readiness timings, identifying overlaps.

### RC-05 — Retain and retire safely

Track current references per scope, environment profile and region. Only an explicit promotion of a validated replacement supersedes a current reference. A historical replay cannot advance it. Keep current and pinned runtimes indefinitely, including their referenced layers. Protect live launches, fills and recovery references. Start the 30-day clock when the last current reference is superseded. Pinning or reuse must prevent collection while protected. On rollback restore protection before serving the previous version.

Run collection outside readiness. Serialize deletion against pin, promotion and lease acquisition. Recheck references and exact generations before delete. Skip uncertain, shared or externally owned data. A generic age rule cannot implement this. Account for soft deletion and separate orphan cleanup. Never touch VIPER artifacts or unrelated buckets. Preserve a dry-run inventory and deletion receipts.

### RC-06 — Complete the existing VIPER lifecycle

Keep interactive launches interactive. For a submitted workload, run the requested VIPER entry point. Only release disposable compute after the existing recovery policy confirms durable staged output and necessary source state. A failed seal preserves recoverable state. Hand publication to the existing VIPER offload path on authorized cloud compute. Retry by immutable run identity without duplicate publication. Verify the remote revision, manifest and bytes through VIPER. A failed publication remains pending and recoverable independently of the GPU. VP records the delegated receipt. Runtime eviction cannot delete experiment data.

### RC-07 — Retire legacy project provisioning

Every project launch requires tools, source, Python and the declared Lean layers. Image identity alone cannot authorize a project. Preserve historical pins and receipts for inventory. Reject incompatible old leases before mutation. Revert the complete wheel and matching configuration for rollback. Keep recovery storage independent of runtime storage. See the [acceptance matrix](../checklists/RC-07.md#4-live-acceptance-on-the-same-wheel).

## Review boundary

Use the existing Lean and Python correspondence pattern for deterministic policy decisions. Keep provider calls, throughput and real artifact checks observable in integration tests. The checklist names proof obligations for every requirement. They are open design work. No cloud access change, rollout, package release or new HF account is authorized by this document alone.
