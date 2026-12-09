# Structured specs for three document and command builders

Issue #2147 (epic #2139). `build_hmc_user_document`, `build_managed_system_document` and
`build_installios_command` took 15, 6 and 9 loose parameters while their only production
callers held typed dataclasses and unpacked them. The builders now take those values.

## Contract

- `documents/access.py` owns `UserProfileFields` (frozen, slotted, 14 optional fields) and
  `require_timeout_minutes`. `build_hmc_user_document(fields, *, user_id=None)`.
- `operations/users/core.py`: `CreateUserRequest(user_id, fields)` requires a password and an
  authentication type (`ValueError` otherwise); `ModifyUserPatch` subclasses
  `UserProfileFields`. `TimeoutMinutes` keeps its validator, imported from `documents.access`.
- `documents/system.py` owns `ManagedSystemPatch` (frozen, slotted);
  `build_managed_system_document(patch)`.
- `ssh/install.py` owns `InstallRequest` (frozen, slotted);
  `build_installios_command(system_name, partition_name, request)`.
- No compatibility re-exports; callers and tests import from the new owners. MCP tool
  signatures are unchanged and stay flat.

## Invariants

- `@escapes_string_arguments` already traverses dataclass fields through
  `dataclasses.replace`, which re-runs `__post_init__` on the escaped copy; the only
  `__post_init__` here checks an `int`, which escaping leaves untouched. Lists stay `list[str]`
  because the escaper does not traverse tuples.
- Validation wording and order, document element order, and shell quoting are unchanged;
  authentication type is still validated after escaping. `build_installios_command` still
  validates every value itself as the injection boundary.

## Failure model

A caller passing a field the builder no longer reads would silently lose it: covered by the
existing document tests and `tests/unit/test_xml_escaping.py`, which synthesizes builder
arguments from type hints and proves each string reaches the document escaped.

## Records left as written

ADR 0029 still lists the moved types under their old operations modules. It is superseded by
ADR 0118, whose six-name facade does not export them, and no gate reads that list, so the
historical record stays as accepted. `operations.systems.core` and `operations.vios.install`
import the moved names only to annotate their own signatures; they are not re-exports.

## Excluded

Nested MCP schemas for the user tools, tuple support in the escaper, compatibility
re-exports, and unifying installios shell quoting with XML escaping.
