# vp release contract

## Scope and status

A researcher can request a private Google Cloud worker from an existing Git checkout, run a locked Python environment and keep work across disposable machines using Git and VIPER. The same commands and defaults apply to every project. Users can request a Desktop Commander session with `--tunnel`. The worker reads its restricted runtime key from the selected Secret Manager project at service startup.

The current candidate covers phases 1 through 6. The [onboarding](onboarding.md), [recovery](recovery.md) and [distribution](distribution.md) checklists link each requirement to its positive and negative tests. Phase 7 defines the independent release conditions. A passing source review alone does not authorize a package release.

## Guarantees

| ID | Required behavior | Implementation |
| --- | --- | --- |
| AL-REQ-01 | One command surface for CPU and GPU, with shared planning, receipts, SSH, images, leases and networking. No dependency on any particular checkout or developer account. | [CLI](../vp/cli.py), [worker](../vp/worker.py), [receipt](../vp/receipt.py) |
| AL-REQ-02 | Use one resolved project and principal per command. CLI options override repository values, user preferences and the active gcloud context. Defaults fill remaining fields. Reject missing or conflicting identities before provisioning. | [Settings](../vp/config.py), [Cloud](../vp/cloud.py) |
| AL-REQ-03 | Infer checkout and account on first use. Repeating initialization must preserve existing settings. Doctor and plans leave cloud resources unchanged. Administrator setup uses the existing network lifecycle. Existing-only mode refuses a missing gateway. | [Onboarding](../vp/onboarding.py), [Cloud checks](../vp/gcp_setup.py), [IAP](../vp/iap.py), [NAT](../vp/network.py) |
| AL-REQ-04 | Pin the selected Git branch to its commit. Preserve local edits on the sender. Use the committed manifests for cache selection and the committed VIPER destination for recovery. | [Git](../vp/git_access.py), [images](../vp/project.py), [VIPER](../vp/viper_setup.py), [recovery](../vp/preempt.py) |

## Behavior to preserve

A short name selects the active GitHub owner first, then a unique accessible GitHub repository, then a local checkout. Explicit paths and URLs bypass discovery. An explicit project or a checkout inferred from the current directory selects the same workflow. A bare launch opts out. Neither launch path depends on a project-specific file. Google identity belongs to gcloud, Git identity belongs to Git, dependency versions belong to the committed Python project and lockfile, and artifact storage belongs to VIPER. VP settings only specify the choices the user wants to override.

CPU and GPU use the same source transport. Locked environments distinguish an exact cache hit from a compatible image and an incompatible image. An exact hit attempts an offline synchronization. A requested incompatible image must fail clearly. If only the Ubuntu base changed, automatic CPU selection may use a verified image younger than seven days whose full digest matches the earlier base and current inputs. Explicit builds use the current base. Automatic CPU launches build a missing cache from eligible committed manifests. Plans identify billable builds. Base-image launches and restores skip new builds.

Ordinary launches consume preconfigured infrastructure. They must never grant IAM roles, link billing or modify a shared firewall. Private egress uses the existing ephemeral cleanup workflow unless the operator requires an existing gateway. Deleting a worker must preserve any gateway still needed by another worker. Existing-only mode never assumes ownership.

A receipt identifies the worker, time limit, placement, image decision, network policy and connection method. Project receipts also identify the revision and available environment details. Routine setup logs stay out of the receipt. Failures retain enough detail to diagnose the failed step.

## Review and release

Run `python3 -B tools/check_worker.py` to compare administrator setup, VM discovery, tunnel reservations and bare CPU image selection with the [Lean model](../lean/Worker.lean). The model checks both worker roles and their bindings, requires a complete sequence of inventory pages and treats access failures as errors. It assumes accurate provider responses and image labels. Run `vp doctor gcp` on the worker to verify effective inventory and planning access.

Every active requirement has one review block and a named success and rejection case. Bind all active checks to the same source tree. Retain the baseline, patch digest, exact test commands, results and reviewed Git revision. A failed test, an absent observer or a change in reviewed files invalidates the affected evidence. Record human review separately from machine checks. A change in the contract requires a new review of its affected requirements.

**Phase 5 covers ownership, persistence and restore.** The [recovery requirements](recovery.md#verification) cover account and project isolation, Git and VIPER snapshots, save selection, reconstruction on fresh compute, release and interruption handling, and the CLI. The proposed cross-repository guarantee is governed solely by Viper Cloud Offload CFO-REQ-13 and CFO-REQ-17: after its final selected inventory, the existing `save_project` path calls one Viper atomic seal/admit API. VP remains a compute-lifecycle orchestrator and cannot acquire an artifact queue, provider, receipt, registry, status authority, HF credential or cleanup authority. A shared service account or writable bucket requires a trusted group of users. Permissions remain the responsibility of the cloud administrator.

**Phase 6 covers distribution and the CLI.** Verify a package name, license and version policy. Include all required scripts, recipes and workflow definitions. Install from a built artifact on Linux and macOS without the source checkout. Verify action-specific help, examples, machine-readable results, preview semantics and exit codes across the command surface.

**Phase 7 covers independent acceptance.** Exercise fresh and administrator-prepared projects under an independent identity. Include public and private Git repositories, new and existing VIPER destinations, CPU and GPU launches, nested launches, image creation and deletion, a real interruption and reconstruction. Test two users sharing a project. Confirm disk and NAT cleanup and verify artifact bytes after retrieval. Record the exact package and environment used. Publish a versioned package only after these conditions and release approval.

## Phase 7 release policy pilot

AL-REQ-07A covers the attempted DELETE sequence for an existing VM. AL-PB-07A ties the [Lean policy and its input decoder](release-checker.md) to the same revision as the Python release path.

| Check | Expected case | Rejection case |
| --- | --- | --- |
| AL-VR-07A · Resource identity and deletion | [ReleasePolicy.test_agreement](../tests/test_release_policy.py) | `test_reject_mismatch` |
| AL-VR-07B · Bind the checker reply | [ReleaseChecker.test_bound_reply](../tests/test_release_checker.py) | `test_reject_unbound` |

Require a clean Lean build, a recorded executable digest and agreement on every observed case. Deliberately altered frames must fail. Retain these results alongside the full Python suite and the reviewed revision. A passing pilot leaves the independent acceptance requirements open.
