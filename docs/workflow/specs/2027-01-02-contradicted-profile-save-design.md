# Refusing a contradicted profile save

## Problem

API users check a fresh profile save with `phase="verify"`. The result can be `completed` and
`verified` although the HMC's job reply contradicts that ([#2689](https://github.com/randomparity/hmcpctl/issues/2689)).
`_execution` in `_api_profiles.py` reads only the job resource, and ignores text in `result`.

## Scope

The facade keeps its own job verdict. Shared readers stay unchanged, so callers need no migration.
Forced saves belong to #2333.

- Before reporting completion, inspect the whole reply. Around the job, accept only Atom `feed`,
  `entry`, `id`, `title`, `published`, `updated`, `link`, `author`, `name`, `generator` and
  `content`, the HMC `etag`, and the attributes `href`, `rel` and `type`. This refuses errors, a
  second status and other job fields without a list of error names. Unlike `_clean_prior_root`,
  this keeps clean feeds, which the shared reader admits and which verify today.
- Inside the job, refuse an `ErrorData` or `errorData` element or attribute at any depth. Keep
  refusing text in a result parameter with either name.
- Refuse text in `result`, as for `detailedStatus`. IBM documents `result` as command output. The
  recorded failed job carries its error there. No recorded or documented successful save has text.
- Keep the single-zero-code path. `_FreshSave.matched` already requires an exact entry.

A refused reply returns before `unavailable_fields` becomes `profile`, so `_verify` cannot
upgrade it.

### Failure model

- Actors and deployments: authenticated operators calling the Python API against their own HMC.
- Invariants: `completed` and `verified` need a job reply without contradiction.
- Accepted: a harmless but unrecorded envelope form or `result` text gives `unknown`. The operator
  reconciles, and nothing is written. Other error names inside the job are unrecorded and ignored.
  Prose inside accepted Atom elements is not interpreted. Running and failed jobs keep `submitted`
  and `rejected`, because they claim no success that the rest of the reply could contradict. Neither
  is `verified`.
- Covered elsewhere: the CLI and MCP save path in `operations/lpar/profiles/core.py` is a separate
  reader and a follow-up candidate. Configuration comparison stays in `_api_profile_evidence.py`.

### Threat model

- Boundaries: none added or widened. The HMC reply is already parsed with a size bound.
- Actors: the HMC is trusted but fallible.
- Control: the envelope check only refuses. It exposes no reply text.
- Out of scope: a coherent forged HMC reply.

## Success

- Each contradiction in #2689, a nested `ErrorData` or `errorData`, and text in a result parameter
  with either name leave the execution `unknown` and not `verified`.
- The captured reply and the existing three-value replies, including in a clean feed, still verify.

## Validation

- Contradicted replies: `focused-test`, `test_contradicted_job_reply_never_verifies` in
  `tests/unit/test_api_profiles.py`. Red: the result is `completed`. Green:
  `uv run --no-sync python -m pytest tests/unit/test_api_profiles.py`.
- Accepted replies: `focused-test`, `test_clean_job_feed_verifies` in the same file and command.
  Red: fails when feed metadata is removed from the accepted elements. The existing
  `test_captured_save_proof` covers the captured reply.
