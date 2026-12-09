# PowerOnActivation value object (#2144)

## Problem

Five coupled activation parameters (`boot_mode`, `partition_profile_uuid`,
`operation_type`, `keylock`, `netboot`) travel as loose arguments through
`power_on_lpar`, `submit_power_on_lpar`, `_unapplied_activation_clause` and
`power_on_lpar_job`, and the CLI and MCP wrappers each call
`validate_power_on_activation` before the client call.

## Scope

- `hmcpctl.jobs.requests` gains `@dataclass(frozen=True, slots=True) PowerOnActivation`
  with the five fields (defaults `"norm"`, `None` x4). `__post_init__` calls
  `validate_power_on_activation` unchanged, so wording and order are unchanged.
  `validate_power_on_activation` stays as the single rule owner and is exported.
- `power_on_lpar` and `submit_power_on_lpar` replace the five parameters with
  `activation: PowerOnActivation | None = None` (`None` means `PowerOnActivation()`).
  `submit_power_on_lpar` keeps `validate_wait_timing(wait or activation.netboot is not None, ...)`
  as its first check, and drops its own `validate_power_on_activation` call. The profile
  UUID it normalizes is applied with `dataclasses.replace`.
- `_unapplied_activation_clause` takes the activation; its output is unchanged.
- `power_on_lpar_job(activation=None, *, slot_physical_location_code=None)` replaces
  `profile_uuid`, `bootmode`, `operation_type`, `keylock`, `netboot`; it no longer
  validates, because the activation did. Callers: `operations/lpar/netboot.py`,
  `operations/lpar/power.py` (no-arg call, unchanged), `scripts/live_test/arms/netboot_jobs.py`,
  `provisioning/core.py` (submit caller), `scripts/live_test/arms/product_netboot.py`.
- CLI `lpars power-on` and MCP `hmc_power_on_lpar` keep flat parameters (approved
  exclusion). Each builds the activation where it called `validate_power_on_activation`;
  wait timing is validated before construction in both, so a timing error keeps
  precedence. Outside netboot the CLI and MCP now construct it too, so an invalid
  activation raises before the client call instead of inside it (same message text; for the CLI
  this is unreachable outside netboot because Typer refuses non-members first, and MCP
  checks timing before the client).
- Owner transition: activation invariants move from three call sites to the
  dataclass; the two wrapper pre-validations and the builder's inline validation
  are removed. No compatibility path is retained (internal modules, ADR 0118).
  ADR 0161 recorded builder validation as the wire-level guarantee; it gets an
  amendment (a validated `PowerOnActivation` cannot exist invalid, so the builder
  trusts it) and the validator's docstring is refreshed.
- `_submit_netboot` keeps `(profile_uuid, netboot)` and builds its own
  `PowerOnActivation` with `operation_type="netboot"` for the job builder.
- CLI `lpars power-on` and MCP `hmc_power_on_lpar` keep flat parameters (approved
  exclusion). Each builds the activation where it called `validate_power_on_activation`;
  wait timing is validated before construction in both, so a timing error keeps
  precedence. Outside netboot the CLI and MCP now construct it too, so an invalid
  activation raises before the client call instead of inside it (same message text; for the CLI
  this is unreachable outside netboot because Typer refuses non-members first, and MCP
  checks timing before the client).
- Owner transition: activation invariants move from three call sites to the
  dataclass; the two wrapper pre-validations and the builder's inline validation
  are removed. No compatibility path is retained (internal modules, ADR 0118).
  ADR 0161 recorded builder validation as the wire-level guarantee; it gets an
  amendment (a validated `PowerOnActivation` cannot exist invalid, so the builder
  trusts it) and the validator's docstring is refreshed.
- `_submit_netboot` takes the (already replaced) activation in place of
  `profile_uuid` and `netboot`, and builds nothing new.
- Excluded: PollSchedule for wait/timeout/poll (#2145).

### Failure model

- Actors: local operator (CLI), MCP client, in-process callers and live-test arms.
- Invariants: netboot refusal rules; wait-timing precedence; PowerOn XML unchanged.
- Accepted: an invalid activation built by an in-process caller now raises at
  construction rather than inside the call (internal APIs only; wording identical).
- Covered elsewhere: HMC-side errors by existing job handling; XML escaping by
  `build_job_request`.

## Success

1. `PowerOnActivation` construction raises the same `ValueError` text as before.
2. The generated PowerOn XML, including netboot, is byte-identical for equal inputs.
3. `submit_power_on_lpar(wait=True, timeout_seconds=0, ...)` raises the timing error
   before any activation error for a valid activation, and the CLI/MCP raise it before
   construction for an invalid one.
4. The already-running message names the same unapplied parameters.
5. No caller of `power_on_lpar`, `submit_power_on_lpar` or `power_on_lpar_job` passes a removed keyword.

## Validation

- Contract: dataclass validation. focused-test: `tests/lpar/test_power_on_activation.py`,
  red `ImportError`, green `uv run --no-sync pytest tests/lpar/test_power_on_activation.py`.
- Contract: signatures and call-through. focused-test: `tests/lpar/test_power.py`,
  `tests/lpar/test_netboot.py`, `tests/lpar/test_selector_signatures.py`, red
  `TypeError` on the new keyword, green `uv run --no-sync pytest tests/lpar tests/app`.
- Contract: scripts. focused-test: `tests/test_live_netboot_arm.py`, red `TypeError`,
  green `uv run --no-sync pytest tests/test_live_netboot_arm.py`.
- Gates before push: `just verify` and `uv run --no-sync prek run --all-files`.
