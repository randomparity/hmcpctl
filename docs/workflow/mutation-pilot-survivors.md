# Mutation pilot survivor comparison

The selected tests now kill 17 of the 24 baseline survivors. Six remaining
survivors change private type parameter names and one uses an equivalent UTF-8
encoding name.

## Measured runs

| Run | Tested commit |
| --- | --- |
| Original baseline | `10bd9451ad15af6c64f4cb83674d339d8dd9369c` |
| Baseline replay | `a0b402331c09e42c2b755481b81c432f8e8c742c` |
| Regression tests | `4871733effa828decb973fe451286faa960699a1` |

Each run used `just mutation-pilot` with Python 3.11.15, mutmut 3.10.0,
and pytest 9.2.0. The baseline replay ran alongside the local full verification
suite. Times are observed per-module totals. The original report includes the
source diffs of all 24 baseline survivors. [Original baseline](mutation-pilot-baseline.json).

| Run | Module | Generated | Killed | Survived | Errors | Skipped | Timeouts | Seconds |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Original baseline | Target scope | 57 | 39 | 16 | 2 | 0 | 0 | 125.309 |
| Original baseline | XML parsing | 9 | 1 | 8 | 0 | 0 | 0 | 14.448 |
| Baseline replay | Target scope | 57 | 39 | 16 | 2 | 0 | 0 | 176.604 |
| Baseline replay | XML parsing | 9 | 1 | 8 | 0 | 0 | 0 | 20.253 |
| Regression tests | Target scope | 57 | 55 | 0 | 2 | 0 | 0 | 126.328 |
| Regression tests | XML parsing | 9 | 2 | 7 | 0 | 0 | 0 | 14.682 |

Both modules completed in each run. Original controls passed 57 target-scope
cases each time, and 26 XML cases before the change and 28 after it. The seeded
control in each module produced test failures. Target-scope mutants
`target_scope-1` and `target_scope-2` produced module import errors (exit 80)
in all three runs. The restored target-scope original passed again each time.
The baseline replay reproduced every generated outcome and survivor diff.

### Test selection

**Target scope**

- `tests/unit/test_target_scope.py`
- `tests/app/test_target_authorization.py::test_any_selector_outside_the_table_denies`

**XML parsing**

- `tests/unit/test_client_parse.py`
- `tests/unit/test_client.py::test_parse_failure_names_failing_call`
- `tests/unit/test_client.py::test_discovery_classifies_with_one_parse`

The four denial tests each failed for their mapped mutants when run alone
against the patched snapshot. Both empty-element cases failed for the XML
mutant. The same tests passed after restoring the original sources.

## Baseline survivor dispositions

The four target-scope tests assert the documented denial messages, including the
order and separator of the rejected selector combination. The unreadable case
exercises the denial rendered for a direct caller supplying a malformed value.
MCP callers must satisfy the generated selector schema. The wider application
suite already asserts the rejected-combination message at the MCP boundary.
[Target-scope design](specs/2026-08-19-target-scope-dispatch-design.md),
[ADR 0039](../adr/0039-dispatch-time-target-scope.md),
[ADR 0046](../adr/0046-concise-server-side-authorization-denials.md).

- `target_scope-10`, `target_scope-12`, and `target_scope-13` change the
  unboundable denial's grant advice or its wording. Killed by
  `test_the_unboundable_message_does_not_claim_the_tool_has_selectors`.
- `target_scope-14` and `target_scope-16` change the unreadable denial's
  explanation of the malformed argument. Killed by
  `test_an_unreadable_selector_does_not_echo_the_value`.
- `target_scope-18`, `target_scope-20`, `target_scope-22`, `target_scope-23`,
  `target_scope-24`, and `target_scope-25` change the omitted-selector denial,
  including the argument to supply and the grant alternatives. Killed by
  `test_an_omitted_selector_is_told_which_argument_to_supply`.
- `target_scope-31`, `target_scope-33`, `target_scope-35`, and `target_scope-36`
  change the rejected-combination advice. `target_scope-57` changes the
  separator between the two selectors. Killed by
  `test_a_denied_value_is_echoed_back_to_the_caller`.
- `client_parse-1`, `client_parse-2`, `client_parse-3`, `client_parse-4`,
  `client_parse-5`, and `client_parse-6` change the display names of private
  `TypeVar` and `ParamSpec` objects. Those annotation labels fall outside the
  pilot's runtime behavior contract.
- `client_parse-8` is equivalent. Python's codec registry resolves `UTF-8` and
  `utf-8` to the same codec on the pilot interpreter.
- `client_parse-9` changes a missing text node into an invented name. A present
  Quick nickname or Search parameter name element with no usable text yields
  unknown names (`None`). The existing empty-name fixtures exercise this condition
  through both callers. The new empty-element cases in
  `test_discovery_classifies_with_one_parse` exercise the same contract with
  the pilot selection. Whitespace-only elements supply text, so the parser
  reaches the mutated fallback only for the empty elements in these cases.
  Killed by both empty-element cases.
  [ADR 0144](../adr/0144-container-present-empty-discovery-is-authoritative.md).
