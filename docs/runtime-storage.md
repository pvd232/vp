# Regional runtime storage

[RC-02](../contracts/regional-runtime.md#rc-02--isolate-regional-storage) gives the
[cache fill](../contracts/regional-runtime.md#rc-03--fill-once-and-publish-verified-bytes)
one admission point in [cache_storage.py](../vp/cache_storage.py). Normal launches
do not yet use this path. This change neither grants permissions nor provisions
buckets by itself.

## Caller

Pass a trusted administrator `Policy`, the chosen Compute Engine zone and the
resolved audience digest to `ensure(cloud, policy, zone, scope)`. It returns a
verified bucket name or `None` on a confirmed miss. Only a fill may set
`create=True`. Recheck on placement changes. Never use a recovery bucket or
silently fall back on denial.

The audience is a SHA-256 identifier for a set of principals authorized to see
the same data. Derive it independently of the checkout. Bind the policy to its
project, audience and three distinct project service accounts. Give private
source a dedicated audience and worker identity when its readers differ from
those of the runtime. A shared service account cannot separate those readers.
The name returned by `policy.bucket(zone)` includes the project, scope, service
accounts and region in its digest. Changing any of those changes the name.

## Administrator preparation

Use these object permissions within a single approved audience. The launcher
must be distinct from all three principals. A nested worker must delegate
this check to an authorized launcher.

| Principal | `candidate/` | `committed/` |
|---|---|---|
| Worker | None | Read |
| Builder | Create | None |
| Cache publisher | Read | Read and create |

No principal in this table may overwrite, update or delete objects. Keep the
artifact publisher and HF credentials separate. Verify that the principals
cannot modify policies, impersonate each other or use broad project roles.
Exclude managed folders and other grants below the bucket. Keep access uniform
throughout each prefix. Review every inherited allow policy, including
administrators, group membership, role definitions and conditions. Pin the
full resource names and etags of the project and every ancestor to
`Policy.inherited`. Reassess changes to membership and custom roles separately,
since they need not change a policy etag. Never populate the trusted policy
from a repository or by automatically approving observed access.

Choose one setup.

- **Pre-created bucket.** Use the deterministic name, regional Standard storage,
  uniform bucket-level access, enforced public access prevention, no lifecycle
  rules, and labels `managed-by=vp-runtime` and `audience=<first 40 digest characters>`.
  An explicit empty binding list is valid with complete inherited access.
  Use approved inherited grants or bucket bindings to the listed accounts with
  `roles/storage.objectViewer` or `roles/storage.objectCreator`. For each bucket
  binding use the exact condition below with its bucket and prefix substituted.
- **Lazy creation.** Prepare the inherited grants first and explicitly approve
  the project's default Owner, Editor and Viewer convenience bindings by
  setting `allow_project_defaults=True` only if every recipient is trusted
  for this audience. This permits the normal GCS legacy bucket and object roles
  for those recipients. Use the pre-created path if these defaults are too
  broad. The launcher checks effective creation access and approved inheritance
  before creation, then rechecks the resulting bucket, including after a race.
  A failed verification can leave an empty bucket for administrator inspection.

```text
resource.name.startsWith("projects/_/buckets/BUCKET/objects/committed/")
```

Use `candidate/` in place of `committed/` for candidate objects. An administrator
must also arrange launcher access to read project identity, bucket metadata and
bucket IAM, and to troubleshoot effective access with all ancestors visible.
The launcher needs creation access only for lazy provisioning.

## Evidence and limits

VP checks bucket policy and metadata before and after the effective-access
probes. It compares all 36 combinations of principal, prefix and operation
against the table. All three service accounts must also lack access to the launcher’s mutable `control/` records. The probes use one representative object per prefix.
Administrator review of the complete policies is essential because a probe
cannot establish access to every object name. Any hidden ancestor, unknown
decision or changed policy requires review. A live success still requires a
project with complete policy visibility and independent real-principal tests.

Run `python3 -B -m unittest discover -s tests -p test_cache_storage.py` for the
offline provider tests. They do not create storage or modify access.

Run `python3 -B tools/check_storage.py` from the repository root to compare the
Lean decision with the Python policy and simulated provider observations.
The proof covers all supplied grant sets. The adapter checks a finite set of
operations. It relies on complete administrator evidence for other principals
and object paths. The source includes axiom checks for both theorems.

At the RC-02 review, a read-only probe of an existing project bucket returned
`UNKNOWN_INFO` for an inaccessible ancestor and omitted the bucket policy etag.
The adapter compares the bucket policy directly before and after probing.
It still refuses the hidden ancestor. A live success is outstanding.
