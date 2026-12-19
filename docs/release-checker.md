# Verifying a release decision

A stale lease can still name a real machine. Before deleting it, VP checks the worker identity and every disk that the deletion would remove. The [Python release path](../dgcloud/leases.py) runs these checks on every worker. A separate development check compares its behavior with a [Lean specification](../lean/Release.lean). Installing VP requires no Lean toolchain.

## What the checker accepts

The request identifies the cloud project, resolved owner and full VM name. The lease records the zone and the expected resource IDs. The worker’s owner label and single owner metadata entry must agree with the caller. Repository metadata must match the lease in presence and value. The workload, lease token and instance identity must also match.

The boot disk must have the expected name and decimal ID. Its nonblank link must match the boot attachment, which must be marked for automatic deletion. An image builder has exactly one extra attachment. That disk must be the named image target, with its own matching ID, the expected link, automatic deletion and a nonboot attachment.

For an authorized release, the only valid trace is one DELETE to the requested instance in the recorded zone. Otherwise the trace must contain zero DELETE requests. Recording an attempt even when the provider returns an error matters. An unsafe request cannot become a safe refusal just because it failed.

## How Python connects to Lean

1. [The case generator](../tools/release_cases.py) snapshots the lease and resource inputs before calling the production `leases.release` function. Its temporary cloud adapter records every attempted DELETE path in order.
2. [The runner](../tools/check_release.py) sends one fresh process the input snapshot, request and trace. The first line carries a random nonce. Each subsequent line is a positional JSON pair containing that nonce and one payload. The runner requires the exact success reply for that invocation.
3. [The Lean executable](../lean/Probe.lean) decodes the three payloads. It derives authorization from the snapshot independently of the Python result. It checks the entire trace, including denials.
4. The runner also challenges the executable with altered frames, including mixed inputs, missing or duplicate deletes and the wrong endpoint. A crash or timeout fails verification.

`Release.correct` proves that the decision procedure agrees with the specified relation in both directions. `Release.unique` establishes that two accepted traces for the same inputs are identical. `Release.reject_mismatch` and `Release.boot_identity` give consequences for rejected and accepted deletions. `Probe.bound` connects successful parsing of the actual input string to the relation on its decoded values.

## Reproduce the check

Use Python 3.11 or later and elan. The [toolchain file](../lean/lean-toolchain) pins Lean. Run from the repository root.

```sh
(cd lean && lake build)
checker=lean/.lake/build/bin/releaseCheck
digest=$(shasum -a 256 "$checker" | cut -d ' ' -f 1)
python3 -B tools/check_release.py "$checker" --sha256 "$digest"
python3 -B -m unittest tests.test_release_policy tests.test_release_checker
```

The digest binds this run to the executable you just built. For an executable supplied by someone else, get the expected digest from a trusted build record. The project’s CI runs the comparison separately from the Python suite.

## What remains to verify

The theorem concerns decoded observations for an existing VM. It assumes that the request identifies the authenticated principal, that the zone and project route are valid, and that the adapter faithfully records the supplied resources and requests. The Python interpreter, process launcher, compiler, file system and provider remain trusted. The comparison exercises a finite set of Python executions. In particular, it cannot exclude a replacement of a cloud resource between the last observation and the provider processing the request.

Worker discovery, child workers, saving, preemption, cleanup of an already absent VM and actual cloud deletion remain separate checks. The [release contract](contract.md#review-and-release) lists the live acceptance requirements.
