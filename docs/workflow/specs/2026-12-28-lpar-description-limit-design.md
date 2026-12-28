# LPAR description length validation

## Problem and authority

[#2647](https://github.com/randomparity/hmcpctl/issues/2647) requires a complete
128-character description bound before SSH writes and ownership-stamp creation
preflight. The operator approved the core fix and creation check separately from
the pilot. [ADR 0064](../../adr/0064-caller-token-in-lpar-description.md) governs
caller metadata and its post-create failure policy.

## Design

Keep printable ASCII and delimiter policy in `validate_lpar_description`; reject
lengths above 128 before delimiter errors with size, limit and shortening advice,
without including the field. Existing SSH writes validate the final preserved
prefix plus text. Accept valid 128-character fields without trimming spaces.
Factor the existing stamp composition into an internal helper, preserving its
fallback owner, local date and caller validation. Both stamping and core creation
use it. Core creation validates this composition before admission/submission,
covering direct creation with either stamp policy. Provision also checks the same
composition in its existing request preflight before dry-run success or journal
submission, using its current default policy. Keep the post-create
best-effort catch and required-policy handling for unexpected failures.
The pilot validates its temporary field through the shared validator; its existing
prefix check already validates the original. No new interface or policy owner.

## Failure model

- Preventable: overlength direct, override, prefix-preserving and composed stamps
  reach writes or partition submission; tests prove no description write or create
  submission. Prefix-preserving checks retain required authorization reads.
- Recoverable: existing unexpected post-create transport/grammar failures retain
  the established best-effort/required stamp behavior.
- Accepted: HMC firmware may impose additional restrictions; the observed HSCLC474
  at `f333390c71894808c54da02a1cad25a39a13449a` establishes that tested observation,
  not universal firmware qualification.
- Out of scope: marker shortening/restoration (#2646), live work (#2633), truncation,
  token grammar, ownership policy, release work and new public interfaces.

## Validation

Use real shared validation and stamp composition with mocked external boundaries.
Test 128/129 and 155/173 complete shapes, retained caller prefixes and spaces,
override, creation/provision preflight for both policies and fallback owner.
Preserve malformed caller and unexpected post-create tests; errors omit content.
Each executable regression starts red before implementation. Run focused tests,
static gates, `just verify` and all prek hooks; hosted CI covers amd64 Python
3.11–3.15. No hardware access is part of this change.
