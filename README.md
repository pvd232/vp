# VP

Start a private CPU or GPU worker on Google Cloud from a Git checkout. VP pins the selected commit, sets up the Python environment and prints a connection command. A time limit bounds each lease.

This is an alpha preview for macOS and Linux. Start with a private development project and a trusted checkout. The [release contract](docs/contract.md) describes the remaining acceptance tests.

## Quick start

Projectless SSH workers default to `--nat auto` unless the profile requires an existing gateway. Try `vp gpu --bare --ssh --plan` or `vp cpu --bare --ssh --plan` from any directory. VP uses Private Google Access where enabled, otherwise it reuses a managed gateway or creates a temporary one. Automatic ranking adds the [hourly cost of a new NAT IP](https://cloud.google.com/nat/pricing) ($0.005) to compute before weighting availability and latency. It excludes traffic and per-VM gateway charges. USD/h and Cost show compute alone.

Use `vp gpu --bare --ssh --nat private --plan` to require Private Google Access without creating a gateway. A fresh private forecast checks the default subnet and leaves its settings untouched. It does not isolate workers from an existing gateway. Auto previews cache subnet settings by account, project and region for seven days. Use `--refresh` to refresh subnet settings and prices. VP rechecks the selected subnet before creating the VM.

Every project launch requires a pushed GitHub revision, committed `.python-version`, `pyproject.toml` and `uv.lock`, and an approved [regional runtime profile](docs/runtime-admission.md). VP uses Private Google Access for storage and SSH or [gateway MCP](docs/gateway.md) over IAP for access. A missing profile stops the launch before allocation. Choose a region or zone prepared for the profile.

Cloud Build prepares missing layers. VP verifies their regional copies before allocating compute. See [runtime retention](docs/runtime-retention.md) for recovery pins and collection, and [VIPER submissions](docs/runtime-submission.md) to run a script through publication. If you just need a VM without a project, choose `--bare`.

**[Start here · Your first worker](docs/first-worker.md)** walks through installation, sign-in, a launch preview and cleanup. Expand a troubleshooting section only when you need it.

Run this in a configured GitHub checkout. If you already have an active Google CLI account and project, confirm them. Otherwise, name the account, sign in and choose a project with billing enabled. VP prepares worker access and networking. These project changes persist after release.

```sh
vp init
vp cpu --ssh --nat private --standard --duration 30m --plan
```

Check the project, branch and commit. VP reads the selected commit directly for a local checkout. For a GitHub URL, it checks the advertised branch tip and reads that commit from a matching local repository when available. Otherwise it fetches one revision into a temporary bare repository, requesting small blobs first. It skips packaging.

A normal plan forecasts placement and cost using committed files. It skips the working tree scan and dependency lock. It leaves regional runtime and publisher access unchecked. Add `--refresh` for live verification, including current prices, image, permissions and regional manifests. Upload, restore and submitted-job previews also run additional checks. Every actual launch independently verifies its inputs and access.

Ordinary CPU and GPU plans reuse local pricing tables for up to 24 hours. The plan shows the oldest price timestamp in UTC (`catalog_fetched_utc` in JSON). Use `--plan --refresh` to request current quotes. Launches retain their one-hour price cache and existing quota fallback.

VP can reuse a complete matching forecast for up to two minutes. The CLI shows its age and JSON includes `preview_age_seconds`. Broad searches can reuse machine and region inventory for an hour. JSON includes `inventory_checked_at` in Unix seconds.

Changing a Spot lease duration recalculates costs and ranking. Broad plans can reuse individual capacity scores for up to two minutes from the original observation when the cloud identity, project, zone and hardware match. JSON marks those rows with `advice_cached` and preserves `checked_at`. VP requests missing scores with the full provider timeout. A provider failure can still leave a zone unscored. Use `--refresh` to bypass forecast caches. Launches always get independent capacity advice.

Project launches default to private SSH even if you saved a tunnel or gateway for bare workers. When you see **Ranked zones**, remove `--plan` to start billable compute.

`vp cpu --plan` and `vp gpu --plan` keep each ranked offer on one line, even in narrow terminals. Pipe the output to `less -S` to scroll horizontally. A dash (—) marks an unavailable value. **Latency** shows SSH round-trip time, with `~` for estimates. **USD/h** is the hourly compute rate. **Cost** estimates the known charges for the requested runtime (four hours by default). Without a workload declaration it shows compute only.

### Workload costs

To rank CPU and GPU launches by known workload cost, declare the expected bytes in the project’s `pyproject.toml`. For example, this project reads 4 GiB from a US multi-region Standard bucket and publishes 1 GiB to North America.

```toml
[tool.vp.cost]
location = "US"
input_bytes = 4294967296
output_bytes = 1073741824
egress_destination = "north-america"
storage_hours = 1
publisher_seconds = 180
```

Only location and input size are required. To derive the size from Git, replace `input_bytes` with `input_manifest = "inputs.json"`, `bucket = "my-bucket"` and `input_paths = ["replicas.*.files.checkpoint"]`. Each dotted path selects JSON objects containing a GCS `remote_path` and integer `bytes`. A star expands one level of object keys. VP reads the pinned manifest (up to 8 MiB), counts each URI once and assumes one cold read. It never downloads those objects for pricing. Restores and SCP launches skip this assumption.

VP adds priced transfers, disks, regional storage, gateway and address charges to compute before weighting by obtainability and bounded latency. Missing regional prices lower priority. `--plan --json` lists each zone’s `cost_usd`, component estimates and missing inputs in `cost_breakdown`. Estimates exclude retries, credits, API requests, unmeasured tunnel traffic and undeclared usage. Public output means expected wire bytes. Give an effective `egress_usd_per_gib` instead of the North America scenario for other routes. A regional handoff adds seven days of soft-deleted storage. Publisher duration applies only with handoff enabled.

The publisher runs separately from the worker. [Submitted CPU and GPU jobs](docs/runtime-submission.md) use outbound IPv6 with no Cloud NAT fallback. An [interactive GPU handoff](docs/recovery.md#publisher-networking) prefers an external IPv4 address and can use Cloud NAT when policy denies that address.

CPU and GPU previews and `vp spot` show the [regional location](https://cloud.google.com/compute/docs/regions-zones) next to each placement. Miles measure straight-line distance between approximate city centers. Zones in one region share a location.

The heading names the reference city. On a laptop this is the representative city for the system time zone, which can be far from your actual location. Use `TZ=America/Chicago vp cpu --plan` to choose a different time zone for a preview. On a VP worker the reference is its own region. If either endpoint is unknown, **Distance** shows a dash. JSON includes `distance_origin` and the available `city` and `distance_miles` fields on ranked rows.

```sh
vp cpu --ssh --nat private --standard --duration 30m
```

Run `exit` to disconnect, then `vp release cpu` on the launching computer to retire the worker. To preserve changes, [configure recovery before launch](#pick-up-where-you-left-off).

CPU and GPU leases default to four hours. Override with `--duration` or in your project configuration. The default GPU machine is `g2-standard-4` (L4).

Run `vp gpu --spot --gpu nvidia-rtx-pro-6000 --plan` to preview a compatible machine and its hourly rate. Use the exact identifier from `vp gpu list asia-east1 --json`. Both `vp gpu` and `vp spot gpu` use the same selection rules.

- For built-in GPUs, VP reads Compute machine types in the requested locations. It excludes fractional G4 machines and picks the fewest whole GPUs, then the fewest vCPUs, then the first machine name alphabetically. **Some GPUs are only available in multi-GPU machines.** Use `--count 1` to require exactly one. Discovery requires `compute.machineTypes.list`.
- For attachable GPUs such as T4, VP uses `n1-standard-4` by default. Use `--machine n1-highmem-8 --gpu nvidia-tesla-t4 --count 2` to specify a host and count.
- Explicit hardware flags override project hardware defaults. Use `--machine` alone for a specific bundled machine. Use `--region` or `--zone` to constrain placement. Google Cloud determines quota and live capacity.

```sh
vp gpu --ssh --nat private --spot --duration 4h
```

Use the SSH command printed at launch. Each running worker receives its own verified SSH shortcut, such as `ssh gpu-work-research-lab` and `ssh gpu-work-research-lab-2`. Refreshing a different worker preserves the existing running workers’ shortcuts. A fresh inventory removes expired routes for the selected account and project. The short aliases `ssh cpu` and `ssh gpu` follow account and project switches made through VP. After an external gcloud switch, refresh an existing worker with `vp ssh cpu` or `vp ssh gpu`. To connect from another computer, run `vp ssh cpu` or `vp ssh gpu` there. For multiple matching workers, supply the full `VM_NAME` shown by `vp status`. The launch receipt labels this identifier **VM name**.

### Transfer files

```sh
vp cpu bami --scp ./data
vp gpu bami --scp ./data
vp gpu bami --scp cpu:inputs
vp scp cpu:data gpu:
vp scp ./data gpu:
vp scp gpu:results/ ./results
vp scp ./data cpu: --plan
```

Launch with `--scp` to copy only the named data into the project after setup and enter SSH in an interactive terminal. The checkout, offline runtime checks, recovery replay and save services still run. Automatic VIPER hydration and configured input downloads are skipped for this launch. A regular launch resolves pinned inputs and defers historical data unless CPU hydration is explicitly enabled.

When launched with the same checkout, one CPU and one GPU belonging to the same user and cloud project automatically exchange public keys over verified SSH. Each VM allows its peer to run restricted rsync in that checkout from the peer’s private IP. Run `vp scp ./data gpu:` on the CPU even when your computer is offline. To repair pairing, run `vp ssh gpu` on your launch computer. When several CPUs or GPUs are running, specify both full VM names: `vp ssh gpu GPU_VM_NAME --peer CPU_VM_NAME`.

For interactive shells, run `vp ssh gpu --pair` once on your launch computer with both workers running. This grants mutual shell access as the VM user, including files outside the checkout. Each worker inherits this choice for the same launch account, cloud project and repository, even when launched alone. Start both project workers from the approved launcher. From the CPU run `vp ssh gpu`, or run `vp ssh cpu` from the GPU. The shell uses a separate key with forwarding disabled.

For a worker-to-worker copy initiated on your computer, the launch computer verifies both VMs over IAP and opens a temporary SSH agent restricted to the two hosts for 120 seconds of authentication. The source sends files over private SSH to the destination. Both must permit private SSH connectivity. Payloads stay off the launch computer. No credential is installed by the transfer.
 Standalone `scp` uses a running worker only. Paths after the colon start in its launch checkout. Use a full VM name for multiple matches. Specify `--account NAME` to select a saved profile once. Preview with `--plan`.

Transfers use rsync over SSH, show progress, and leave unrelated destination files alone. Rerun a transfer to resume. Existing matching paths can be overwritten. Symlinks, Git internals, and common credential files are skipped. Only transfer data you intend to share. The regular save policy applies to completed files. Use ignored paths for disposable inputs and VIPER for durable artifacts. Untracked binaries outside those paths can make a save partial and block release.

### Automatic bare worker tunnels

In `~/.config/vp/config.toml`, map each profile, project and machine type to its own Secret Manager secret name. Set the account email to bind the profile to its principal.

```toml
[work.example-project]
account = "user@example.org"
[work.example-project.cpu]
tunnel = "bami-cpu-work"
[work.example-project.gpu]
tunnel = ["bami-gpu-work", "bami-gpu-work-2"]
```

Configure only existing secrets, each with a distinct tunnel ID. A single secret name or an ordered list is valid per worker type. When launching from a pool, VP selects the first unreserved secret before placement. An explicitly named secret is always honored; use `--ssh` to skip the tunnel or `--tunnel SECRET_NAME` to choose a particular slot or attach an existing worker. A project checkout cannot supply credentials or tunnel defaults.

### Git access over SSH

Agent forwarding defaults to off. To use your local SSH agent on trusted CPU and GPU workers, add the following to `~/.config/vp/config.toml`. Only the launching user's configuration can enable forwarding. VP enables it only for a known NAT-backed lease. Private Google Access workers and workers without a matching lease keep forwarding disabled.

```toml
[ssh]
forward_agent = true
```

New launches pick up the setting automatically. For a running worker, refresh its alias with `vp ssh cpu` or `vp ssh gpu` and reconnect. While the session is open, the worker can request signatures from your agent. Private keys stay on your computer. Add `-a` to the printed SSH command to disable forwarding for one connection.

## How VP chooses a zone

Use a command for the action, a positional argument for its target and options for filters or output. These commands query inventory without launching workers.

```sh
vp target list
vp region list
vp zone list asia-east1
vp cpu list asia-east1
vp gpu list asia-east1
vp tunnel list
vp access list
vp account list
vp project list
vp bucket list
vp image list
vp nat list
vp restore list --all
```

Use the exact name from `vp target list` when several workers share a role. CPU discovery requires `compute.machineTypes.list`. Region discovery uses `compute.regions.list`. Tunnel discovery shows configured names only. Access discovery checks the worker service account’s direct Owner grant.

Run `vp gpu list asia-east1` to list GPU types and their zones in one region. Add `--json` for provider identifiers. This read-only catalog groups each GPU across zones and omits virtual workstation variants. It requires `compute.regions.get` and `compute.acceleratorTypes.list`. Quota and live capacity can vary. The default worker planning role omits both machine and accelerator listing permissions. Use a launch account with those permissions for hardware discovery.

Use `vp spot cpu` or `vp spot gpu` to compare Spot and Standard prices. Preview the launch order with `vp cpu --spot --plan` or `vp gpu --standard --duration 8h --plan`. CPU and GPU workers default to interruptible Spot capacity. Use `--standard` for uninterrupted scheduling or leases under one hour. CPUs default to US regions. GPUs search all regions returned by Compute Engine. Limit the search with `--region us` or a specific region. Set `gcp.regions` to change the search area. A pinned zone or region still receives a price lookup and, where supported, capacity advice. Use `vp spot gpu --region asia-east1` to check both rates for one region.

The CLI discovers machine availability and checks networking. Compute Engine decides quota, hardware compatibility and admission. CPU and GPU plans, launches and Spot comparisons minimize hourly compute price divided by obtainability, multiplied by `1 + 0.15 × ms / (ms + 100)`. Latency adds at most 15% to the ranking score and never changes the quote. Missing forecasts use 50% and unknown latency uses 100 ms for ranking only. Zero probability and missing prices sort last. Ready gateways on launch and preview, data locality and advisor order break ties.

VP discovers hourly machine prices from Google Cloud’s regional pricing tables, including Spot, Standard and Flex-start rates when published. Machine types without published totals use Compute machine metadata and unambiguous components from the public Cloud Billing catalog, which also supplies separately attached GPU and boot disk rates. For shared-core VMs, VP uses bundled F1/G1 billing rates and estimates missing E2 totals from fractional vCPUs (0.25, 0.5 or 1) and memory, including custom sizes. It never charges for both visible guest CPUs on these E2 shapes. A dash in a price column means the quote is unknown. Unpublished or ambiguous prices remain unavailable; placement still uses provider eligibility and capacity forecasts. Plans without a workload declaration exclude disks and networking. `vp cost` includes boot disk charges and uses observed runtime. The preview groups consecutive zones with identical offers. Use `--json` for individual zones and their available `compute_usd_per_hour` and `rate_model` fields.

### CPU and GPU latency

After a successful CPU or GPU checkout, a detached process verifies the worker over SSH through IAP, discards a warm-up echo and times five more. VP stores up to 64 session medians per machine, origin and destination for 30 days, with a seven-day half-life. Delete `~/.cache/vp/ssh-rtt-v1` to clear local history.

**Shared latency is on by default.** VP sends the nearest Google Cloud region to the time-zone reference point, the worker region and the rounded session median in milliseconds to the VP Cloud Run service over HTTPS. The payload excludes hostnames, exact coordinates, accounts and project IDs. The network provider can see the caller IP. Set `VP_TELEMETRY=0` to disable both uploads and shared lookups while retaining local estimates.

The service returns regional estimates after three accepted sessions, with a seven-day half-life and a 30-day inactivity cutoff. A background refresh caches results under `~/.cache/vp/regional-rtt` for an hour, with up to a day of offline reuse. A slow refresh may only benefit a later command. Local measurements take priority over shared estimates, which take priority over interpolation. Previews never probe a worker.

A tilde on an SSH time marks a prediction. VP fits a straight line to at least four distinct distances in the same geographic group, within the observed range. The fit must predict held-out regions better than a constant median. A direct reading always wins. JSON distinguishes `ssh_rtt_ms` from `estimated_ssh_rtt_ms`.

## Check your workers

```sh
vp status
vp cost gpu --duration 2h
vp time --json
vp help cost
```

Run `vp help` for the command list. Every command has examples. For nested commands, try `vp help image inspect`. See [command output](docs/distribution.md#command-output) for scripting and exit codes.

Preview a six-hour lease with `vp renew VM_NAME --duration 6h --plan`. The `--duration` value sets the total running-time budget across all boots. Choose a duration from the current remaining time through Google's 120-day maximum, with a 30-second minimum. The command updates a stopped VM in place. For a running VM, use `--restart` to stop, update, and restart it. Spot restarts depend on available capacity.

## Choosing a repository

From any directory, use a short name such as `vp cpu model --plan` or `vp gpu model --duration 2h --plan`. VP first checks the signed-in GitHub CLI account for an exact repository name. It then checks accessible private, organization and collaborator repositories. If several match, supply the full Git URL. The preview shows the selected owner, branch and commit.

With no GitHub match or no signed-in GitHub CLI, VP looks for a local checkout in the current directory, `~/projects` and `~/Developer`, including one level of project folders. Use `.`, `./model`, an absolute path or a full URL to select the source directly. Omitting the project uses the current checkout.

To reuse a [regional GPU handoff](docs/recovery.md#save-a-default-for-a-github-repository), run `vp handoff configure owner/rico-rebuild ~/.config/vp/handoff.json`. Preview with `vp gpu rico-rebuild --plan` or `vp gpu . --plan` in the matching checkout. Use `--no-handoff` to skip it once.

For a GitHub project, VP checks these locations for a full checkout with the same owner and repository. Git selects the live remote branch and reuses local objects by ID. A matching checkout needs no pack download. A checkout behind GitHub only needs the missing objects. Local edits and unpushed commits stay local. Clones and pinned VIPER fetches time out after 180 seconds without Git output or pack activity.

## What gets copied

- VP selects one committed branch and preserves its history. Use `--branch BRANCH` to choose a different branch. Local edits and untracked files stay on the launching machine. A shallow checkout needs `git fetch --unshallow`.
- Push the selected revision to GitHub before launching. Cloud Build fetches it and any pinned adjacent VIPER dependency with the access configured for the builder. Restrict regional storage readers to principals trusted with the full Git history.
- Only the cloud builder needs GitHub read access to populate a missing source layer. The worker verifies each archive, checks out the pinned revision, runs locked offline sync and verifies any Lean targets in no-build mode. Source or dependency fetch failures stop setup.
- The launcher sends worker tools and generation-pinned descriptors through IAP. Workers read runtime archives directly from regional storage. A change to a Python source file normally replaces just the source archive.
- `vp doctor git --push` checks the local account’s GitHub push permission without sending commits. Use it separately from validating the builder’s access.

- `vp cpu --bare` skips repository inference at launch. If you add a single Git checkout under `~/projects` later, the worker automatically saves it to your default recovery bucket. For multiple checkouts, select a project at launch. To work from elsewhere, specify a checkout path, such as `vp cpu ~/projects/model --plan`.

## Onboarding and permissions

Interactive `vp init` handles Google sign-in, quota selection, required APIs, service accounts and network setup. It creates no VM. If your organization restricts setup, a project owner can run the same command. Use `vp init --plan` for inspection only.

### Let a VM launch other VMs

During interactive setup, choose **Yes** to let VMs manage the project. Press Enter to keep the current permissions. For a new project the default is Worker. Repeating setup preserves an existing Owner grant.

| Command | Effect on the selected project |
| --- | --- |
| `vp access owner --plan` | Preview the change without granting access |
| `vp access owner` | Grant project Owner to the worker service account |
| `vp access worker` | Remove that direct Owner grant |
| `vp doctor gcp` | Check the direct grant and show the worker account |

Run these commands on the launching computer. You can change an existing project without rebuilding its workers. Every current and future VM using that account can use the grant after Google propagates it. In Owner mode, programs on those VMs can spend money, delete resources and change who controls the project. Use it only with trusted workloads.

Worker mode preserves other permissions, including inherited grants. It cannot undo changes made while Owner was enabled. Project policies and quotas still apply. A running VM keeps its installed CLI version.

### Accounts and projects

Use `--account NAME` before or after a command to select a profile for one invocation. The saved default stays active for subsequent commands, including after a failure.

```bash
vp doctor --account work
VP --account personal cpu --plan
vp bucket list --account work
vp image list --account personal
```

A temporary profile scopes the command's normal effects. For example, `vp project switch research-lab --account work` changes the project saved for work and keeps the default profile selected. Commands that change saved sign-ins take their own account name. In particular, `account switch NAME --account EMAIL` still changes a shared profile's email and activates it. Local VM saves use the attached worker identity. Use a remote target such as `vp save cpu --account work` from the launch computer.

| Command | Result |
| --- | --- |
| `vp account add work` | Sign in with Google, choose a project and select work |
| `vp account list` | Show saved accounts and mark the active one |
| `vp account current` | Show the selected email and project |
| `vp account switch personal` | Restore the last project used with personal |
| `vp account switch lab --account user@example.org` | Pair a shared configuration with an existing Google login in VP |
| `vp project list` | List projects visible to the active account |
| `vp project switch research-lab` | Validate and remember the project |
| `vp project current` | Print the current project ID |
| `vp account remove work` | Delete that local sign-in and leave remote resources running |

Before you save a vp account, `vp account list` reads named gcloud configurations with both an email and a project. The first shared switch saves those pairings locally. Use `--account` to correct a pairing using an email from `gcloud auth list`. This checks the local login list. Google checks project permissions when you run the requested operation. Private VP logins keep their own credentials.

Run `vp init` once per unprepared project. Switching changes which workers you see. Switch back to manage earlier leases. Check `vp status` before removing an account. Removal leaves Google authorization in place. A failed switch preserves the previous selection.

The CLI keeps sign-ins under `~/.config/vp/accounts` and leaves the shared Google Cloud configuration and application credentials alone. A saved account takes precedence over shared user identity settings. Conflicting checkout identities and project flags stop the command. Use `vp tunnel set SECRET_NAME` to save a tunnel default for the selected account and project. Workers retain their attached service identity.

For automation, `vp init --batch --json` checks available settings. Include `--admin` to provision infrastructure without prompts. Use `vp doctor gcp --json` for detailed provider diagnostics.

Administrator setup assigns two project roles to the configured worker service account. Every VM sharing that account receives these reads.

| Project role | Access |
| --- | --- |
| `vpWorkerInventory` | `compute.instances.list` exposes VM details and metadata across the project. VP filters results by launch owner. |
| `vpWorkerPlanning` | `compute.projects.get`, `compute.regions.get`, `compute.regions.list`, `compute.machineTypes.get`, `compute.routers.list`, `compute.subnetworks.get` and `compute.advice.capacity` support CPU and GPU previews and Spot comparisons. |

For existing projects, rerun `vp init` once to add missing roles and bindings. Setup rejects a same-name role with different permissions. Run `vp doctor gcp` on the worker to check inventory and planning access. Launching a VM from a worker requires separate provisioning privileges.

The normal launch path uses the default network and its regional subnets, private addresses and SSH through IAP. Administrator setup prepares the worker service account, tagged TCP 22 ingress from IAP and a port-restricted tunnel grant for the worker. The existing ephemeral NAT mechanism uses a separate cleanup identity and a Google Cloud Workflow. VP reuses managed infrastructure. A gateway can serve multiple workers until the last dependent private VM is gone. With `nat = "existing"`, VP requires a covering gateway and leaves its lifecycle to its owner.

## Optional configuration

Use `~/.config/vp/config.toml` for personal defaults. The following sample selects a region and the default network policy.

```toml
[gcp]
regions = ["us-east4"]

[network]
nat = "ephemeral"
```

In a repository, an optional `vp.toml` can choose worker settings.

```toml
[cpu]
machine = "e2-standard-8"
duration = "8h"
spot = true

[gpu]
machine = "g2-standard-4"
duration = "4h"
spot = true

[environment]
image = "auto"
```

Without a saved vp account, explicit arguments take precedence over repository settings, then user settings, the active gcloud context and built-in defaults. The worker keeps its attached identity. Keep personal account names in user configuration or your existing CLI profiles.

## Desktop Commander

Use `--tunnel` to give a private [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) shell and file access as the worker login user. Choose a separate tunnel ID and secret for each concurrent worker.

1. Register the tunnel in OpenAI and create a restricted runtime key with Tunnels Read and Use.
2. Enable Secret Manager in the project that holds the secret. Store the tunnel ID on line one and the runtime key on line two of a single secret version.
3. Pass the **Google Secret Manager secret name** to `--tunnel`. Keep the OpenAI tunnel ID and API key inside the secret.
4. Attach with `vp cpu --tunnel SECRET` or `vp gpu --tunnel SECRET`. From a worker this attaches to that VM using its existing secret access, without SSH or Compute inventory. From a laptop this selects one running worker of that kind. It never creates or starts a VM, even inside a checkout. On the laptop, VP uses the selected account and project, checks for a direct Secret Accessor grant on that secret, and adds it if missing. It waits for Google to confirm the binding before starting the installer. The grant persists after release and every VM sharing that worker service account can read the secret. Preview with `--plan` to skip all changes.

```sh
vp cpu --tunnel cpu-tunnel --plan
vp cpu --tunnel cpu-tunnel
vp gpu --tunnel gpu-tunnel
```

For a new VM with a direct tunnel, use `--bare` and provide internet access. Project launches use SSH or the MCP gateway through IAP.

Save a default for each account and project. The CLI checks that the latest version is enabled before saving the name locally. Switching profiles, Google identities or projects selects the matching default. A launch uses the tunnel only when you include `--tunnel`.

```sh
vp tunnel set cpu-tunnel --account work
vp tunnel list --account work
vp cpu --bare --tunnel --account work --plan
vp tunnel clear --account work
```

`--plan` checks version metadata with `secretmanager.versions.get`. It leaves IAM unchanged and cannot verify the credentials inside the secret. `--tunnel SECRET_NAME` overrides the default for one command and uses the latest version in the selected VM project.

`vp tunnel clear` removes only the local selection. Existing defaults in `~/.config/vp/config.toml` remain available as a fallback where applicable. A configured secret in another project requires existing access. VP never changes permissions in that other project.

```toml
[tunnel]
project = "secret-project"
secret = "cpu-tunnel"
version = "latest"
```

The worker fetches the secret at service startup and keeps the credentials in memory-backed storage. The receipt reports readiness after a local tool check and a successful poll. Select the tunnel in your private MCP app and verify the VM name with `hostname`.

The gateway and bare workers install the pinned terminal tools separately from project dependencies. VP checks the local MCP handshake and authenticated tunnel connection before reporting readiness.

## Pick up where you left off

Project launches automatically create or reuse a private recovery bucket for your Google account and selected project. Preview the destination with `vp cpu --plan`. Bare VMs skip storage setup.

After an account or project switch, VP reads the checkout’s committed VIPER settings again on the next command. Outside a checkout it selects the account and project default. A private VIPER destination in the selected project stays in use. If the committed bucket belongs to a different project or returns 403 or 404, VP uses your account’s bucket in the selected project. Only the VM sees the override. A local Git filter keeps the original bucket in commits and recovery patches. Existing objects stay in their original bucket.

| Command | Effect |
| --- | --- |
| `vp bucket list` | Show the active bucket first with `*`, followed by other managed buckets |
| `vp bucket inspect` | Inspect the active bucket |
| `vp bucket create` | Prepare storage ahead of launch |
| `vp bucket update` | Repair worker access |
| `vp bucket delete BUCKET_NAME --plan` | Preview deletion of an empty managed bucket |
| `vp bucket delete BUCKET_NAME` | Delete that empty bucket |

**Private worker saves.** VP writes a recovery archive to GCS. Check `vp save --plan` for skipped files. Run `vp save pending` on the launcher to find pending saves and `vp save pending SAVE_ID` to publish with the selected GitHub CLI account. A failed push leaves the recovery copy available. A partial save blocks normal release, but the lease deadline still applies.

From the same checkout on your laptop, release today's worker and resume on a fresh one tomorrow. Release saves first. Preview a snapshot with `vp save cpu --plan`. To take an extra snapshot while you work, run `vp save cpu` from the laptop or `vp save` on the worker.

```sh
vp release cpu
vp cpu --restore --spot --duration 8h
```

`--restore` picks the newest save for your cloud account, project, repository, branch and launch commit. It also works on a GPU. The worker first verifies the pinned regional runtime, then checks the recovery archive against that revision. Changes to locked manifests or the Lean tree require a local restore and a new pushed revision.

To bring the changes back to a clean local checkout, run `vp restore`. Preview the result or select a particular save with its ID.

```sh
vp restore list --all
vp restore list
vp restore --plan
vp restore
```

With a current VIPER pin, every checkpoint invokes the operation behind `viper save`, including when no publication journal exists. Manual saves finish new publications before capturing the source archive and check for remaining unsaved objects before release. Periodic and emergency saves capture source immediately so a slow upload never blocks the rescue archive. Cloud discovery recovers newly completed publications even if their version pointers appear after capture; the next checkpoint includes those pointers. Older VIPER pins retain journal-only recovery until upgraded.

Normal provisioning resolves published artifacts and ontology records on demand. CPU workers with `hydrate = true` explicitly restore the complete historical cache before readiness. GPU workers always resolve artifacts on demand, regardless of that setting, and never start bulk snapshot restoration or automatic catalog indexing. Lazy CPU workers index the verified catalog in the background; inspect `.viper/catalog-sync.log` for progress. Configured inputs share verified cached bytes when available, and identical input pins share one download; mutable input files remain separate from the immutable cache. `--scp` keeps its explicit opt-out.

The worker checks the active branch when the service starts, every five minutes and one minute before expiry. It skips unchanged snapshots while the verified archive remains available. Periodic saves are silent by default.

| Command | Effect |
| --- | --- |
| `vp save status` | Show the notification setting and latest verified autosave ID |
| `vp save watch` | Turn on future periodic save messages in worker terminals |
| `vp save hush` | Turn those messages off while saves continue |
| `vp restore list --all` | List recovery history across branches in the active bucket |

The settings return immediately and persist on that worker. From the launch computer, add a target such as `vp save watch cpu` to select specific running workers. Spot reclamation triggers an emergency check and always attempts to broadcast its result. Managed buckets expire recovery archives after 30 days. Local stashes, linked worktrees and unmerged branch or tag tips absent from the original GitHub repository require separate backups. Independent refs already verified at their exact GitHub tips do not block saving.

Recovery keeps unpublished commits on the launch branch, staged and unstaged edits, eligible untracked source files and VIPER pointers. Restoring the original launch revision preserves the saved index and untracked files. Starting at the verified GitHub commit keeps those files committed. A skipped file leaves the rest of the save intact. Check `vp save --plan` on the worker for counts. A partial save prevents automatic deletion by `vp release`. Lease expiry still deletes the VM.

Worker restores follow the same input policy as new launches. Local restores use the project’s `.venv/bin/python` for VIPER snapshots. Previews and history listings skip artifact downloads.

If a release stops, the worker can still incur charges. Resolve the reported problem and retry. Use `--discard` only after preserving your work elsewhere. Read the [recovery checklist](docs/recovery.md) for limits, storage permissions and troubleshooting.

## Verification

Run the following from a clean checkout with Python 3.11 or newer, Git, Bash, uv, Ruff and Pyrefly.

```sh
python3 -B -m unittest discover -s tests
python3 -B tools/check_cli_nomenclature.py --check
ruff check VP tests tools
uvx pyrefly@1.5.3 check vp tools
uv build
python3 -B tools/check_install.py dist/*.whl
```

The tests use disposable Git checkouts and simulated cloud responses. The [installation check](docs/distribution.md) installs the wheel offline and exercises the worker payload outside the checkout.

The [release checker](docs/release-checker.md) compares attempted deletions with a Lean specification during development. It runs separately from the installed CLI.

## License

[MIT](LICENSE)

### Editable VIPER dependency

For a uv project using `viper-provenance = { path = "../viper", editable = true }`,
set `viper-revision` under `[tool.vp]` in `pyproject.toml` to a full 40-character
Git commit. Cloud Build fetches that commit from the same GitHub owner's
`viper` repository. CPU and GPU workers install it at `~/projects/viper` before
locked sync. Each launch authenticates the selected source and the exact VIPER
pin independently of the environment cache.

For a regular GPU launch with several eligible zones in one region, the
provider can admit one GPU directly in that region. A ranked Spot launch
tries its best forecast zone first: measured regional insertion was slower
than a successful single-zone insert. Standard launches and Spot retries
after a confirmed stockout use regional admission when multiple eligible zones
remain. A definitive regional rejection falls back to ranked zones only after
checking that no VM or disk was created. Unresolved requests stop instead of
risking duplicate VMs.

### Inspect runtime layers

Run `vp gpu . --plan --refresh --json` or `vp cpu . --plan --refresh --json` to inspect
`runtime.layers` before launch. VP reads the selected commit, including the
dependency lock, build settings, Lean trees and declared inputs. A Python code
edit changes the source key. A Lean edit also changes that build's key.
Changing the lock or extras changes the Python key. The keys include the
Google Cloud project, launch principal and repository scope. They stay the
same when a stockout sends the worker to another region.

The receipt records the admitted region and boot image ID. Layer costs cover
additional transfers only. Zero means no separate archive download is needed
for that image layer. A missing quote includes a reason. The workload input
charge also appears in the ranked total, so count it once.

For the first ranked region, a layer marked `reuse` has a selected system image or verified regional manifest. A missing layer needs a cloud copy or build. The preview never creates or populates a cache.

VP pins the Ubuntu or NVIDIA CUDA boot image by ID. The system image supplies the operating system and GPU driver where applicable. A separate verified tools archive provides Git, curl, rsync, uv and the zstd decoder. The worker verifies it before extracting the Python environment, source and applicable Lean builds. A GPU must also complete a synchronized CUDA check. Explicit system image selection still requires the complete runtime.

### Project setup

For a project using an editable VIPER checkout, commit its revision and the required `lean-targets` or `viper-lean-targets` in `[tool.vp]`. Both Lean toolchains must agree. Cloud Build compiles the declared targets and workers verify them offline. A Git dependency pinned through the lock can use the Python layer without an adjacent checkout.

With `hydrate = false` (the default), the worker starts with its configured inputs and resolves published artifacts on demand. Lazy CPU catalog indexing runs outside readiness; it can fetch evidence for verification. Set `hydrate = true` only to prefetch the full historical cache on CPU workers before connecting. GPU workers always use on-demand recovery and skip automatic catalog indexing.
Each digest in `.viper/pointers/required.sha256` must have a matching version
pin and a verified cloud copy. VP sizes the boot disk from the workspace
object inventory, pinned inputs, and concurrent download staging allowance
before checking placement quotas. The worker checks actual free disk space
before restoring snapshots or inputs; the launch plan reports the chosen size.
The `[tool.vp.inputs]` table maps filenames to SHA-256 digests under
the workspace's `inputs/` or `blobs/` prefix. A conflicting local file stops
setup. New shells export `BAMI_PORTABLE_INPUTS` and `ORIGINAL`.

For automatic remote extension installation in Antigravity IDE, install Lean 4
locally and include `leanprover.lean4` alongside `ms-python.python` in
`remote.defaultExtensionsIfInstalledLocally`. The editor installs extensions
on connection.

[Persistent MCP gateway](docs/gateway.md) covers shared terminal access to private SSH workers.
