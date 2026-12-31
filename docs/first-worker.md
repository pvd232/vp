# Your first VP worker

Use a terminal on your Mac or Linux computer. **Steps 1–3 create no VM.** Stop there if you only want to preview.

## 1. Install the preview

Check `git --version` and `uv --version` before installing. You’ll also need the Google Cloud CLI and SSH to launch a worker.

<details>
<summary>Missing a command or already have an executable named vp?</summary>

- On macOS with Homebrew, install just the missing tools. Use [`brew install uv`](https://formulae.brew.sh/formula/uv), [`brew install git`](https://formulae.brew.sh/formula/git) or [`brew install --cask gcloud-cli`](https://formulae.brew.sh/cask/gcloud-cli).
- On Linux, install [uv](https://docs.astral.sh/uv/getting-started/installation/) and the [Google Cloud CLI](https://docs.cloud.google.com/sdk/docs/install-sdk) for your distribution. On Ubuntu, `sudo apt install git openssh-client` supplies Git and SSH.
- VP requires Python 3.11 or newer. If needed, add `--python 3.14` to the install command.
- If the install succeeded but your shell can't find VP, run `uv tool update-shell` and open a new terminal. If another program answers, run `type -a vp` and check which executable comes first before proceeding.

</details>

Install the preview from [`main`](https://github.com/pvd232/vp/tree/main). Run the same command to update an existing installation, even when the version number stays the same.

```sh
uv tool install --reinstall git+https://github.com/pvd232/vp.git@main
vp --version
```

**See `vp 0.1.0a1`?** Continue. The install output shows the Git commit. Several commits can share a preview version.

## 2. Open your project and sign in

Open a trusted GitHub checkout with a pushed branch and committed `.python-version`, `pyproject.toml` and `uv.lock`. Review the project and its dependencies because their build scripts can run in Cloud Build. Have your administrator set up the [regional runtime profile](runtime-admission.md#operator-setup) for this repository, principal and Google Cloud project.

For a checkout-free preview after sign-in, run `vp cpu --bare --ssh --nat private --plan` from any directory. For a project launch, continue in the checkout.

```sh
git status
vp init
```

| When you see | What to do |
| --- | --- |
| Existing account and project | Confirm the email, project and worker. Press Enter to cancel. |
| Account name | Press Enter for `personal` or type a short name. |
| Google sign-in | Choose the email with project access and finish sign-in in your browser. |
| A list of projects | Enter the list number or **project ID**. VP selects a single available project automatically. |
| Allow your VMs to create and manage other VMs? | Press Enter for Worker. Choose Yes for full project control, including spending, deleting resources and managing access. This affects every VM sharing the worker account. |
| A project and account | Check both. If both are correct and no check shows `×`, continue to step 3. |
| `×` next to a check | Open the matching section below. Keep any `--gcp` flag in the suggested fix. Retry `vp init`. |

<details>
<summary>I need a checkout or GitHub access</summary>

For a private GitHub repository, give the approved cloud builder read access. To obtain a local copy, install [GitHub CLI](https://cli.github.com/), then replace `OWNER/REPO` and `REPO` below.

```sh
gh auth login --web --git-protocol https
gh repo clone OWNER/REPO
cd REPO
```

Approve sign-in in your browser. On an existing shallow checkout, use `git fetch --unshallow`. Return to step 2. VP leaves Git credentials on your computer.

</details>

<details>
<summary>The account or project is missing or wrong</summary>

Use `vp account list` to see your sign-ins. To add another login, run `vp account add work`. Return to the first with `vp account switch personal`. Use `vp project switch` to choose a project from the list.

If you need a project, follow [Create a project](https://docs.cloud.google.com/resource-manager/docs/creating-managing-projects). For billing, open [Billing → My Projects](https://console.cloud.google.com/billing/projects). On the project row, choose **Actions → Change billing** and select the approved account. If the option is unavailable, contact your administrator.

</details>

<details>
<summary>Setup required or missing permissions</summary>

On a managed project, send the failing check, project ID and requested region to your administrator. Project launches need a prepared runtime scope, a private subnet with Private Google Access and an IAP route. A missing runtime profile error includes the expected local configuration path.

Interactive `vp init` prepares worker access, enables required services and configures networking. These changes persist. For managed projects, ask the owner to run `vp init` if access is denied. See [worker permissions](../README.md#onboarding-and-permissions) for the exact scope.

</details>

## 3. Preview the worker

Project launches default to private SSH even if you saved a tunnel or gateway for bare workers. This walkthrough opens an interactive worker. [Submitted jobs](runtime-submission.md) use `--run` and require a separate IPv6 publisher.

```sh
vp doctor
vp cpu --ssh --nat private --standard --duration 30m --plan
```

**Continue when you see `Ranked zones` and the right project, branch and commit.** Commit and push any edits you want to send, then repeat the preview. If the branch is missing, return to your checkout.

Review any `!` warning. Stop on `×` or `No eligible zones` and follow the reported fix. For a temporary quota error (429), wait a minute and repeat the check.

**Just testing the connection?** Leave the remote files unchanged. If you want to keep edits, set up recovery now.

<details>
<summary>I want to save edits with VIPER</summary>

If the branch already contains a committed GCS destination in `viper.toml`, run `vp doctor viper`. Otherwise, for a new configuration, preview the private storage destination.

```sh
vp init --viper --plan
```

If the destination is correct, create it. A new private US bucket can incur storage charges.

```sh
vp init --viper
```

Review the generated file, commit it and push before launching.

```sh
git add viper.toml
git commit -m "Configure VIPER recovery" -- viper.toml
git push
vp doctor viper
```

If the check reports an unverified worker, send the worker identity and [bucket permissions](recovery.md#access-and-isolation) to your administrator. Bucket creation alone does not grant access. Run `vp doctor viper` in the checkout on the worker before relying on recovery. Repeat step 3 so the plan shows the new commit.

</details>

## 4. Start and connect

**The next command starts billable compute.** This example uses a standard CPU with a 30-minute limit.

```sh
vp cpu --ssh --nat private --standard --duration 30m
```

When you see **CPU worker**, keep the **VM name** (the full `vp-cpu-…` value) and deadline. Copy the SSH command printed by VP. Its shortcut includes your account name and project ID.

If the shortcut fails, run `vp ssh cpu` locally and retry. **Even if SSH fails, follow step 5.**

On the VM, find your checkout with `ls ~/projects`. Open it with `cd ~/projects/NAME`, replacing `NAME` with the directory shown. Check the interpreter with `.venv/bin/python --version` and the selected commit with `git rev-parse HEAD`.

## 5. Finish on the launching computer

Run `vp save --plan` on the worker to check for skipped files. Recovery includes tracked edits, eligible new source files and valid VIPER pointers. Copy ignored files or work without recovery somewhere safe first.

Run `exit` in SSH. In your original terminal, check which CPU you are about to release.

```sh
vp status
```

Confirm the **VM name** matches step 4. If you have several CPUs, replace `cpu` in the release command with the full VM name from step 4.

```sh
vp release cpu
vp status
```

A successful release prints `Released … and its boot disk.` Confirm `vp status` lists the remaining VMs. If release stops, the VM can still cost money. Fix the reported issue and retry.

To resume on a fresh worker, see [save and restore](recovery.md).
