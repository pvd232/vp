# Distribution and CLI verification

The distribution and executable are both named `vp`. The import package is `dgcloud`. This preview uses the [MIT license](../LICENSE). Install it from the checkout or a built wheel. Index publication requires [independent acceptance](contract.md#review-and-release) and a separate release decision. Check the index name again before publishing.

## Install a preview

Run `uv build` from a clean checkout. The build produces a source archive and builds a wheel from that archive. To install the wheel with its own interpreter environment, run the following in the same shell.

```sh
uv tool install dist/*.whl
cd "$HOME"
vp --version
vp help
```

From your own Git checkout, run `vp doctor`. The [quick start](../README.md#quick-start) covers the first launch. To remove just the installed tool, run `uv tool uninstall vp`. Release any running workers first.

## Command output

Use `--plan` where the command offers a preview. A preview can read Google Cloud and local project state. It leaves cloud resources unchanged. For example, `vp save cpu --plan` reports what a running worker would save without uploading a snapshot.

The default output is for people. Commands with `--json` write a single JSON value to standard output. Progress goes to standard error. Check the exit status before using a result.

| Exit code | Meaning |
| --- | --- |
| 0 | The command completed. Diagnostics can include warnings. |
| 1 | An operation failed or returned incomplete results. Inspect the reported failure. |
| 2 | The command or its arguments were invalid. Read the usage message on standard error. |

`status`, `time` and `cost` return arrays with `--json`. An empty array means there are no matching workers in the inventory. If a measurement fails for one worker, the report retains the other rows and identifies the error. An overall failure can instead return an error object. A launch plan with no eligible zone returns the plan and exits with code 1.

## Phase 6 checklist

All five requirements share review block AL-PB-06. Run the [source and installation checks](../README.md#verification) against a single revision.

| Requirement | Positive check | Rejection check |
| --- | --- | --- |
| AL-REQ-06A · Install the command | [Distribution.test_entry_point](../tests/test_distribution.py) | `test_reject_missing_resources` |
| AL-REQ-06B · Carry the worker runtime | [Acceptance.test_extraction](../tests/test_acceptance.py) | `test_exclude_unrelated_modules` |
| AL-REQ-06C · Infer setup defaults | [FirstRun.test_inferred_setup](../tests/test_first_run.py) | `test_reject_ambiguous_project` |
| AL-REQ-06D · Report worker state and cost | [Monitor.test_structured_reports](../tests/test_monitor.py) | `test_partial_failure` |
| AL-REQ-06E · Cover public commands and flags | [DgcloudHelpTests.test_registered_commands_and_help_forms](../tests/test_dgcloud_help.py) | `test_reject_removed_options` |

[ExampleInvocations](../tests/test_cli_examples.py) executes the help examples with isolated services. The [wheel check](../tools/check_install.py) installs with a temporary home and no package index. It checks help and missing-SDK diagnostics outside the repository. It then compares two generations of worker files with the wheel. Run it on both macOS and Linux. Live cloud access and interruption handling require separate acceptance runs.

## Version policy

Use `MAJOR.MINOR.PATCH` with an `aN` suffix for alpha previews. Increment the preview number for every published alpha. Before building, update the version in [pyproject.toml](../pyproject.toml) and [the worker package](../dgcloud/__init__.py) together. The standalone worker reads its version without installed distribution metadata. Record the Git revision and SHA-256 digest of each artifact that passes acceptance. Never replace a published version.
