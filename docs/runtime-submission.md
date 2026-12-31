# Submit a VIPER workload

Use `--run` when VP should run one Python entry point, save its outputs and
release the worker. Without it, a launch stays interactive. Both CPU and
GPU submissions need a [regional profile](runtime-admission.md), a committed
GCS workspace, and a [private handoff file](recovery.md) outside the checkout.
The environment must install VIPER with its GCS and Hugging Face clients.
Pass `--nat private` and an explicit `--handoff` path on every submission,
even with a saved GPU default.
Submitted workers use IAP directly and skip automatic [MCP gateway
enrollment](gateway.md#install-and-enroll).

**Check the destination before submitting.** A handoff can publish every
eligible VIPER snapshot in the workspace to the configured public dataset.
Use a clean project containing only outputs intended for that destination.

```sh
vp cpu . --ssh --nat private --handoff ~/.config/vp/handoff.json --plan --run train.py
vp gpu . --ssh --nat private --handoff ~/.config/vp/handoff.json --json --run train.py 7
```

Put VP options before `--run`. Everything after the relative Python filename
goes to the script as literal arguments. VP sends them over IAP and runs the
script from the checkout with its own virtual environment. Worker output is
suppressed. Use VIPER to persist results. The script must leave at least one
eligible output for the handoff. A plan does not execute the script.

## What survives each transition

1. The launcher checks regional runtime availability. Before creating the
   worker it checks for the isolated dual-stack `vp-gateway` subnet in the
   worker region. A missing subnet blocks submission. The publisher has
   outbound IPv6 and Private Google Access. There is no IPv4 NAT fallback.
   Dependencies that require IPv4 during preparation belong in Cloud Build.
2. VP verifies the worker before starting the script. If the script or IAP
   connection fails, inspect the named worker before retrying. VP does not
   automatically rerun it. Spot interruption and the VM deadline still apply.
3. VP seals the workspace against new writers. The worker saves source
   recovery to GCS and asks VIPER to stage outputs. The lease records the
   save ID and nonempty operation ID together. Empty or incomplete evidence
   cancels normal release. A failed seal can leave the workspace read-only.
   Preserve its disk and staging bucket while diagnosing the failure.
4. VP detaches the workspace and confirms worker removal before starting
   the publisher. A detached observer on the launcher coordinates the CPU.
   The publisher uses a trusted image and reads the workspace as data.
   Neither the launcher nor the gateway downloads checkpoints or archives.
5. VIPER resumes the original operation. The publisher rechecks every
   immutable copy through VIPER, including the manifest and its member
   bytes. VP saves a compact receipt with the operation, repository, copy
   count, first commit and manifest, and a digest over the ordered commit
   and manifest pairs. The retained workspace holds the full proofs.

## Recovery

The client waits up to 15 minutes after release. A timeout leaves the
observer running. A missing proof, failed job or lost observer is pending
until verified. Inspect the lease and adjacent `.cpu.log` in
`~/.local/state/vp/leases/<owner>/`. After checking the cause, run
`vp release FULL_WORKER_NAME` from the original launcher with the same
account. Use the original VM name even after it has gone. A role such as
`gpu` could select a different worker. Do not use `--discard` for recovery.
A successful retry command can mean the observer has resumed. Confirm the
original operation ID and publication receipt in the lease before treating
the result as published. A manual
retry resets failed VIPER jobs once per request and keeps completed copies.
Retry limits still apply. Repeating a successful release reuses its receipt.

The workspace disk, source recovery and staging bucket have separate
lifetimes from the [runtime cache](runtime-retention.md). They can incur
storage charges after compute ends. Review them separately before removal.

## Verification

[Handoff.lean](../lean/Handoff.lean) models the two evidence decisions.
Run `python3 -B tools/check_handoff.py` to compare all 512 Boolean cases
with the [production predicates](../vp/handoff.py). The model assumes
truthful observations from the worker, provider and trusted publisher.
The [save](../tests/test_submission_save.py), [retry](../tests/test_continuation_retry.py)
and [readback](../tests/test_delegated.py) tests exercise those boundaries.

## Live review on December 31, 2026

The [synthetic VIPER fixture](https://github.com/pvd232/viper/tree/bec91fcd08f82f3f2e7ba0d926653ab93b4ea1a4)
writes one 28-byte JSON result. We used private one-hour Spot CPU leases
in Iowa and an independent IPv6 publisher. No GPU was needed for this test.

- The first environment lacked the Hub client. Recovery reached GCS, but
  the seal failed and normal release stopped. We explicitly retired that
  disposable VM with its workspace preserved. Submitted startup now checks
  both optional clients before execution.
- The second worker ran the entry point. The first release attempt stopped
  on the runtime-generated Lean link. Git ignores a directory named
  `.lake/` but still reports the symlink. We updated the recovery module on
  the worker after checking its old and new digests. Only the expected
  link with a verified regional Lean layer gets an exemption.
- A busy mount prevented the first detach. Normal release resumed using
  the same operation after readers drained. The final package also retries
  a busy unmount up to three times before returning control to the operator.
  That automatic retry was tested with simulated busy and clear responses.
- The publisher ran after the original VM and boot disk were released.
  VIPER verified one copy. We independently fetched the [immutable result](https://huggingface.co/datasets/pvd232/viper-public-canary/resolve/ae158c44b49eaf79a20a9caf90b6cc4c4e5fb5d2/files/benchmarks/rc06/verified.json)
  and compared all bytes. Repeating release returned the identical stored
  proof without creating a new publisher.

| Evidence | Value |
| --- | --- |
| Submitted wheel SHA-256 | `bbf5501f7cdb0204388675a2834de7063c2e5b098518ba8adfd512565c7623d4` |
| Updated worker recovery module SHA-256 | `76f9b2822d899e9446da1466e1c5068df21b291366dd3e35ffd6536d35e55d4e` |
| Offline-tested final wheel SHA-256 | `52da57ca52daee7421dd49875b5727444fdadfde60a149042f2ee035204bb022` |
| VIPER operation | `c2384147083541d8bc22032dbf10a64a` |
| Manifest revision | `0f80fd7d030ffa44a35ea0e3c5dd5211fcff79f6e902ef98fd9c27591ac071dc` |
| File SHA-256 | `4a577957de2dc50c7b4ecfe875f183b553a125a8c392941426ebca0510d610c7` |

This checks a small Hub file. Large uploads may require IPv4-only endpoints.
If those are unreachable the operation must remain pending. This test does
not establish large checkpoint transfer or GPU performance.
