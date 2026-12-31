# Recover a workspace

The CLI uses your account and project’s default bucket or a verified project destination. Keep the saved branch and base commit available. A normal launch always starts from Git. Add `--restore` to resume saved work before Python dependencies are installed.

| Goal | Command |
| --- | --- |
| Check what a running worker can save | `vp save cpu --plan` |
| Take a snapshot from that worker | `vp save` |
| Save and retire from the launch computer | `vp release cpu` |
| Show the default recovery bucket and your save IDs from any directory | `vp restore list --all` |
| Find saves on the current branch | `vp restore list` |
| Preview changes in a clean local checkout | `vp restore --plan` |
| Recover a specific save locally | `vp restore 70c85efa29ad` |
| Resume on new compute | `vp cpu --restore --spot --duration 8h` |
| Preview GPU recovery without renting a GPU | `vp gpu --restore 70c85efa29ad --duration 4h --plan` |

Replace the example ID with one from your list. The default is the latest save for the original launch commit. A different commit in the list means you should first open a clean checkout of that revision on its original branch. For a project without a portable origin, keep its directory name. Local restore checks for conflicting files and leaves dependency installation to you. On a new worker, VP restores the verified regional runtime first and checks the saved changes before using them. For dependency changes, restore locally, commit and push the new requirements, then launch that revision. The launch commit still selects the recovery bucket.

## Regional GPU handoff

For an interactive GPU checkout with a committed VIPER GCS destination, preview
`vp gpu --ssh --nat private --handoff ~/.config/vp/handoff.json --plan`. Remove the plan flag to launch.
Keep this private JSON file outside Git and set its permissions to 600.

```json
{
  "disk_gib": 250,
  "repository": "owner/dataset",
  "service_account": "vp-continuation@example-project.iam.gserviceaccount.com",
  "token_secret": "projects/example-project/secrets/hub/versions/7",
  "image": "projects/example-project/global/images/vp-regional",
  "image_id": "1234567890123456789"
}
```

### Save a default for a GitHub repository

Replace `owner` with the GitHub owner of your code. The JSON field
`repository` names the destination dataset and is independent of the GitHub repository.

```sh
chmod 600 ~/.config/vp/handoff.json
vp handoff configure owner/rico-rebuild ~/.config/vp/handoff.json
vp handoff show
vp gpu rico-rebuild --plan
```

Check the Handoff row before launching. Both `vp gpu rico-rebuild` and
`vp gpu .` from its checkout use the saved settings. VP matches the full
GitHub owner and repository from the selected origin, ignoring case and
SSH versus HTTPS. A fork under another owner gets no default. The rule
covers all branches of that repository. Only configure repositories and
local checkouts you trust. The local origin is a matching rule, not proof
of the contents of a local commit.

VP stores the absolute file path under `~/.config/vp/handoffs` for the
selected Google account and project. Management ignores checkout settings.
Use `--account NAME` or `--gcp PROJECT_ID` to select the same context as
the launch. Configuration validates the file locally. Each plan and launch
reads it again and checks the image and permissions. A missing or unsafe
file stops a matching launch. Run configure again to replace a path.

Use `vp gpu rico-rebuild --no-handoff` for a single ordinary launch or
`--handoff FILE` to override the default. CPU, bare, upload and restore
launches skip defaults. `vp handoff remove owner/rico-rebuild` forgets only
the local association. It leaves the JSON, existing leases and cloud resources intact.

### Prepare the continuation

Use the immutable decimal ID of a trusted Linux x86-64 image. It must run GCE
startup scripts and provide a root-owned, non-editable VIPER installation at
`/opt/vp-regional/bin/python`. Grant the separate CPU identity access to the
specified secret version. Keep the GPU identity unable to read the secret,
impersonate the CPU or modify its image and VM. Never put a token in this file.

### Publisher networking

Reserve the JSON `service_account` exclusively for continuation publishers.

**Submitted jobs.** CPU and GPU [submissions](runtime-submission.md) with
`--run` use an isolated dual-stack `vp-gateway` subnet in the worker region.
The publisher uses Private Google Access and outbound IPv6. VP rejects a missing
subnet or Cloud NAT on that gateway network in the selected region. There is
no IPv4 fallback.

**Interactive GPU handoff.** Without `--run`, the publisher CPU requests an ephemeral external IPv4 address
for outbound HTTPS. The address can change on restart. GPU, tunnel and
ordinary CPU networking stay unchanged. Existing leases without
`handoff.publisher_network` keep their Cloud NAT policy. New leases prefer
`external-ipv4`. When the effective organization policy denies all external
addresses, VP plans `cloud-nat` instead. A specific instance refusal under
`constraints/compute.vmExternalIpAccess` also switches publication to Cloud NAT
with a fresh request ID. This retains NAT processing fees. Timeouts and unrelated
errors never authorize that change. VP does not modify organization policies.

Before inserting or restarting an interactive handoff publisher, VP checks the project’s default
VPC for `vp-publisher-deny-ingress-<SA_ID>`. Use the part of the email before
`@` for `<SA_ID>`. For the example above the name is
`vp-publisher-deny-ingress-vp-continuation`. The enabled rule must have
direction `INGRESS`, priority `0`, source `0.0.0.0/0`, and deny protocol `all`.
Its sole target is the full publisher service account email. Use no other
selectors or allow entries. This blocks unsolicited IPv4 traffic including
SSH and IAP. The publisher uses an IPv4-only interface without worker SSH tags.
VP pins the default VPC and regional default subnet on the interface and
checks subnet membership on every insertion, replacement and restart.
It requires the deny rule in the effective VPC rules and inspects global
and regional effective firewall policies. VP conservatively rejects any
enabled policy ingress action other than deny or delegation, even if its
selectors might exclude the publisher. An unreadable policy blocks launch.

Allow the launcher to read the rule and subnet, use external IPs on that
subnet and query effective policies with `compute.networks.getEffectiveFirewalls`
and `compute.networks.getRegionEffectiveFirewalls`.
An administrator can precreate the rule. Otherwise VP needs
permission to create it, update the network policy and poll global operations.
VP reads the rule back after creation and stops on a conflict or verification
failure. It never overwrites a conflicting rule. Keep the rule in place
across retries and releases because all publishers using the account share it.

For handoff, the launcher needs project lookup and Policy Troubleshooter
access. VP checks permissions without reading the token or changing IAM grants.
It uses the project ID for project policy checks and the project number for
the CPU service account and the same-project secret.

If an ancestor is hidden, Troubleshooter may return `UNKNOWN_INFO`. For each
GPU check, VP then requires explicit `NOT_GRANTED` results on the target and
its project, with no conflicting grant. For project policy changes the project
itself is the target. The CPU needs an explicit `GRANTED` allow result for
secret access. Missing evidence and unresolved conditions block handoff.
Before checkout the GPU also tests its own effective permissions against all
three resources. The CPU must read the exact secret version to publish.
If the launcher cannot see inherited deny policies, that read can still fail.
The disk stays available for recovery. Compute administrators can modify VMs,
so use trusted GPU workloads when sharing an admin account.

VP exports `VIPER_STAGING_BUCKET` on both workers. Source backups still use
the original recovery bucket. Stop writers and leave the project directory
before running `vp release gpu` from the launcher. VP unmounts only verified
project and VIPER Lean cache binds. A busy cache blocks release. Close its
users and repeat release. Unexpected mounts also block release.
Release marks the workspace mount read-only and verifies the source save.
With registered work, VP transfers the disk in the same zone and requests
the CPU without waiting for publication. A failed release can leave the
mount read-only. Spot rescue alone cannot confirm a handoff.

### Release an empty workspace

If there is nothing to publish, VP releases the GPU and its boot disk
without creating a publication job or starting a CPU. It checks VIPER’s
workspace status and target-specific plan before and after source recovery.
Both must show zero snapshots, ontology records, bindings and outstanding
work. A completed workflow with no jobs, file references, locations or
terminal records is allowed. Failed or pending workflows and unexpected
journal files block this path. VP also verifies that the staging bucket
has no objects or versions. It never treats failed admission as emptiness.

The release receipt lists the retained workspace disk, zone and staging
bucket. They can still incur charges. Verify the source recovery save and
inspect any ignored files you want to keep before deleting the detached
disk and empty staging bucket. Keep the separate recovery bucket.

### Resume a nonempty handoff

The launcher logs VIPER status beside the lease and supervises retries. If
interrupted, repeat release with the original GPU VM name, even after deletion.
If the GPU disappears after admission but before detach, VP checks that
the GPU is gone and the original workspace disk is ready with no attached
writer before continuing. Without a saved admission, the disk stays put.

VP honors VIPER retry deadlines up to 24 hours while the CPU is stopped.
The lease allows eight additional CPU starts or replacements in total,
including at most three without a scheduled retry. Replaying the same
request after a lost response does not consume another attempt. At the
limit VP stops automatic recovery and retains the workspace and staging
data. Inspect the CPU log and publication status before intervening.

If the CPU disappears, VP waits for the previous insertion to settle and
checks that the workspace has no writer. It can recreate a missing disposable
boot disk from the same pinned image. A replacement disk blocks recovery.
The retained workspace disk and bucket can continue to incur charges. Verify
publication and recovery before retiring them.

For a nonempty handoff, VP calls `viper.api.save(handoff=True)` once. VIPER closes
registration, verifies the regional GCS copies and records the public
publication operation on the retained disk. Periodic saves do not authorize
public uploads. Only enable this option when the full registered inventory
is approved for public distribution. Git pointer files alone do not register
snapshots. If discovery or restore registers historical GCS snapshots,
those snapshots also require verified staging evidence and can be published.
Review the entire inventory before release, including inputs and local writes.

Check VIPER's publication status and `cleaned` flag separately. VM shutdown
alone cannot confirm either result. VP recovery archives, credentials and
logs remain private. The notification settings in `vp save status` are unchanged.

## GitHub sync

Manual saves, scheduled saves, Spot recovery and normal release use the same GitHub procedure. VP prepares a commit from the exact recovery tree and verifies the cloud archive before advancing the local branch. It pushes only the active branch and verifies the remote commit ID. Branch divergence requires reconciliation. A failed push leaves the local commit and recovery archive available.

Use the original launch revision to recover staged and unstaged work separately. A clone of the pushed commit can restore that save too. VP checks the archived tree against the commit before accepting it.

## Scheduled saves

CPU and GPU project workers check the active branch on service start, every five minutes from boot and one minute before lease expiry. A Spot notice triggers an independent emergency check. Scheduled saves use the bundled runtime even if you reinstall the CLI with uv. The worker checks the previous object and its checksum before skipping unchanged work. A missing object or a save approaching expiration triggers a fresh upload.

A worker launched without a checkout uses the default recovery bucket. Each check looks for a single Git checkout directly under `~/projects`. With no checkout the worker waits for the next check. With multiple checkouts it stops the save and logs an ambiguity error. The current branch and its common ancestor with the matching origin branch identify the restore base. If there is no matching remote branch, preserve the checked-out commit separately because it becomes the restore base.

Periodic saves are silent by default. Use `vp save watch` to enable future worker terminal notifications, `vp save hush` to silence them and `vp save status` to check the setting and last verified autosave ID. These commands return immediately. From the launch computer they apply to running workers in your account and project. Add a target to narrow the selection. Emergency results still go to connected terminals. Check `sudo journalctl -u vp-autosave.service` or `sudo journalctl -u vp-preemption.service` on the VM for diagnostics.

The managed bucket uses a 30-day Cloud Storage lifecycle rule for this owner's recovery prefix. Other objects and existing rules are unchanged. Custom buckets retain their own policies. After a disconnect, run `vp restore list --all` on the launch computer. For a custom destination use `vp restore list` from the checkout.

On a switched branch the worker checks the origin against launch metadata and uses the common ancestor with the remote branch as the base when available. Otherwise it requires the launch commit as an ancestor. Stashes and other branches are excluded. Manual release still requires the original branch.

## What survives

The archive includes the launch and saved revisions, unpublished commits descending from the launch revision, the staged and unstaged changes separately, dependency manifest hashes and valid VIPER version pointers. The current VIPER save API publishes all tracked objects to the recorded launch destination and skips already resident objects. Manual save finishes publication before capturing new pointers and checks for remaining work before release. Periodic and emergency saves preserve source promptly, even if VIPER is stalled; newly published pointers may enter the next archive. The verified cloud ontology remains recoverable independently of those pointers. Older pins retain their journal-only publication path. Keep the bucket and the original Git history available after deleting the worker.

### Untracked files

Manual, scheduled, release and Spot saves include eligible untracked files without changing your index. These files restore as untracked, with their executable bit preserved. The [source file rules](../vp/recovery.py) cover common code, notebooks, text, documentation and configuration formats. An isolated temporary Git repository encodes the additions in the existing working-tree patch.

Git ignore rules apply. VP skips hidden paths, links, binary data, unsupported file types and likely credentials. Credential checks are heuristic. Keep sensitive files outside the checkout or explicitly ignored. VIPER pointers and publication records retain their separate handling. If additions prevent replay or exceed the archive size limit, VP retries the archive with tracked work and pointers alone.

Use `vp save --plan` to see the included and skipped counts. A partial save has a recovery ID. It keeps the archived work available and cancels explicit release. Preserve skipped files separately or stage reviewed files that belong in Git, then retry release. Scheduled expiry still applies.

### Other limits

Preserve local stashes and separate worktrees before release. Unmerged branch and tag tips already verified against the original GitHub repository do not block a save; other local refs require separate backups. Resolve merge conflicts before releasing. Git-ignored files such as virtual environments, credentials and build outputs are excluded unless already tracked. Valid VIPER version pointers are included even when ignored. Recovery supports ordinary files and a maximum expanded archive of 64 MiB. Copy larger outputs to artifact storage. Before confirming a save, VP replays its archive using a temporary Git index. It stops if a file replaces a directory or vice versa, line-ending conversions change a dependency manifest, or Git hides edits. Finish work in linked worktrees and remove those worktrees before releasing. Changes to symlinks and projects with submodules require separate handling.

With no cloud destination, VP can release an unchanged checkout. If a save fails, resolve the problem and retry before deleting the VM. On Spot preemption, the watcher attempts to preserve the checkout even if artifact publication fails. The notice period can expire before upload finishes. An interruption can also leave an older save as the newest available one. Check `vp restore list` before relying on a specific snapshot.

## Access and isolation

Use a private bucket whose writers you trust with your code. The worker needs `storage.buckets.get`, `storage.objects.list`, `storage.objects.create` and `storage.objects.get`. The reader needs bucket metadata, listing and object reads. VP verifies the project, bucket access policy, object generation and SHA-256 digest. A writer can create a new archive, and restoring a project on a worker can run its build scripts. Use separate IAM boundaries when users distrust one another.

The CLI filters workers by project and launch account. Nested workers inherit the original owner from verified instance metadata. Start, stop and release require the matching lease on the launching computer. Release nested workers before their parent. NAT cleanup still considers other users' private VMs. Workers created before owner tracking must be retired with the tool that launched them.

## Verification

| Requirement | Behavior | Success case | Rejection case |
| --- | --- | --- | --- |
| AL-REQ-05A | Scope discovery and verify leases and disks before mutation | [Ownership.test_owner_scope](../tests/test_ownership.py) | Ownership.test_reject_foreign |
| AL-REQ-05B | Reconstruct commits, tracked edits, environment metadata and pointers | [Recovery.test_round_trip](../tests/test_recovery.py) | Recovery.test_reject_conflicts |
| AL-REQ-05C | Select a compatible save and verify its exact generation and bytes | [Discovery.test_latest_compatible](../tests/test_restore.py) | Discovery.test_reject_tampering |
| AL-REQ-05D | Restore before installing dependencies on fresh compute | [RestoreLaunch.test_restores_before_sync](../tests/test_restore_launch.py) | RestoreLaunch.test_rejects_invalid_archive_before_sync |
| AL-REQ-05E | Share snapshot logic across manual saves, release and preemption | [Preemption.test_spot_saves_tracked_work](../tests/test_preemption.py) | LifecycleTests.test_partial_save_is_returned_but_blocks_deletion |
| AL-REQ-05F | Expose recovery through the project CLI, including previews and JSON | [RestoreCLI.test_restore_dispatch](../tests/test_restore_cli.py) | RestoreCLI.test_reject_bare_restore |

Run the [source checks](../README.md#verification) from the repository root. The tests exercise real Git repositories and simulate cloud responses. Live acceptance separately requires checking the original worker and disk disappear and comparing the restored files and commit on a new worker.

Normal provisioning merges standalone ontology records through the exact verified snapshot copies already imported. Ontology-only provisioning imports just the dedicated packs. Shared GCS payloads reuse their authenticated generation proofs; a changed or unverified generation requires a fresh verification. Existing disk preflight and destination checks remain in force.
