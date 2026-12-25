# Refuse volume group links with whitespace or control characters (#2511)

## Problem

`urlsplit` deletes tabs, newlines and carriage returns. The volume group readers check the
parsed path, so `/rest/api/uom/Managed<tab>System/<uuid>` passes as a valid parent link.

## Scope

`is_plain_link` in `client/volume_group_inventory.py` holds the rule: the text is printable and
has no space. `_reference`, `_parent_reference` and `_scoped_group_link` apply it before they
parse. The `client/` readers of volume groups, virtual switches and VIOS also apply it to SELF,
`first` and `last` links, through `_check_links(..., plain=True)`. `check_links` in
`provisioning/media.py` reuses it with the same result.

Links outside volume groups and their VIOS are excluded, so these callers opt out and read as
before. A stricter read there could lose the ID of something just created:

- `job_id_at`: a job ID may hold a space, and a saved handle would become unreadable;
- `_parent` in `_api_inventory.py` and `checked_partition_resource` in
  `lpar/configuration.py`: both check partition create replies, and read some VIOS rows;
- other `_check_links` callers, which include the partition and adapter create replies.

The two job URL checks need no opt-out: they already refuse such text.

A percent-encoded space or control character is not refused by the rule. Each comparison with
an expected path still fails on it. `check_links` still checks the decoded path.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC. The HMC is
  authenticated, but its replies may be damaged. No boundary is added.
- Invariants: where the rule applies, a damaged link does not decide which system, VIOS or
  group a reply belongs to. Valid links stay accepted. Messages do not quote the link.
- Accepted: a storage command stops on a damaged link that it used to accept. After a write, the
  reader's existing error says to reconcile. No such link has been seen from an HMC.
- Accepted: the opted-out callers still accept a damaged link. So do `_system_uuid_from_vios`,
  which the mapping writes use, and `_vios_native_identity`: they parse by themselves. No owner.
- Covered elsewhere: UUID migration (#2382, #2383), hardware runs (#2279).

## Success

1. The three functions refuse a tab, newline, carriage return, space or other non-printable
   character with their present exception types: `ValueError`, `HMCError`, `HMCError`.
2. Path-only and `https` links, with a UUID in any letter case, give the same result as before.
3. The opted-out callers give the same result as before.
4. The two 2026-12-24 designs no longer list this as not covered.

## Validation

- `focused-test`, 1 and 2: `tests/storage/test_guarded_inventory.py` calls each function with
  each character and each valid form. A group reply and a VIOS reply with a damaged SELF link are
  refused. Red before the change: the damaged links are accepted.
- `focused-test`, 3: `tests/unit/test_api_inventory.py` reads a job link with a space, and
  `tests/unit/test_api_lifecycle.py` a created partition whose links hold a tab, also through
  `checked_partition_resource`. Red if a caller loses its opt-out.
- `focused-test`, `check_links`: the existing decommission and provisioning tests.
- `task-test-not-applicable`, 4: prose that no program reads.
