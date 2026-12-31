# RC-07 migration and verification

[Scope and acceptance](../checklists/RC-07.md) · [Operator setup](runtime-admission.md)

## Cutover

Start from the three `runtime-ignore-01` tags. Install a reviewed profile for
each origin and principal on the launcher. Use the printed missing-profile path
to identify a scope. Existing projects must commit their Python version, lock
and declared Lean targets. A project seed marker has no authority. On a changed
dependency tree, restore locally, commit the change and submit that revision.

| Former entry point | Current behavior |
|---|---|
| Automatic project image build, cache refresh or explicit project image | Select and pin a compatible public system image. The remaining managed-image operations only inspect and retire older resources. |
| Project checkout, restore or upload | The CLI requires a regional profile, private networking and the approved launcher. It checks a generation-pinned manifest for each attempted region. |
| Local archive upload, worker Git fetch or dependency disk | Cloud Build fetches pushed revisions. The launcher sends VP and descriptors. The worker extracts verified tools, Python, source and declared Lean layers. |
| Seed claim, environment sync on a miss, bind mounts | The worker verifies offline dependencies and the CUDA operation. Unrecognized nested mounts block release. |
| Older leases and retention receipts | A seed-disk or image-builder lease requires its original wheel. Older retention references still protect their objects. No historical receipt can select the old installer. |

Bare workers, the publisher's writable workspace and explicit recovery are
separate operations. Interactive Git save can still transfer a recovery patch.
A submitted job requires cloud staging and remote publication. It never needs
a checkpoint or runtime download to the launcher.

## Rollback

Stop new admissions and wait for readers. Drain old workers using the original
launcher and configuration. Keep both wheel digests, profiles, manifests, pins
and outstanding recovery state. Check registry compatibility before using an
older reader, especially for manifests containing both Lean layers and tools.
Suspend collection if the reader cannot interpret every reference. Never
delete a protected object, enable a fallback installer or change networking to
make an older reader succeed.

## Validation

The admission replay covers 8,192 combinations. The release replay compares
40 worker states and rejects 14 malformed input frames. The worker replay
covers 342 setup, inventory and reservation cases. The wheel check compares
every package file with both generations of worker tarballs and explicitly
rejects retired scripts. The live matrix uses isolated synthetic output in
the public canary dataset. No research metric is inferred from these tests.

## RC-07 review boundary

The review branch starts at VP `50620ef`. The
[implementation diff](https://github.com/pvd232/vp/compare/runtime-ignore-01...feature/rc-07)
removes the seed, image recipe, background refresh and source cache modules
and eight scripts. The install check rejects all twelve files and compares
each packaged worker file byte for byte, including a worker built by a worker.

| Operation | Enforcement | Regression coverage |
|---|---|---|
| Plan, first placement and retry | [Regional admission](../vp/cache_launch.py) resolves the current zone before insertion. An incomplete profile or receipt blocks the launch. | [Missing profile and stockout](../tests/test_runtime_admission.py) |
| Restart and renew with restart | [Lifecycle](../vp/lifecycle.py) requires the ID recorded after verified admission and a private project network. An older image cannot authorize restart. | [Runtime updates](../tests/test_update_runtime.py) |
| Restore | [Restore](../vp/restore.py) checks the recovered lock, project and VIPER configuration, Python version and Lean inputs. Revisions that change those inputs require a new launch. | [Drift rejection](../tests/test_restore_launch.py) |
| Explicit upload and peer transfer | [Transfer](../vp/transfer.py) excludes the runtime directories from both direct requests and recursive rsync. | [Real rsync](../tests/test_transfer.py) |
| Release and retry | [Lifecycle](../vp/lifecycle.py) retains failed work. [The publisher](../vp/regional.py) continues the sealed operation after worker removal. | [Handoff](../tests/test_save_handoff.py) and [retry](../tests/test_continuation_retry.py) |

The remaining image list, inspect, prune and delete commands let owners
manage previously created resources. The older lease fields in
[lease validation](../vp/leases.py) reject incompatible records. The
retention reader preserves historical evidence. None selects a worker
installer. Bare VM networking and the separate publisher have independent
purposes. RC-07 does not erase existing images, references or user disks.

### Reproduction

Use the [Lean-enabled builder](runtime-fill.md#preparing-the-builder) with
`leanprover/lean4:v4.37.0`. The RICO lock references a VIPER package whose
wheel compiles Lean. A build using the original Python-only builder failed
before VM allocation because Lake was absent. The extended builder checks
both executables under the unprivileged build account.

The isolated launcher profiles used the normal CLI with the profile directory
redirected for this test. The submitted scripts use the
[VIPER CPU](https://github.com/pvd232/viper/blob/aed2ec680213fd57ac616aa85efa527fc49d9eff/examples/rc07_canary.py)
and [RICO GPU](https://github.com/pvd232/rico-rebuild/blob/037291324ba80a2ad61d4618e9a0f2b4909432f6/tools/rc07_canary.py)
fixture commits. The CPU script checks the Lean link and the sum of integers
through ten. The GPU script checks the L4 model, computes Pearson correlation
on CUDA tensors and synchronizes the device. Each script writes one small
synthetic result. No experiment checkpoints or study scores are involved.
