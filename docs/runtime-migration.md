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

## Live evidence

VP implementation `344b48399e3b7b5e877742b4de7cec4244a79fee` ran from
wheel SHA-256 `20a0fd42603acd49437f25bd69b02cb8a26d363f77816ea7e261f03c1d830e52`.
Cloud Build used builder digest
`sha256:f3d7b83da313b65ab804670862e19841e067bd552e2c83b8df4812c8f1c4cec4`.
VIPER requested Python 3.13 and RICO pinned 3.13.15. Both plans used
private one-hour Spot workers in Taiwan. The tested images were Ubuntu 24.04
on e2-standard-4 and the CUDA 12.9 Ubuntu 24.04 driver 580 image on
g2-standard-4. A dedicated publisher subnet was missing in Taiwan. We
created a dual-stack subnet there on the existing gateway network with
Private Google Access. No worker used external IPs or a Cloud NAT gateway.

Three reviewers checked the launch paths, images and worker recovery.
Follow-up tests cover the restart, recursive transfer and restore gaps
they identified. All 875 VP tests passed, along with Ruff, Pyrefly,
73 installed help pages, nested packaging and the Lean decision replays.
RICO still reports baseline Ruff and Pyrefly errors in active code
(212 and 380) and archived code (645 and 668). Neither tool flagged the
new fixture. These counts are separate from the VP tests.

The cold CPU recovery exercise terminated the detached observer after
release. The four-second process-exit assertion failed. A subsequent
process check found no matching observer. A manual release retry resumed
operation `a2dc90b6ba1b42449e862be54a0f3683` and the final receipt
retained that ID. This exercises observer loss. The publisher's internal
failed-job queue is covered separately by simulated retry tests.

Times are seconds. Preparation includes build wait. Provision includes
extraction and verification. Save and delete are elapsed times to the first
corresponding CLI progress event. HF confirmation is elapsed time through
client exit. Separate exact seal and provider deletion timestamps were
unavailable. Compute estimates use the interval between first create and
delete progress events at the plan's hourly Spot rate ($0.093096 CPU,
$0.48916 L4). They exclude publisher, disks, storage, transfer and builds.
These estimates are not invoices.

### Warm launch latency

The warm GPU log reported Python at 36 seconds, source at 447 and tools at
468. The 411-second interval includes admission work. RC-03 checks the
directory and replica buckets. RC-04 repeats access verification per layer,
including managed folder snapshots and permission probes. The warm path
reads a manifest and archive metadata. The worker later streams the archive.
During the delay, separate IPv4 and IPv6 probes took about 6.1 seconds each
to connect to Cloud Storage. No per-call trace was collected, so the
contribution of each check remains unknown. Do not infer a Python build or
archive download duration from this label.

The next performance test should time directory access, regional access,
manifest validation and archive metadata separately. Measure shared checks
once per launch and bucket with an explicit policy-change test before
changing the verification scope. Do not persist authorization results across
launches.

### Run receipts

| Run | Zone | Queue | Preparation | Build wait | Provision | Extract | Verify | Save start | Delete start | HF confirmed | Est. compute |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| CPU cold | asia-east1-a | 0 | 887.2 | 677.2 | 110.5 | 20.4 | 6.5 | 1062 | 1113 | 1453 | $0.0047 |
| CPU warm | asia-east1-b | 0 | 96.2 | 0.0 | 113.0 | 21.7 | 6.1 | 262 | 330 | 604 | $0.0050 |
| GPU cold | asia-east1-b | 0 | 1265.2 | 1113.2 | 202.1 | 52.3 | 57.3 | 1612 | 1664 | 1944 | $0.0366 |
| GPU warm | asia-east1-a | 0 | 453.0 | 0.0 | 207.5 | 53.2 | 58.1 | 718 | 766 | 1073 | $0.0368 |

| Run | Worker | Publication operation | Immutable result |
|---|---|---|---|
| CPU cold | `vp-cpu-1798700390-140865529811582` | `a2dc90b6ba1b42449e862be54a0f3683` | [`9765f480e40b76e7ca15853fffae64018452157a`](https://huggingface.co/datasets/pvd232/viper-public-canary/resolve/9765f480e40b76e7ca15853fffae64018452157a/files/benchmarks/rc07/cpu/cold.json) |
| CPU warm | `vp-cpu-1798701515-269056106469282` | `78814f2ea5fd48ec8ac56955a4925387` | [`eef087efdec4114b50dcd04baaae1231e9cfbec8`](https://huggingface.co/datasets/pvd232/viper-public-canary/resolve/eef087efdec4114b50dcd04baaae1231e9cfbec8/files/benchmarks/rc07/cpu/warm.json) |
| GPU cold | `vp-gpu-1798700413-112720619149847` | `871c8166db53466097b10e710d40a51b` | [`ee667b0b654afbb2844d3bc98c8e6534662443fc`](https://huggingface.co/datasets/pvd232/viper-public-canary/resolve/ee667b0b654afbb2844d3bc98c8e6534662443fc/files/benchmarks/rc07/gpu/cold.json) |
| GPU warm | `vp-gpu-1798702070-453703804192` | `7c6643f5aef3438f9befdfd5cf317149` | [`bf44c179110544d29ec897b8f1c38e3db1255cc6`](https://huggingface.co/datasets/pvd232/viper-public-canary/resolve/bf44c179110544d29ec897b8f1c38e3db1255cc6/files/benchmarks/rc07/gpu/warm.json) |

### CPU runtime

`dc2a239e53edf3beb34bf35a746dc383b2cff5b51cb53d27ef7810d53deeef8a`

| Layer | Bytes | Generation | SHA-256 | Origin build |
|---|---:|---|---|---|
| tools | 33784813 | `1798701270654636` | `fa0c99c35fa3b63ef42e13db4f58291e187d12058db1859aad5cebfc789b05a0` | `b702c478-2c8f-40f4-9178-e972d60e81ac` |
| python | 69681818 | `1798700916881769` | `560674de7ac991f6e1708b327d4f83cb582d3242fd1aa4aee21326c11b16b467` | `2137eacc-8fc7-4b02-bcd3-0f96be6e5947` |
| source | 16208094 | `1798701089143320` | `10813e78dd27395a6e7f632d51679f6dfa3c7a9e17976f999974e18f4da81853` | `a425e34b-d5f1-4b4a-94fe-ff478592f365` |
| lean/project-lake | 867739719 | `1798700716277684` | `97b6e5532c78003c7a7dcd3020a8a1d9925345fe19fa800bc139d942fdccfd5a` | `baa01b10-59d9-4a2a-b737-c35c79257053` |

### GPU runtime

`f6c788ce6cc18b7f7a08897e706005907f5d638d17fe5218455f5068cc35575f`

| Layer | Bytes | Generation | SHA-256 | Origin build |
|---|---:|---|---|---|
| tools | 33784813 | `1798701733183293` | `fa0c99c35fa3b63ef42e13db4f58291e187d12058db1859aad5cebfc789b05a0` | `bcb5eefb-3d5f-4117-b742-8022abaae258` |
| python | 3242693870 | `1798701247829383` | `379ea4fb0b9cf634b9a2ad34d01626258e3d3cecabb5df5750ac24714ec6e432` | `48f79167-d805-437e-ba0b-ad4b3b455ca7` |
| source | 399461432 | `1798701552026915` | `cb788f811067ad80a8e24124fe2b924937820224ac925f8f5510b74b61dbea64` | `9fe967c1-0214-4884-9bc4-a8c6ebca93c6` |

The warm runs used new disks in a second zone, no local extraction, identical
runtime IDs, origin builds, object generations and hashes, and zero build wait.
All four workers had private interfaces and were accessed through the MCP
gateway over IAP using a separate enrollment probe. Each save recorded zero
Git changes and one new VIPER pointer. The launcher independently compared
the pinned result bytes and checked worker, publisher and boot disk absence
before deleting only the corresponding staging objects and detached test
workspace. The regional caches and independent user resources remain.

## RC-07-speed follow-up

Warm admission now checks each distinct bucket once in the initial
placement. The active retention reader hands off its directory check once.
The regional check covers consecutive hits. A miss clears the shared checks
before normal fill, and a different region requires fresh evidence. Each
archive still requires a valid manifest, matching identity, generation,
metadata and checksums. Progress distinguishes checking a layer from
filling it.

We timed one real admission per configuration against the Taiwan objects
above. The probe used a fresh process and the regular reader and placement
preparation. It rejected builds, writes to replicas and VM insertion. It
compared each generation, SHA-256 and origin build with its cold receipt.
The interval includes reader registration and removal. It excludes source
checkout, placement, allocation and the worker itself.

| Warm admission | Bucket audits | Elapsed seconds |
|---|---:|---:|
| RC-07 GPU | 10 | 77.1 |
| Intermediate GPU with separate reader check | 3 | 31.6 |
| RC-07-speed GPU | 2 | 28.1 |
| RC-07-speed CPU | 2 | 33.3 |

Network conditions varied. The timings illustrate individual runs. The
four full publications above used RC-07. The follow-up was tested through
live admission without provisioning additional workers.

## RC-08 warm admission

On December 31, 2026, all ten live Taiwan admissions finished in under five
seconds. This interval starts before registering the retention reader and
ends after removing it. It excludes Git checkout, placement, profile
initialization, VM creation, downloads and workload execution.

| Project | Region | Layers | Five consecutive samples in seconds | Median |
|---|---|---:|---|---:|
| VIPER CPU | asia-east1 | 4 | 4.272, 4.078, 4.024, 3.891, 4.155 | 4.078 |
| RICO GPU | asia-east1 | 3 | 4.002, 3.984, 3.954, 3.768, 3.992 | 3.984 |

Each project used one CLI process, a fresh cache profile and reader per
trial, and the same pinned RC-07 revisions and regional objects listed above.
The launcher could reuse existing HTTPS connections. For each trial the
probe called `cache.registry.reading(zone)`, passed that reader to
`Launch.prepare`, and checked each layer's generation, SHA-256 and origin
build against the cold receipt. All trials used two bucket audits and zero
build time. The probe prohibited builds, replica commits and VM allocation.
The numbers describe a warm cache under the measured network conditions.
They are not a latency guarantee or a new test of publication.

The launcher overlaps the directory audit with a read-only audit of the
predicted region. It rechecks the actual region if placement changes.
Project and revision checks run once per batch. Manifest reads use the
directory generation as a precondition and check length, encoding, both
provider checksums and the manifest fingerprint. Archive metadata is read
concurrently using a path derived from the expected key.

For managed folders, metadata reads may start after access probes authorize
the bucket. The second policy snapshot must still agree before a result
can be used, a missing layer filled or a worker allocated. A change aborts
the batch. Cold writes remain sequential. HTTPS connections are scoped to
the cloud identity and origin. The pool never retries a write.

## RC-09 regional admission with a silent storage address

The Mac observed one Google Storage address accepting no TCP connections.
Waiting 30 seconds for each address in sequence stalled several independent
checks. VP now starts a second TCP connection after 60 ms and staggers
additional attempts under one three-second TCP deadline per new connection.
The winner uses the original hostname for TLS. Losing sockets close before
the HTTP request and never carry credentials. A configured proxy retains
its own connection policy.

VP checks the GitHub revision during placement. The first batch consumes
that check once for the same origin, branch and commit. It reuses the
frozen plan only for the matching scope, revision, worker kind and pinned
image. Bucket checks overlap with publisher TLS setup. A mutable control
record now supplies both its bytes and generation in one response. VP
checks size, encoding, CRC32C and MD5 before using it. Conditional writes
still compare the generation, and committed manifests remain pinned.

### Mac verification on December 31, 2026

The installed VP build from `08b1916` ran against the live Taiwan caches
in `asia-east1-a`. The probe placed a simulated, never-writable socket
first on every new direct GCS connection. The remaining DNS addresses,
TLS handshakes, authorization checks and storage operations were live.
It checked that every simulated socket closed and each layer matched
the RC-07 cold receipt by key, generation, SHA-256 and build ID.

| Project | Layers | Admission through reader cleanup, seconds | Median | Slowest |
|---|---:|---|---:|---:|
| VIPER CPU | 4 | 4.212, 3.904, 3.189, 3.252, 3.447 | 3.447 | 4.212 |
| RICO L4 | 3 | 4.815, 4.065, 3.977, 3.892, 3.186 | 3.977 | 4.815 |

Timing starts before `Launch.reading`, includes `Launch.prepare` and ends
after reader removal. Each project used one process with a fresh runtime
profile per trial and reusable launcher connections. The first sample
includes initial cache connections. Authentication, Git checkout, revision
verification, placement, initial plan construction and profile setup precede
the timer. These measurements exclude builds, allocation, worker downloads
and publication. The probe disabled fills and allocation and confirmed
that no reader remained.

This test covers one silent TCP address with healthy alternatives. DNS
delays, an unresponsive service after connection, and a regional outage
can still delay or prevent admission. VP never treats a timeout as a cache miss.

## RC-10 launch previews

The launcher previously used the full launch checkout for a preview. The default
forecast now reads committed project and cost metadata, checks the boot image,
and ranks eligible placements. The GitHub branch advertisement determines
which objects can be read locally. If that commit is absent, VP requests a
filtered, single-revision fetch in temporary storage. VP skips the working tree
scan and dependency lock for forecasts. It never uses forecast entries to
authorize a launch. Use `--plan --refresh` for full regional verification.

### Mac verification on December 31, 2026

Timed installed VP at 257070e from outside a repository. Each measurement
includes the Git wrapper, CLI startup, authentication when needed, Git source
resolution, placement, pricing, JSON output and exit. The Taiwan commands
used the local VIPER checkout and GitHub RICO URL on `test/rc-07` with
`--zone asia-east1-a --nat private --ssh --spot --duration 1h --json --plan`.
Shapes were e2-standard-4 and g2-standard-4. The broad commands were
`vp cpu --plan --json` and `vp gpu --plan --json`. A miss means no matching
two-minute report. The hourly price and broad inventory caches were populated.
Numbers in parentheses give forecast cache status and scored zones over
ranked zones. All ranked zones had compute quotes.

| Search | Elapsed seconds in invocation order |
|---|---|
| VIPER CPU, Taiwan | 4.465 (miss, 1/1), 0.981 (hit, 1/1), 1.139 (hit, 1/1), 1.654 (hit, 1/1) |
| RICO L4, Taiwan | 4.649 (miss, 1/1), 2.020 (hit, 1/1), 1.672 (hit, 1/1), 2.107 (hit, 1/1) |
| CPU, US | 4.626 (miss, 25/28), 4.583 (miss, 25/28), 4.461 (miss, 26/28) |
| GPU, worldwide | 5.517 (miss, 41/42), 3.486 (miss, 42/42), 0.549 (hit, 42/42) |

At ad10ab8 VP schedules regions with more zones first. The following
runs changed the lease to eight hours for all four searches, forcing
separate forecast keys. These are independent invocations in order.

| Search | Elapsed seconds in invocation order |
|---|---|
| VIPER CPU, Taiwan | 3.419 (miss, 1/1), 1.286 (hit, 1/1), 1.131 (hit, 1/1) |
| RICO L4, Taiwan | 4.699 (miss, 1/1), 1.928 (hit, 1/1), 1.602 (hit, 1/1) |
| CPU, US | 5.781 (miss, 25/28), 4.032 (miss, 25/28), 4.461 (miss, 26/28) |
| GPU, worldwide | 4.788 (miss, 40/42), 4.462 (miss, 40/42), 4.803 (miss, 41/42) |

These results do not establish a five-second upper bound. Authentication,
a GitHub probe, a first-time fetch, cold catalogs and mandatory network
checks can still take longer. In development a CPU plan took 29.361 seconds
before removal of the working tree scan. The timing did not isolate that delay.
A two-second socket timeout applies to optional capacity queries in the
ordinary forecast. Missing capacity stays unknown and partial reports cannot
populate the two-minute cache. Use `--refresh` for full checks. No benchmark
allocated a worker or changed cloud resources.

## RC-11 broad Spot forecasts

The two-second capacity timeout in RC-10 dropped real scores. Iowa
returned valid responses after that cutoff. Forecasts now open Compute TLS
connections during authentication, then use the regular API timeout. Each
zonal query still checks the exact placement, shape, model and instance count.
If a provider call fails, VP reports the gap and retains valid sibling scores
for the next preview. Launch admission always requests independent advice.

A Spot capacity request omits the lease duration. A duration change therefore
keeps the original per-zone observation for up to 120 seconds and recalculates
placement costs. The clock starts before the original request. The score
cache contains no credentials. Its key includes both principals, cloud project,
worker kind, machine, model and accelerator configuration. The current inventory
and network checks decide which zones can use those scores.

### Installed Mac measurements on December 31, 2026

From outside a checkout, time `vp cpu --plan --json` and `vp gpu --plan --json`
through process exit. These runs included the Git wrapper. They used the
existing hourly catalog and inventory caches. Compare the exact zone sets
with a full-timeout baseline and require a finite probability, a finite
uptime and a positive price for every zone. A zero probability is valid.
The baseline before overlapping TLS setup took 6.189 and 5.835 seconds for
CPU and 6.374 and 5.835 seconds for GPU.

| Installed command | CPU, 28 zones | GPU, 42 zones |
|---|---:|---:|
| Default, fresh capacity | 3.656 s | 4.142 s |
| Change duration to 17 hours | 2.494 s | 3.121 s |
| Repeat default, matching report | 0.345 s | 0.279 s |

On a repeat after the scores expired, fdbe8c0 took 26.357 seconds for
CPU and 5.562 seconds for GPU. The first CPU score request started about
24.42 seconds after opening the output file. This measurement cannot
attribute that interval to any one dependency.

Revision c22a1a5 lets authentication finish independently of speculative
connections and skips SDK update checks during token lookup. After the
next expiration, we measured wall time around the installed subprocess
with output captured in memory. Monotonic timings agreed within 1 ms.

| Final installed run | CPU, 28 zones | GPU, 42 zones |
|---|---:|---:|
| Default, fresh capacity | 3.927 s | 3.843 s |
| Change duration to 22 hours | 2.228 s | 2.664 s |
| Repeat default, matching report | 0.612 s | 0.404 s |

Both fresh results omitted `preview_age_seconds` and had zero rows with
`advice_cached`. The duration change reused each original score and
timestamp. Every timed command in the tables above returned the full
baseline zone set with prices, capacity scores and uptime estimates.
The five-second target is a measured result. A cold price catalog, slow
authentication or a delayed provider response can still take longer.
No VM was allocated.
