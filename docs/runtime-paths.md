# Generated paths and worker release

Git treats a symlink as a file, even when it points to a directory. A rule
ending in `/` missed VP's link to the regional Lean cache. Keep the rules
for paths that can be links in each repository's root `.gitignore`.
VIPER also writes the policy when it creates a project.

| Owner | Generated paths | What stays visible |
| --- | --- | --- |
| All three repositories | `.venv`, `/lean/.lake`, Python bytecode, pytest and Ruff caches, package metadata, build and distribution directories | Source, dependency locks, Python version, Lean toolchain and Lake manifests |
| [VIPER](https://github.com/pvd232/viper/tree/runtime-ignore-01) and RICO | Local `.viper` state and temporary `/.viper-fetch.*/` downloads | The entire `.viper/pointers/` tree |
| VIPER starter projects and [RICO](https://github.com/pvd232/rico-rebuild/tree/runtime-ignore-01) | Experiment artifact directories | Plans, journals, resolved configurations and publication records |
| RICO | `/experiments/**/.lake`, restored inputs, root runs, logs and scratch, controller locks, partial GCS downloads and existing data and checkpoint patterns | Input placeholder, experiment run records and paper sources |

The worker installs VP tools and verified runtime layers outside the checkout.
Keep leases, recovery copies and remote staging outside it too. Avoid global
patterns for locks, manifests, arbitrary symlinks or partial files.

## Recovery

Git visibility alone cannot establish whether the worker can be released.
VP checks an untracked link at `lean/.lake` even if Git ignores it. The link
must point directly to the installed project cache directory and the verified
runtime receipt must include `lean/project-lake`. A replacement link, a missing
receipt or an unexpected file still blocks automatic release. A local cache
directory remains disposable. Tracked changes follow normal Git recovery.

## Verification

For each repository, copy the ignore files into an empty Git checkout with
global exclusions disabled. Discover Lake projects from their lakefiles.
Create each cache and the root virtual environment first as directories
with contents and then as symlinks. Inspect Git's untracked file list for
both generated paths and source fixtures. All eight Lake projects passed
(one in VP, one in VIPER, six in RICO). The audit found no new matches
among tracked RICO files and kept all 443 tracked pointer files visible.

The [live VIPER test](https://github.com/pvd232/viper/commit/335d384b902c440fb269f9a3cdcefc5aa2b5b7c3)
ran on a private Spot CPU in us-central1-b through IAP. It required a real
Lean cache symlink resolving to a directory and checked Git's view of that
link and the virtual environment. The save reported zero Git changes, one
VIPER pointer and zero other untracked files. VP released the worker and
boot disk before the publisher finished. The CLI and lease receipts matched.
An independent fetch of the [published result](https://huggingface.co/datasets/pvd232/viper-public-canary/blob/b93a4e689a41386d1f360a024d5ee35f8091fa26/files/benchmarks/ignore01/verified.json)
matched the expected 28 bytes exactly.
