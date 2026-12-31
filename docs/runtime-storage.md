# Regional runtime storage

[RC-02](../contracts/regional-runtime.md#rc-02--isolate-regional-storage) gives the
[cache fill](../contracts/regional-runtime.md#rc-03--fill-once-and-publish-verified-bytes)
one admission point in [cache_storage.py](../vp/cache_storage.py). Configured
launchers check the policy before using regional layers. No launch changes IAM.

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
Keep access uniform throughout each prefix. Never load the trusted policy from
a checkout or automatically approve observed access. The launcher needs read
and write access to its own `control/` directory. The three runtime service
accounts must have no access to it.

## Default mode with visible ancestors

Exclude managed folders and other grants below the bucket. Review every
inherited allow policy, including
administrators, group membership, role definitions and conditions. Pin the
full resource names and etags of the project and every ancestor to
`Policy.inherited`. Reassess changes to membership and custom roles separately,
since they need not change a policy etag.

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

This mode uses Policy Troubleshooter on a representative object per prefix.
Any hidden ancestor, unknown decision or changed policy requires review.
It never switches to managed folders automatically.

## Explicit managed-folder mode

An operator with limited visibility into the organization can choose a
project-level trust boundary for a particular audience. This leaves inherited
organization access **unverified**. Before enabling the mode, decide whether
that risk is acceptable for the source and dependencies. Review administrators,
groups, service account delegation and object-specific conditions. A folder
probe cannot rule out a separate grant on a particular object. Use different
service accounts when audiences require separate readers or writers.

1. Pre-create a bucket in each allowed region using the same name, labels and
   privacy settings as the default mode. Make sure the launcher has independent
   access to inspect and administer that bucket before removing convenience
   grants. An owner relying on those grants can lose access. Leave the bucket
   IAM policy empty. No launch creates missing buckets or folders in this mode.
2. Create exactly the three managed folders below. Apply unconditional bindings
   only. Each role name in the table begins with `roles/storage.`.
3. Allow the launcher to read project IAM and role definitions, inspect bucket
   metadata and IAM, list managed folders and read their policies. It needs
   `iam.serviceAccounts.getAccessToken` individually on the three service
   accounts. Treat this as sensitive delegation. The launcher requests
   ten-minute Cloud Storage credentials, but a principal granted this
   permission can request tokens for other services too.
4. Review the version 3 project policy after setup. Set `managed_folders` to
   `true` and `allow_project_defaults` to `false` in the audience's trusted
   policy. Set `inherited` to a single entry mapping
   `//cloudresourcemanager.googleapis.com/projects/PROJECT_NUMBER` to the
   reviewed project policy etag. A change requires a new review.

| Managed folder | Role | Members |
|---|---|---|
| `candidate/` | `objectCreator` | Builder |
| `candidate/` | `objectViewer` | Cache publisher |
| `committed/` | `objectCreator` | Cache publisher |
| `committed/` | `objectViewer` | Worker and cache publisher |
| `control/` | `objectUser` | Launcher user |

[The managed-folder check](../vp/cache_access.py) reads policy and folder
versions before and after probing. It checks the launcher on `control/` and
uses each service account's own token for
[managed-folder permission checks](https://cloud.google.com/storage/docs/json_api/v1/managedFolder/testIamPermissions).
It rejects unexpected folders, broad direct project roles and service account
permissions to change bucket or folder IAM. Public access prevention blocks
public principals. It cannot exclude authorized organization groups.

## Evidence and limits

Both modes check bucket policy and metadata for concurrent changes. The
decision covers get, create, update and delete across three service accounts
and three prefixes. These 36 checks do not establish the access of every
principal or cover every permission in a predefined role. For example,
`objectViewer` also permits listing, and `objectCreator` permits creating
nested managed folders. A subsequent check rejects unexpected folders.

Run `python3 -B -m unittest discover -s tests -p test_cache_storage.py` and
`python3 -B -m unittest discover -s tests -p test_cache_access.py` for the
offline provider tests. They do not create storage or modify access.

Run `python3 -B tools/check_storage.py` from the repository root to compare the
Lean decision with the Python policy and simulated provider observations.
The proof covers all supplied grant sets. The adapter checks a finite set of
operations. It relies on complete administrator evidence for other principals
and object paths. The source includes axiom checks for both theorems.

At the RC-02 review, a read-only probe of an existing project bucket returned
`UNKNOWN_INFO` for an inaccessible ancestor and omitted the bucket policy etag.
The adapter compares the bucket policy directly before and after probing.
The default mode still refuses the hidden ancestor. Managed-folder evidence
cannot turn an unknown Policy Troubleshooter result into a denial.
