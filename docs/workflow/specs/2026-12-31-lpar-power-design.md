# Verify an ordinary LPAR power cycle

## Goal and boundaries

An IBM Power operator needs to distinguish a successful job from a successful change
and retain control of an approved guest (#2640, #2630). One standalone check takes
a named connection profile, expected host, system and guest names and UUIDs and
explicit approval. The operator supplies an exclusively reserved, disposable, owned
AIX/Linux guest that supports ordinary activation and shutdown. No forced or
directed boot, guest preparation, takeover, live testing or release credit.

Use the prepared checkout, Python >=3.11 and existing locked tools only. CI covers Linux
amd64 on Python 3.11–3.15. Keep CI and just offline. Use exact names and the product UUID
helpers. Keep operator evidence private. No production changes or shared framework.

## Decisions

- Match the clean deployment, profile, endpoint and trust controls before connecting.
  Require enabled power authorization. Compare direct native operating frame and guest
  rows against approved selectors. Pin the numeric ID and complete ownership description.
  Require the same parent, identity, description and expected state in scoped REST
  observations. Use the ownership witness for the facade's final SSH authorization.
  This prevents acting on a different guest after a fresh name lookup.
- Submit ordinary PowerOn from Not Activated. Match the submission handle, get and wait
  to the original job and its operation. Require a distinct job for PowerOff. The public
  handle omits receipt status, and a later successful poll can conceal a different job
  returned mid-wait. Observe the existing responses with the product's acknowledgement
  and job binding readers. Reject conflicting echoes, failed or regressing statuses and
  incomplete results. Do not replace protocol parsing or prescribe a poll count.
- Verify Running independently with native state. Compare the latest named, timestamped
  reference code with a separate native read. A difference prevents a stale result from
  passing. Require bounded passive observation and the product's separate release probe.
  Discard the bytes. Do not add another console session.
- Only after those checks and fresh target agreement, submit ordinary shutdown once.
  Verify its job and an independent return to the original off guest. After failure
  or interruption following dispatch, attempt a bounded native observation. A snapshot
  alone cannot prove that a lost job has settled or a console was released. Stop with
  unresolved cleanup and leave recovery to the operator. Do not replay a mutation.
- Give one safe line per operation with the full commit when known and shared cleanup.
  Get and wait cover both jobs. Zero requires six passes and verified restoration.

## Failure model

- Actors and deployments — Approved operator on a prepared checkout with sole access
  through recovery. Two synthetic offline labs for testing.
- Invariants and assets at stake — Correct frame and owned guest, availability, ordinary
  power effects, original job, console release, private evidence and honest exit status.
- Accepted failure classes — A moving code or slow transition can stop a run early.
  Conservative refusal leaves an explicit recovery obligation instead of guessing.
- Covered elsewhere — Operator verifies approval, deployed SHA, private records,
  no pending work and recovery after a hard stop. Product owns protocol validation
  and console teardown. #2279 owns qualification.

## Threat model

- Added boundaries — Operator arguments and process environment, named profile,
  REST and SSH observations, console bytes and terminal output. No widened service.
- Actors — Trust the approved operator, checkout and configured lab. Mistyped input,
  ambient overrides and incomplete or stale replies can still redirect an effect.
- Controls — Unique explicit selectors, clean Git state, verified TLS and SSH, quoted
  native names, bounded product readers, identity agreement before writes and fixed
  output vocabulary. Keep credentials, identifiers, console data and errors private.
- Outside scope — A compromised checkout or HMC and concurrent operation during the
  exclusive window violate the deployment assumptions. Stop on observed drift.

## Validation

Exercise the public facade over mocked HMC and SSH I/O in both labs. Compare actual
targets and allowed write effects. Vary independent readback, authorization, job
identity and outcome, release proof, interruption and lost replies. Check safe
output and prohibit later writes on uncertainty. Unit suites own protocol variants.
