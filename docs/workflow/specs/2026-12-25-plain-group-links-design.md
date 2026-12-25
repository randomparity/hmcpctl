# Refuse volume group links with whitespace or control characters (#2511)

## Problem

`urlsplit` deletes tabs, newlines and carriage returns. The volume group readers check the
parsed path, so `/rest/api/uom/Managed<tab>System/<uuid>` passes as a valid parent link.

## Scope

`is_plain_link` in `client/volume_group_inventory.py` holds the rule: the text is printable and
has no space. `_reference`, `_parent_reference` and `_scoped_group_link` apply it before they
parse. Volume group and VIOS readers also apply it to SELF, `first` and `last` links, through
`_check_links(..., plain=True)`. `check_links` in `provisioning/media.py` reuses it with the
same result.

Links outside volume groups and their VIOS are excluded. These callers opt out, except for VIOS
rows, because a stricter read could lose the ID of something just created:

- `job_id_at`: a refused link would lose the ID of a started job;
- `_parent` in `_api_inventory.py` and `checked_partition_resource` in
  `lpar/configuration.py`: both check partition create replies;
- other `_check_links` callers, which include the partition and adapter create replies.

The two job URL checks need no opt-out: they already refuse such text. Three reads share the
strict code and become stricter: virtual switch lists, client partition links in VIOS mappings,
and partition links in the running-guest live-test arm.

A percent-encoded space or control character is not refused by the rule. Each comparison with
an expected path still fails on it. `check_links` still checks the decoded path.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC. The HMC is
  authenticated, but its replies may be damaged. No boundary is added.
- Invariants: where the rule applies, a damaged link does not decide which system, VIOS or
  group a reply belongs to. Valid links stay accepted. Messages do not quote the link.
- Accepted: a storage command stops on a damaged link that it used to accept. After a write, the
  reader's existing error says to reconcile. No such link has been seen from an HMC.
- Accepted: opted-out callers still accept a damaged link. So do VIOS readers with own parsing, as
  `_system_uuid_from_vios` (mapping writes), `_vios_native_identity`, `_backing_target`. No owner.
- Covered elsewhere: UUID migration (#2382, #2383), hardware runs (#2279).

## Success

1. The three functions refuse a tab, newline, carriage return, space or other non-printable
   character with their present exception types.
2. Path-only and `https` links, with a UUID in any letter case, give the same result as before.
3. The opted-out callers give the same result as before.
4. The two 2026-12-24 designs and ADR 0554 no longer list this as open.

## Validation

- `focused-test`, 1 and 2: `tests/storage/test_guarded_inventory.py` calls each function with
  each character and valid form, and reads replies with a damaged SELF link. Red before the
  change: damaged links are accepted.
- `focused-test`, 3: `tests/unit/test_api_inventory.py` and `test_api_lifecycle.py` read a job
  link with a tab, and partition and VIOS rows with a tab. Red if an opt-out is lost or
  covers VIOS.
- `focused-test`, `check_links`: the existing decommission and provisioning tests.
- `task-test-not-applicable`, 4: prose that no program reads.
