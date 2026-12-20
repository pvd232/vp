# VP development

- Prefer the smallest complete interface, with one canonical command per operation, concise single-word flags, and no compatibility aliases for retired syntax. Update callers, documentation and executable help examples together.
- Keep terminal output legible: align labels, preserve readable whitespace and copyable identifiers, and offer structured JSON separately.
- Keep readiness independent of historical artifact volume. Restore the pinned project inputs before login; resolve other published artifacts on demand. Run catalog verification outside readiness. Eager full restoration requires an explicit project setting on CPU workers. GPU workers must never list or restore historical snapshots or start background catalog indexing during provisioning, regardless of project settings. Resolve artifacts on demand; enforce this invariant with regression tests.
- Preserve credential isolation and verification. A performance improvement must never discard durable artifacts or accept unverified bytes.
