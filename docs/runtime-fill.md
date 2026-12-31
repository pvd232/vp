# Filling a regional runtime

[RC-03](../contracts/regional-runtime.md#rc-03--fill-once-and-publish-verified-bytes)
supplies a library interface for [worker admission](../contracts/regional-runtime.md#rc-04--admit-and-start-a-worker-offline).
See [worker admission](runtime-admission.md) to enable regional launches.

## Entry point

Use [Cache](../vp/cache_fill.py) with the frozen project, request and image
selection from the same launch. The caller supplies two independently
authenticated Cloud clients. The launcher owns coordination. The publisher
can read candidates and create immutable objects. The caller also supplies an
[approved storage policy](runtime-storage.md), a stable directory zone, a
trusted image digest and, for private fetches, a Secret Manager version name.

```python
cache = Cache(launcher, publisher, policy, directory_zone, image, github_secret=secret)
# Planning only. A confirmed miss returns None. Denials and corruption raise.
descriptor = cache.lookup(source, request, selection, zone, "python")
# Once placement is selected, before allocating compute.
descriptor = cache.fill(source, request, selection, zone, "python", pinned=digest)
```

Omit `pinned` for the first build. Pass the expected archive SHA-256 for a
replay. Select `tools`, `source`, `python`, `lean/project-lake` or `lean/viper-lake`
separately. System images and VIPER data retain their existing owners. A
source edit can reuse Python and still require a new Git bundle. The storage
key binds the RC-01 layer key, layer type, scope, schema and builder image
digest. Changing the trusted builder starts a new namespace.

## A launch in Taiwan

All launchers in one trust scope must agree on one directory region. Its
bucket holds a small mutable record per key under `control/`. Keep that
region stable across deployments. A directory outage blocks lookup and
publication. Moving it requires a coordinated migration.

1. VP checks the GitHub revision and directory. A Taiwan hit requires a
   registered immutable manifest, the exact generation and matching object
   metadata. An invalid entry stops the launch.
2. If another region has the layer, VP verifies access there and asks GCS
   to rewrite that exact generation to Taiwan. It verifies the resulting
   length and CRC32C. Only JSON records up to 64 KiB pass through the GCS
   record reader. The launcher never downloads the archive.
3. On a global miss, Cloud Build fetches the pinned commit, prepares one
   layer, tests the archive in a fresh offline container and uploads it under
   `candidate/` with a create-only precondition. The final step returns the
   generation, size and SHA-256 to Cloud Build. VP checks the job identity,
   recipe, success and output against candidate metadata.
4. The publisher copies the candidate to a new immutable path under
   `committed/` and writes its manifest. VP publishes the reference by
   replacing the directory record conditionally on its generation. Readers
   never discover objects by listing a prefix. A partial or losing write
   has no directory reference. RC-05 owns reclamation.
5. Another zone in Taiwan reuses that generation. The worker must verify
   SHA-256 while materializing the bytes in RC-04. A metadata check alone
   cannot validate the downloaded contents.

## Recovery

The directory entry carries the owner, expiration, requested digest, build
region, recipe fingerprint and submission token. VP persists intent before
submitting and records the returned ID before polling. A waiter can reclaim
an expired lease and resume the original job, including across regions. An
ambiguous response triggers discovery by unique tag. A second submission
requires a definitive rejection or terminal failure.

If VP stops after saving intent but before receiving an ID and no matching
job is visible, it stops with the token. Reconcile the regional build history
and original launcher before clearing such an intent. A transiently empty
listing does not establish that the request failed. Retain the original
builder digest and secret version during recovery.

## Preparing the builder

Build [the trusted image](../vp/scripts/cache_builder.Dockerfile) on approved
Linux amd64 infrastructure from a reviewed VP checkout. Use `vp/scripts` as
the build context. Configure its full registry reference with `@sha256:`
and the digest. The recipe uses four steps from this same image. The private
fetch credential is a versioned, read-only token limited to the selected
repository and its approved VIPER dependency. Keep credentials out of the
image, checkout, build arguments and archive.

If a locked Python package compiles Lean, extend that image with
[the Lean builder](../tools/lean-builder.Dockerfile). Set the Docker build
argument `BUILDER` to the pinned base reference and `TOOLCHAIN` to the exact
release in the dependency's `lean/lean-toolchain`. Build in Cloud Build and
use the resulting **digest** in the launcher profile. The build checks that
the unprivileged runner can execute Lake and Lean. This compiler stays on
the builder. A project's declared Lean artifacts remain a separate layer.

The build service account needs access to that image and the selected secret
when used. The trusted launcher needs regional build create, get and list
permissions, permission to use the builder identity, and read and conditional
replacement rights confined to the directory's control prefix. Approve
inherited control grants under RC-02. The worker, builder and publisher must
have no control-prefix permissions. A worker pool must support Docker and
the isolated network setup in [the builder](../vp/scripts/cache_builder.py).
A denied setup stops execution. The unprivileged runner receives no host
mounts, GitHub token or Docker socket. Online preparation can reach public
dependencies. Offline verification runs with networking disabled.

## Evidence and limits

[Fill.lean](../lean/Fill.lean) proves that publication requires current
ownership, a live lease, verification and agreement with any pin. After
one successful generation change, the same expected generation cannot
win again. The model assumes atomic conditional writes and fresh generations.
VP checks expiry on the launcher immediately before submitting the write.
GCS enforces the generation condition. It does not enforce a server-side
wall-clock deadline for requests in flight. A successful takeover fences
the previous writer even if its local clock is wrong.

Run `python -B tools/check_fill.py` for the axiom checks and all 24 policy
cases. Run `python -B -m unittest discover -s tests -p 'test_cache_*.py'`
for the provider simulations, including simultaneous misses, takeover
during copy, ambiguous submission, corruption and pin conflicts. The tests
use real temporary Git commits and simulated builds and storage. They do
not certify the Docker environment, inherited access or live publication.
Before enabling admission, exercise a private cold build, interrupt it,
recover the same build ID and compare the worker digest across two regions.
