# Starting a private worker from regional storage

[RC-07](../checklists/RC-07.md) requires regional admission on every new
project worker. This includes explicit system images, transfers and restores.
Use bare workers for standalone VMs. Project workers use IAP and private networking.

## Operator setup

1. Run `vp cpu . --ssh --plan --refresh --json`. The missing-profile diagnostic names the required file and scope. Check the
   GitHub origin, revision, cloud project and account. Prepare a trusted
   [builder image](runtime-fill.md) and review the [storage boundary](runtime-storage.md).
2. Create an owner-controlled file at
   `~/.config/vp/runtime/<scope>.json` outside the repository. Use mode 0600.
   Replace the placeholders below. The directory zone must remain fixed for
   that scope. Pin the image digest, including the registry path.
3. With managed folders, provision both the directory and each permitted
   target region before first use. Contents populate on demand. An unprepared
   region cannot serve launches. Use this mode only after accepting the
   limitations of project-level policy visibility. Never accept an observed
   policy version automatically.
4. Preview with `vp cpu . --ssh --nat private --plan --refresh --json` or its GPU
   equivalent. Check the regional reason on the source row. Remove `--plan --refresh`
   to launch. A plan only looks up entries. An unavailable or invalid cache
   stops the configured path. For MCP, connect through the gateway over IAP.
   Direct worker tunnels are limited to bare launches.

```json
{
  "directory_zone": "us-central1-a",
  "image": "REGISTRY/PROJECT/REPOSITORY/IMAGE@sha256:DIGEST",
  "policy": {
    "project": "PROJECT",
    "scope": "SCOPE",
    "worker": "WORKER_EMAIL",
    "builder": "BUILDER_EMAIL",
    "publisher": "PUBLISHER_EMAIL",
    "inherited": {
      "//cloudresourcemanager.googleapis.com/projects/NUMBER": "REVIEWED_ETAG"
    },
    "managed_folders": true
  }
}
```

For private Git fetches the optional top-level `github_secret` names a pinned
Secret Manager version. Keep the credential itself out of this file. Review
the project, build image and policy together before changing any pin.

## Placement and startup

VP pins the boot image and prepares tools, source, Python and any required
Lean layers in the selected region before requesting a VM. The tools archive
uses gzip so a clean base image can decode it without zstd. The verified tools
then decode the other archives. On a stockout
the next region must pass the same checks. The compute response and disks
must match the requested identity, including immutable image IDs.

The worker streams generation-pinned objects, hashes compressed bytes and
unpacks them into a private staging directory. Only a complete verified set
becomes current. The local path rehashes cached archives and extracts afresh.
The worker checks the Git revision, offline environment and package
consistency, then synchronizes and checks a matrix product on GPU. VP reads
the receipt over SSH and compares its manifest fingerprint before announcing
success. A mismatched receipt follows the existing lease rollback path.

In JSON, `preparation_seconds` includes regional lookup and any build waits
across retries. `build_wait_seconds` measures the portion waiting on submitted
or resumed builds. `provisioning_seconds` runs from the final preparation to
the verified SSH readback, including admission retries and worker checks.
Within `worker.timings`, each layer's `read_s` overlaps its
`read_and_extract_s`. The latter includes decompression and validation.
`verify_s` covers the final worker check. These durations overlap and should
not be summed. A local archive hit is distinct from a regional GCS hit.

## Evidence

[Admission.complete](../lean/Admission.lean) proves the decision iff private
placement, mandatory tools, Python and source, regional agreement, boot agreement and equality of the required
and available layer sets all hold. Lists may contain duplicates.
`Admission.staleRegion` rules out reuse across a region change. The module
checks theorem axioms. Run `python3 tools/check_admission.py` to compare the
Lean decoder with [admissible](../vp/cache_launch.py) over all 8,192 cases
for the five supported layer names. Provider evidence, manifest validation,
archive confinement and physical network isolation are assumptions outside
this proof. See the [placement trace](../tests/test_runtime_admission.py),
[worker checks](../tests/test_cache_install.py) and
[CLI rollback tests](../tests/test_cli_examples.py).

## Historical RC-04 review on December 30, 2026

These trials predate RC-07. See [current evidence](runtime-migration.md).

The operator used isolated profiles, private IPv4 workers, IAP and one-hour
Spot limits. Only the launcher read compact receipts. Git fetches, build
outputs and GCS payloads stayed in the cloud. Neither test region had Cloud
NAT. The gateway read back each exact-seed worker's matching manifest over
IAP after enrollment.

| Project and worker | Git commit | Archive and generation | Initial read and extraction | Local replay |
| --- | --- | --- | ---: | ---: |
| VIPER, e2-standard-4, us-central1-a | `ef80dff0abc01483a09e856d41106f4581ac705f` | Source, `1798688823428566` | 0.317 s | 0.061 s |
| RICO, g2-standard-4, asia-east1-b | `2331d5d307c6610354dd85751e3f7597d9256c29` | Source, `1798688953920828` | 2.852 s | 1.684 s |

These single observations are for one archive. They exclude VM creation.
The local replay used a fresh staging directory and the existing compressed
file. The GPU worker verified a synchronized CUDA product, and a separate
gateway session imported VIPER and summed 0 through 15 on the L4 to 120.

The exact-seed trials used wheel SHA-256
`5078eeb8ef54e42e5e6df37b76ed342ad9b53bea664e6cc1c8215bab17869242`.
Cloud Build used image digest
`sha256:8154a5f2db2fb3483fb472e1e37a4b268640a146d133b4eab09d640ebcb8a82b`.
The source build IDs were `682dc828-f244-44d0-96eb-5fee1856489d` and
`d7dfeb96-b102-489f-8d47-dcc08feb075d`. The first attempt exposed
a Docker API mismatch before allocation. The two sandbox steps now request
API 1.41, the version advertised by the Cloud Build daemon.

A separate Iowa test treated the exact CPU image as a compatible donor by
overriding the selection result in the test harness. The worker had to use
the regional Python and Lean archives. It rejected uv's absolute interpreter
alias and the launcher released the VM. The installer now rewrites only
the builder's version-matched CPython alias to a relative sibling. It still
checks the resolved target inside the extracted directory. The remaining
tests for stockout and receipt substitution use simulated provider responses.

On retry in us-central1-b, wheel SHA-256
`16863a0245260be4d433d1101084914da41b30b735c3e9cdd4460dbfd27f17d8`
reused the first zone's source generation and both prebuilt dependencies.
Preparation took 23.862 seconds with no build wait. Provisioning through
receipt readback took 90.000 seconds, including 4.583 seconds for offline
verification. A separate gateway session imported VIPER and replayed all
three archives without downloading any layer.

| Layer | Generation | Regional read and extraction | Local replay |
| --- | --- | ---: | ---: |
| Source | `1798688823428566` | 0.226 s | 0.083 s |
| Python | `1798688844721429` | 2.404 s | 2.129 s |
| Lean | `1798689058443396` | 18.364 s | 17.546 s |

This checks offline startup and receipt verification. Retention, production
activation and experiment publication remain separate rollout steps.
