# Onboarding verification

This checklist covers phases 1 through 4. Each row is one decision against the same implementation. The box stays open until the corresponding checks pass and the change receives human approval.

| Phase | Requirement | Verifier | Review block |
| --- | --- | --- | --- |
| 1. Public CLI extraction | AL-REQ-01 | AL-VR-01 | AL-PB-01 |
| 2. Configuration and identity | AL-REQ-02 | AL-VR-02 | AL-PB-02 |
| 3. Initialization and diagnostics | AL-REQ-03 | AL-VR-03 | AL-PB-03 |
| 4. Git and VIPER reconstruction | AL-REQ-04 | AL-VR-04 | AL-PB-04 |

- [ ] **AL-PB-01** Run the full suite, including every printed help example. Confirm the common launch and rollback paths. Check that private command names and project-specific integrations are absent. Observe `test_extraction` and `test_reject_private`.
- [ ] **AL-PB-02** Compare explicit, repository, user and inferred settings. Check that an incomplete or inconsistent identity stops before any allocation. Observe `test_resolution` and `test_reject_ambiguous`.
- [ ] **AL-PB-03** Preview initialization, initialize twice and run read-only diagnostics. Check administrator-only writes and refusal to create a gateway under existing-only mode. Observe `test_onboarding` and `test_reject_unsafe`.
- [ ] **AL-PB-04** Verify a regional checkout, its immutable revision and storage destination. Reject missing profiles and unpushed source before allocating workers. Check that uncommitted changes cannot redirect recovery. Observe `test_reconstruction` and `test_reject_unpinned`.

## Reproduce the source checks

Run from the checkout with Python, Git, Bash, Ruff and Pyrefly on the path.

```sh
uvx pyrefly@1.5.3 check --no-progress-bar vp
python3 -B -m unittest discover -s tests -v
ruff check --select D100 vp
ruff check vp tests tools
```

The named tests live in [test_acceptance.py](../tests/test_acceptance.py). To run the acceptance module, including the eight contract cases, use `python3 -B -m unittest discover -s tests -v -p test_acceptance.py`. These tests create isolated repositories and simulate cloud operations. A real cloud plan is additional evidence of discovery and placement. Only independent end-to-end runs can establish the [release conditions](contract.md#review-and-release).
