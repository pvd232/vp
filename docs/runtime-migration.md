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
