# Waiting for provisioning results in tests (#2303)

A slow worker can still hold the SQLite writer lock when the test helper's
30-second wait expires. The handler then tries to read the operation while
the worker is writing it. A second wait after the handler returns comes too
late to protect that read.

## Test boundary

In `tests/lpar/test_provision_tool.py`, keep the helper's 30-second input to
`provision_handler` because the provisioning body also uses it for boot polling.
When the caller omits `wait_seconds`, scope a replacement for
`engine.wait_for_record` to that call. Delegate to the original with the same
operation ID and `timeout=None`. It joins the worker before opening the store.
The handler still converts the persisted result, including pauses and failures.
An explicit wait, including zero, goes straight to the unmodified handler.

## Global Constraints

Use Python >=3.11 and existing test dependencies. Keep the tests offline on macOS
and Linux, including amd64 CI on Python 3.11–3.15. Keep production and CI unchanged.

## Failure model

- **Actors and deployments** — local and CI pytest workers with isolated stores and mocked HMCs.
- **Invariants** — result reads for default calls follow worker completion. The delayed-worker
  test releases and drains its worker before mocks expire, even on assertion failure.
- **Accepted failure classes** — a wedged worker can stall a default test. A finite
  wait cannot establish completion. Genuine worker and store failures stay visible.
- **Covered elsewhere** — [ADR 0190](../../adr/0190-durable-logical-operation-store.md)
  governs production waits and SQLite. Logical engine tests cover caller timeouts.
  CI maintainers own runner policy and live-test operators own hardware runs.

## Validation

Gate a real worker with an event. Model an expired bounded join without sleeping.
The default call must return the configured operation and an explicit zero wait
must return a running snapshot. Exercise existing affinity, error and timeout cases,
then run the full local checks and CI including Python 3.15 domain-and-unit.
