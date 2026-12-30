"""End-to-end operation contracts over a stateful native transport boundary."""

import inspect
import xml.etree.ElementTree as ET
from copy import deepcopy
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from conftest import live_response
from lifecycle_fixtures import LPAR
from lpar.test_partition_profiles import A, field, profile
from resource_uuid_cases import INVALID_UUIDS, MIXED, NON_STRING_UUIDS

from hmcpctl.client.client_parse import parse_hmc_feed
from hmcpctl.client.client_profiles import NativeProfile
from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.documents.partition_profile import N, ProfilePatch, compare_profiles
from hmcpctl.errors import HMCError, HMCTLSFingerprintError
from hmcpctl.operations.lpar.profiles.core import (
    ProfileOverwrite,
    _job_identity,
    delete_partition_profile,
    list_partition_profiles,
    profile_overwrite,
    read_partition_profile,
    save_current_partition_profile,
    set_default_partition_profile,
    update_partition_profile,
)
from hmcpctl.xmlutil import WEB_NS

S = "22222222-2222-4222-8222-222222222222"
P = "11111111-1111-4111-8111-111111111111"
F = "33333333-3333-4333-8333-333333333333"
G = "44444444-4444-4444-8444-444444444444"


class NativeService:
    def __init__(self, kind="LogicalPartition"):
        self.kind = kind
        self.docs = {F: profile(), G: profile()}
        field(self.docs[F], "ProfileName").text = "source"
        field(self.docs[G], "ProfileName").text = "other"
        for key, root in self.docs.items():
            field(root, "Metadata/Atom/AtomID").text = key
            field(root, "AssociatedPartition").set(
                "href", f"https://hmc.test:443/rest/api/uom/{kind}/{P}"
            )
        self.etags = {F: "e1", G: "e1"}
        self.parent = {
            "PartitionName": "partition",
            "PartitionID": "1",
            "Description": "",
            "DefaultProfileName": "other",
            "LastActivatedProfile": "other",
            "CurrentProfileSync": "Disabled",
        }
        self.calls = []
        self.jobs = {}
        self.job_number = 0
        self.add_field = False
        self.post_status = 200
        self.delete_status = 204
        self.job_error = False
        self.copy_drift = False
        self.readback_error = False
        self.wrote = False
        self.hmc = MagicMock(spec=HMCClient)
        self.hmc.config = HMCConfig.from_mapping({"host": "hmc.test", "user": "test"})
        self.hmc.list_system_summaries = AsyncMock(
            return_value=[{"UUID": S, "SystemName": "system"}]
        )
        self.hmc.get_managed_system = AsyncMock(
            return_value={"UUID": S, "Resource": {"SystemName": "system"}}
        )
        self.hmc.list_logical_partitions = AsyncMock(
            side_effect=lambda system: (
                [{"UUID": P, "Resource": deepcopy(self.parent)}]
                if self.kind == "LogicalPartition"
                else []
            )
        )
        self.hmc.list_vios = AsyncMock(
            side_effect=lambda system: (
                [{"UUID": P, "Resource": deepcopy(self.parent)}]
                if self.kind == "VirtualIOServer"
                else []
            )
        )
        self.hmc.get_uom = AsyncMock(
            side_effect=lambda kind, uuid, **kwargs: {
                "UUID": P,
                "Resource": deepcopy(self.parent),
            }
        )
        self.hmc.list_child = AsyncMock(
            side_effect=lambda *args: [
                {
                    "UUID": key,
                    "Resource": {"ProfileName": field(root, "ProfileName").text},
                }
                for key, root in self.docs.items()
            ]
        )
        self.hmc._request_with_uuid_path_arguments = AsyncMock(side_effect=self.request)
        self.hmc._rest_base_url = "https://hmc.test:443"
        self.feed_transform = lambda xml: xml
        self.hmc._request = AsyncMock(side_effect=self.job_response)
        self.hmc.submit_job = AsyncMock(side_effect=self.submit)
        self.hmc._submit_job_response = AsyncMock(side_effect=self.submit_response)
        self.submitted_xml = None
        self.hmc.wait_for_job_entry = AsyncMock(
            side_effect=lambda *a, **k: deepcopy(self.job)
        )
        self.hmc.get_job_entry = AsyncMock(
            side_effect=lambda ident, **kwargs: deepcopy(self.jobs.get(ident))
        )
        self.hmc.get_console_info = AsyncMock(
            return_value={
                "Resource": {
                    "VersionInfo": {
                        "Version": "10",
                        "Release": "3",
                        "ServicePackName": "1060",
                    }
                }
            }
        )
        self.hmc.delete_child = AsyncMock(side_effect=self.delete)

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        key = path.rsplit("/", 1)[-1]
        if method == "GET":
            if key == "LogicalPartitionProfile":
                rows = "".join(
                    f"<entry><id>urn:uuid:{ident}</id><content>"
                    + ET.tostring(profile, encoding="unicode")
                    + "</content></entry>"
                    for ident, profile in self.docs.items()
                )
                xml = f'<feed xmlns="{A}">{rows}</feed>'
                return httpx.Response(
                    200,
                    text=self.feed_transform(xml) if self.job_number else xml,
                    request=httpx.Request(method, "https://hmc.test" + path),
                )
            if self.readback_error and self.wrote:
                raise HMCError("readback unavailable")
            root = self.docs[key]
            raw = (
                f'<entry xmlns="{A}"><id>urn:uuid:{key}</id><published>stable</published><content>'
                + ET.tostring(root, encoding="unicode")
                + "</content></entry>"
            )
            return httpx.Response(200, text=raw, headers={"ETag": self.etags[key]})
        if method == "DELETE":
            del self.docs[key]
            return httpx.Response(self.delete_status)
        if method == "POST":
            if self.post_status == 412:
                return httpx.Response(412)
            self.docs[key] = ET.fromstring(kwargs["content"])
            self.etags[key] = "e2"
            self.wrote = True
            if self.add_field:
                ET.SubElement(
                    field(self.docs[key], "ProfileMemory"),
                    N + "ServerAdded",
                    {"kb": "CUD"},
                ).text = "0"
            return httpx.Response(self.post_status)
        if method == "PUT":
            key = "55555555-5555-4555-8555-555555555555"
            root = ET.fromstring(kwargs["content"])
            # The HMC refuses a profile name past 31 characters (HSCL059F, #1868).
            if len(field(root, "ProfileName").text) > 31:
                return live_response("rest-profile-create-name-too-long")[1]

            # Reconstruct only server-derived readonly fields; honor every submitted writable value.
            def hydrate(payload, template):
                for index, original in enumerate(template):
                    matches = [c for c in payload if c.tag == original.tag]
                    if not matches and original.get("kb") in {"ROR", "ROO"}:
                        payload.insert(index, deepcopy(original))
                    elif len(matches) == 1 and len(original):
                        hydrate(matches[0], original)

            hydrate(root, self.docs[F])
            atom = field(root, "Metadata/Atom")
            ET.SubElement(atom, N + "AtomID").text = key
            ET.SubElement(atom, N + "AtomCreated").text = "later"
            field(root, "SettingID").text = "new"
            if self.copy_drift:
                field(root, "ProfileMemory/DesiredMemory").text = "999"
            self.docs[key] = root
            self.etags[key] = "new-etag"
            return httpx.Response(201)
        raise AssertionError(method)

    def submit_response(self, path, document):
        resource = self.submit(path, document)["Resource"]
        body = self.submitted_xml or (
            '<JobResponse xmlns="http://www.ibm.com/xmlns/systems/power/firmware/web/mc/2012_10/">'
            f"<JobID>{resource['JobID']}</JobID><Status>NOT_STARTED</Status></JobResponse>"
        )
        return httpx.Response(
            202, text=body, request=httpx.Request("PUT", "https://hmc.test" + path)
        )

    def job_response(self, method, path, **kwargs):
        assert method == "GET"
        ident = path.rsplit("/", 1)[-1]
        resource = self.jobs[ident]["Resource"]
        xml = getattr(self, "terminal_xml", None)
        if xml is None:
            params = "".join(
                f"<JobParameter><ParameterName>{p['ParameterName']}</ParameterName>"
                f"<ParameterValue>{p['ParameterValue']}</ParameterValue></JobParameter>"
                for p in resource["Results"]["JobParameter"]
            )
            xml = (
                f'<JobResponse xmlns="http://www.ibm.com/xmlns/systems/power/firmware/web/mc/2012_10/">'
                f"<JobID>{ident}</JobID><Status>{resource['Status']}</Status>"
                f"<Results>{params}</Results></JobResponse>"
            )
        return httpx.Response(
            200, text=xml, request=httpx.Request(method, "https://hmc.test" + path)
        )

    def submit(self, path, document):
        self.calls.append(("JOB", path, {}))
        root = ET.fromstring(document)
        ns = "{http://www.ibm.com/xmlns/systems/power/firmware/web/mc/2012_10/}"
        params = {
            n.find(ns + "ParameterName").text: n.find(ns + "ParameterValue").text or ""
            for n in root.iter(ns + "JobParameter")
        }
        if path.endswith("/ChangeDefaultProfileName"):
            self.parent["DefaultProfileName"] = params["DefaultProfileName"]
        if path.endswith("/SaveCurrentConfig") and not self.job_error:
            name = params["PartitionProfileName"]
            matches = [
                k for k, r in self.docs.items() if field(r, "ProfileName").text == name
            ]
            if matches:
                field(
                    self.docs[matches[0]], "ProfileMemory/DesiredMemory"
                ).text = "1024"
                self.etags[matches[0]] = "saved"
            else:
                key = "66666666-6666-4666-8666-666666666666"
                self.docs[key] = deepcopy(self.docs[F])
                field(self.docs[key], "ProfileName").text = name
                field(self.docs[key], "Metadata/Atom/AtomID").text = key
                field(self.docs[key], "ProfileMemory/DesiredMemory").text = "1024"
                self.etags[key] = "saved"
        self.job_number += 1
        self.job = {
            "Resource": {
                "JobID": f"job-{self.job_number}",
                "Status": "COMPLETED_WITH_ERROR" if self.job_error else "COMPLETED_OK",
                "Results": {
                    "JobParameter": [
                        {"ParameterName": k, "ParameterValue": v}
                        for k, v in {
                            "returnCode": "1" if self.job_error else "0",
                            "result": "",
                            "detailedStatus": "",
                        }.items()
                    ]
                },
            }
        }
        self.jobs[self.job["Resource"]["JobID"]] = deepcopy(self.job)
        return deepcopy(self.job)

    def delete(self, kind, parent, child, uuid):
        self.request("DELETE", f"/rest/api/uom/{kind}/{parent}/{child}/{uuid}")


@pytest.fixture
def service(monkeypatch):
    state = NativeService()
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.profiles.core.run_hmc_command",
        AsyncMock(return_value="No results were found.\n"),
    )
    return state


@pytest.mark.asyncio
async def test_list_and_exact_read_cover_names_and_preserve_saved_fields(service):
    result = await list_partition_profiles(
        hmc=service.hmc, system_name_or_uuid=S, lpar_name_or_uuid=P
    )
    assert {r.name for r in result.profiles} == {"source", "other"}
    record = await read_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
    )
    assert record.uuid == F and record.etag == "e1"
    assert record.fields["ProfileMemory"]["DesiredMemory"] == "768"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [False, True])
async def test_patch_requested_change_and_preservation_are_independent(service, drift):
    service.add_field = drift
    result = await update_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        patch=ProfilePatch(desired_memory=1024),
        exclusive_writer_window=True,
    )
    assert result.execution == "completed" and result.requested_change == "verified"
    assert result.preservation == ("drifted" if drift else "verified")
    assert result.before_etag == "e1" and result.after_etag == "e2"
    assert bool(result.differences) == drift
    if drift:
        assert any(
            "applied with preservation drift" in text for text in result.diagnostics
        )


@pytest.mark.asyncio
async def test_http_error_after_possible_effect_never_claims_rejection(service):
    service.post_status = 500
    result = await update_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        patch=ProfilePatch(desired_memory=1024),
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown" and result.requested_change == "unverified"
    assert len([c for c in service.calls if c[0] == "POST"]) == 1


@pytest.mark.asyncio
async def test_412_is_known_rejection_without_retry(service):
    service.post_status = 412
    result = await update_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        patch=ProfilePatch(desired_memory=1024),
        exclusive_writer_window=True,
    )
    assert result.execution == "rejected"
    assert field(service.docs[F], "ProfileMemory/DesiredMemory").text == "768"


@pytest.mark.asyncio
async def test_successful_write_with_unavailable_readback_is_not_applied(service):
    service.readback_error = True
    result = await update_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        patch=ProfilePatch(desired_memory=1024),
        exclusive_writer_window=True,
    )
    assert (
        result.execution == "completed"
        and result.requested_change == "unverified"
        and result.preservation == "unverified"
    )


@pytest.mark.asyncio
async def test_prewrite_etag_and_exclusive_window_refuse_before_effect(service):
    with pytest.raises(PermissionError):
        await update_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="e1",
            patch=ProfilePatch(name="new"),
        )
    with pytest.raises(ValueError):
        await update_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="wrong",
            patch=ProfilePatch(name="new"),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_foreign_ownership_is_checked_before_any_profile_write(service):
    service.parent["Description"] = "[hmcpctl owner:another-agent created:2026-08-14]"
    with pytest.raises(PermissionError):
        await update_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="e1",
            patch=ProfilePatch(name="new"),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_default_job_and_readback_use_selected_profile_name(service):
    result = await set_default_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        exclusive_writer_window=True,
    )
    assert result.execution == "completed" and result.requested_change == "verified"
    assert service.parent["DefaultProfileName"] == "source"
    assert service.hmc.submit_job.call_args.args[0].endswith(
        f"/LogicalPartition/{P}/do/ChangeDefaultProfileName"
    )


@pytest.mark.asyncio
async def test_default_readback_fingerprint_failure_is_marked_and_stops(
    service, monkeypatch
):
    from hmcpctl.operations.lpar.profiles import core as profiles

    target = profiles._target
    stopped_calls = None

    async def read_target(*args, **kwargs):
        nonlocal stopped_calls
        if service.hmc.submit_job.called:
            stopped_calls = len(service.calls)
            raise HMCTLSFingerprintError("private-pin")
        return await target(*args, **kwargs)

    monkeypatch.setattr(profiles, "_target", read_target)
    result = await set_default_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        exclusive_writer_window=True,
    )
    assert result.diagnostics == ("tls-identity-verification-failed",)
    assert "private-pin" not in result.error
    assert result.execution == "completed"
    assert result.requested_change == "unverified"
    assert stopped_calls is not None and len(service.calls) == stopped_calls


@pytest.mark.asyncio
async def test_new_profile_save_does_not_require_overwrite_or_recovery(service):
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="new",
        exclusive_writer_window=True,
    )
    assert (
        result.execution == "completed"
        and result.requested_change == "verified"
        and result.recovery_profile is None
    )


@pytest.mark.asyncio
async def test_existing_save_requires_explicit_overwrite_and_etag(service):
    with pytest.raises(ValueError):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="source",
            exclusive_writer_window=True,
        )
    with pytest.raises(ValueError):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="source",
            overwrite=ProfileOverwrite(),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_overwrite_preconditions_cannot_target_a_nonexistent_profile(service):
    with pytest.raises(ValueError, match="nonexistent profile"):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="new",
            overwrite=ProfileOverwrite("e1"),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_overwrite_must_be_a_profile_overwrite(service):
    with pytest.raises(TypeError, match="ProfileOverwrite"):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="source",
            overwrite=True,  # type: ignore[arg-type]
            exclusive_writer_window=True,
        )
    assert not service.calls


def test_profile_overwrite_is_frozen_and_slotted():
    value = ProfileOverwrite("e1")
    assert not hasattr(value, "__dict__")
    with pytest.raises(AttributeError):
        value.expected_etag = "e2"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ((False, None, None), None),
        ((True, None, None), ProfileOverwrite()),
        ((True, "e1", None), ProfileOverwrite("e1")),
        ((True, "e1", "kept"), ProfileOverwrite("e1", "kept")),
        ((False, "e1", None), ProfileOverwrite("e1", None, False)),
        ((False, None, "kept"), ProfileOverwrite(None, "kept", False)),
    ],
)
def test_flat_flags_fold_into_profile_overwrite(flags, expected):
    assert profile_overwrite(*flags) == expected


def test_a_non_boolean_overwrite_flag_is_a_type_error():
    with pytest.raises(TypeError, match="overwrite must be boolean"):
        profile_overwrite("yes", None, None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_overwrite_without_etag_still_creates_a_nonexistent_profile(service):
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="new",
        overwrite=profile_overwrite(True, None, None),
        exclusive_writer_window=True,
    )
    assert result.execution == "completed" and result.requested_change == "verified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flags", "name", "match"),
    [
        (
            (False, "e1", None),
            "source",
            "requires explicit overwrite=true and expected_etag",
        ),
        (
            (False, None, "kept"),
            "source",
            "requires explicit overwrite=true and expected_etag",
        ),
        ((False, "e1", None), "new", "cannot target a nonexistent profile"),
        ((False, None, "kept"), "new", "cannot target a nonexistent profile"),
        ((True, None, None), "source", "expected_etag must match a fresh contained"),
        ((True, "e1", None), "new", "cannot target a nonexistent profile"),
    ],
)
async def test_flat_flag_errors_keep_their_messages_and_order(
    service, flags, name, match
):
    with pytest.raises(ValueError, match=match):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name=name,
            overwrite=profile_overwrite(*flags),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_force_save_has_verified_retained_copy_before_job(service):
    baseline = deepcopy(service.docs[F])
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.execution == "completed" and result.requested_change == "verified"
    assert result.recovery_verified and result.recovery_profile
    assert len(result.recovery_profile.name) <= 31
    copy = service.docs[result.recovery_profile.uuid]
    assert compare_profiles(baseline, copy, recovery=True).equal
    assert field(service.docs[F], "ProfileMemory/DesiredMemory").text == "1024"
    assert [c[0] for c in service.calls if c[0] != "GET"] == ["PUT", "JOB"]


@pytest.mark.asyncio
async def test_drifted_recovery_copy_prevents_force_job_and_retains_copy(service):
    service.copy_drift = True
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.requested_change == "unverified" and not result.recovery_verified
    assert result.recovery_profile and result.recovery_profile.uuid in service.docs
    service.hmc.submit_job.assert_not_called()
    assert field(service.docs[F], "ProfileMemory/DesiredMemory").text == "768"


@pytest.mark.asyncio
async def test_failed_native_overwrite_retains_verified_recovery_and_uncertain_destination(
    service,
):
    service.job_error = True
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown" and result.requested_change == "unverified"
    assert result.recovery_verified and result.recovery_profile.uuid in service.docs
    service.hmc.delete_child.assert_not_called()


@pytest.mark.asyncio
async def test_refused_recovery_copy_is_classified_and_never_force_saves(
    service, monkeypatch
):
    # The pre-#1868 32-character name, so the HMC answers with the captured refusal.
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.profiles.core.secrets.token_hex", lambda n: "ab" * 12
    )
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    name = "hmcprec-" + "ab" * 12
    assert result.error.startswith(
        "recovery step failed; overwrite not submitted; reconcile recovery profile "
        + name
        + " if present:"
    )
    assert "HSCL059F" in result.error
    assert "REDACTED-SESSION" not in result.error
    assert "REDACTED-COOKIE" not in result.error
    assert result.recovery_profile.name == name and not result.recovery_verified
    service.hmc.submit_job.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protected", ["default", "current", "sync", "last", "system-profile"]
)
async def test_delete_refuses_each_protected_case(service, monkeypatch, protected):
    if protected == "default":
        service.parent["DefaultProfileName"] = "source"
    if protected == "current":
        service.parent["LastActivatedProfile"] = "source"
    if protected == "sync":
        service.parent["CurrentProfileSync"] = "On"
    if protected == "last":
        del service.docs[G]
    if protected == "system-profile":
        monkeypatch.setattr(
            "hmcpctl.operations.lpar.profiles.core.run_hmc_command",
            AsyncMock(return_value="name\nexisting\n"),
        )
    with pytest.raises((ValueError, PermissionError)):
        await delete_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="e1",
            exclusive_writer_window=True,
        )
    service.hmc.delete_child.assert_not_called()


@pytest.mark.asyncio
async def test_delete_confirms_absence_and_preserves_other_profiles(service):
    result = await delete_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        exclusive_writer_window=True,
    )
    assert result.execution == "completed" and result.requested_change == "verified"
    assert set(service.docs) == {G}


@pytest.mark.asyncio
async def test_vios_paths_and_jobs_are_not_lpar_aliases(monkeypatch):
    state = NativeService("VirtualIOServer")
    result = await set_default_partition_profile(
        hmc=state.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        partition_type="VirtualIOServer",
        exclusive_writer_window=True,
    )
    assert result.requested_change == "verified"
    assert state.hmc.submit_job.call_args.args[0].endswith(
        f"/VirtualIOServer/{P}/do/ChangeDefaultProfileName"
    )
    state.hmc.list_logical_partitions.assert_not_called()


@pytest.mark.asyncio
async def test_staleness_after_copy_keeps_its_identity_in_outcome(service):
    def parent_read(*args, **kwargs):
        resource = deepcopy(service.parent)
        if len(service.docs) > 2:
            resource["DefaultProfileName"] = "changed-by-independent-writer"
        return {"UUID": P, "Resource": resource}

    service.hmc.get_uom.side_effect = parent_read
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.recovery_profile is not None
    assert result.recovery_profile.uuid in service.docs
    service.hmc.submit_job.assert_not_called()


@pytest.mark.asyncio
async def test_cancelled_copy_reports_retained_recovery_name(service):
    import asyncio

    original = service.request

    def cancel_after_put(method, path, **kwargs):
        result = original(method, path, **kwargs)
        if method == "PUT":
            raise asyncio.CancelledError()
        return result

    service.hmc._request_with_uuid_path_arguments.side_effect = cancel_after_put
    with pytest.raises(asyncio.CancelledError) as caught:
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="source",
            overwrite=ProfileOverwrite("e1"),
            exclusive_writer_window=True,
        )
    recovery = next(root for key, root in service.docs.items() if key not in {F, G})
    assert any(
        field(recovery, "ProfileName").text in n
        for n in getattr(caught.value, "__notes__", [])
    )
    service.hmc.submit_job.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "missing-code",
        "duplicate-code",
        "stderr",
        "wrong-job",
        "not-terminal",
        "missing-result",
    ],
)
async def test_job_normalization_does_not_promote_malformed_or_partial_results(
    service, failure
):
    def terminal(*args, **kwargs):
        job = deepcopy(service.job)
        parameters = job["Resource"]["Results"]["JobParameter"]
        if failure == "missing-code":
            parameters[:] = [
                p for p in parameters if p["ParameterName"] != "returnCode"
            ]
        elif failure == "duplicate-code":
            parameters.append({"ParameterName": "returnCode", "ParameterValue": "0"})
        elif failure == "stderr":
            next(p for p in parameters if p["ParameterName"] == "detailedStatus")[
                "ParameterValue"
            ] = "warning"
        elif failure == "wrong-job":
            job["Resource"]["JobID"] = "different-job"
        elif failure == "not-terminal":
            job["Resource"]["Status"] = "RUNNING"
        else:
            parameters[:] = [p for p in parameters if p["ParameterName"] != "result"]
        return job

    service.hmc.wait_for_job_entry.side_effect = terminal
    result = await set_default_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown" and result.requested_change == "unverified"
    assert service.hmc.submit_job.call_count == 1
    assert result.job is None or result.job.job is None


@pytest.mark.asyncio
async def test_stale_parent_snapshot_before_patch_refuses_write(service):
    calls = 0

    def parent(*args, **kwargs):
        nonlocal calls
        calls += 1
        resource = deepcopy(service.parent)
        if calls > 1:
            resource["CurrentProfileSync"] = "On"
        return {"UUID": P, "Resource": resource}

    service.hmc.get_uom.side_effect = parent
    with pytest.raises(ValueError):
        await update_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="e1",
            patch=ProfilePatch(name="new"),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_save_full_system_profile_refuses_before_copy_or_force(service):
    field(service.docs[F], "ProfileType").text = "FULL_SYSTEM_LPAR_PROFILE_TYPE"
    with pytest.raises(ValueError):
        await save_current_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            name="source",
            overwrite=ProfileOverwrite("e1"),
            exclusive_writer_window=True,
        )
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_existing_recovery_copy_is_revalidated_and_reused(service):
    original = service.docs[F]
    recovery = deepcopy(original)
    field(recovery, "ProfileName").text = "retained"
    field(recovery, "SettingID").text = "copy-id"
    field(
        recovery, "Metadata/Atom/AtomID"
    ).text = "55555555-5555-4555-8555-555555555555"
    field(recovery, "Metadata/Atom/AtomCreated").text = "later"
    service.docs["55555555-5555-4555-8555-555555555555"] = recovery
    service.etags["55555555-5555-4555-8555-555555555555"] = "copy"
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1", recovery_profile_selector="retained"),
        exclusive_writer_window=True,
    )
    assert result.recovery_verified and result.requested_change == "verified"
    assert not [c for c in service.calls if c[0] == "PUT"]


@pytest.mark.asyncio
async def test_overwrite_identity_drift_is_not_verified_save(service):
    def terminal(*args, **kwargs):
        field(service.docs[F], "SettingID").text = "unexpected-new-identity"
        return deepcopy(service.job)

    service.hmc.wait_for_job_entry.side_effect = terminal
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.requested_change == "unverified"
    assert result.recovery_verified and result.recovery_profile.uuid in service.docs


@pytest.mark.asyncio
async def test_top_level_job_error_data_prevents_verified_completion(service):
    def terminal(*args, **kwargs):
        job = deepcopy(service.job)
        job["Resource"]["ErrorData"] = {"Message": "synthetic job error"}
        return job

    service.hmc.wait_for_job_entry.side_effect = terminal
    result = await set_default_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown" and result.requested_change == "unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "name:lpar_ids:profile_names\n",
        "No results were found.\n[stderr]\nwarning",
        "malformed",
    ],
)
async def test_empty_or_malformed_system_profile_read_never_proves_absence(
    service, monkeypatch, raw
):
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.profiles.core.run_hmc_command",
        AsyncMock(return_value=raw),
    )
    with pytest.raises(ValueError):
        await delete_partition_profile(
            hmc=service.hmc,
            system_name_or_uuid=S,
            lpar_name_or_uuid=P,
            profile_selector="source",
            expected_etag="e1",
            exclusive_writer_window=True,
        )
    service.hmc.delete_child.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["list", "read", "update", "new-save", "overwrite-save", "delete"]
)
async def test_vios_lifecycle_retains_its_own_containment_and_native_paths(
    monkeypatch, action
):
    state = NativeService("VirtualIOServer")
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.profiles.core.run_hmc_command",
        AsyncMock(return_value="No results were found.\n"),
    )
    kwargs = {"partition_type": "VirtualIOServer"}
    if action == "list":
        result = await list_partition_profiles(
            hmc=state.hmc, system_name_or_uuid=S, lpar_name_or_uuid=P, **kwargs
        )
        assert {r.name for r in result.profiles} == {"source", "other"}
    elif action == "read":
        assert (
            await read_partition_profile(
                hmc=state.hmc,
                system_name_or_uuid=S,
                lpar_name_or_uuid=P,
                profile_selector="source",
                **kwargs,
            )
        ).uuid == F
    else:
        kwargs["exclusive_writer_window"] = True
        if action == "update":
            result = await update_partition_profile(
                hmc=state.hmc,
                system_name_or_uuid=S,
                lpar_name_or_uuid=P,
                profile_selector="source",
                expected_etag="e1",
                patch=ProfilePatch(desired_memory=1024),
                **kwargs,
            )
        elif action == "new-save":
            result = await save_current_partition_profile(
                hmc=state.hmc,
                system_name_or_uuid=S,
                lpar_name_or_uuid=P,
                name="new",
                **kwargs,
            )
        elif action == "overwrite-save":
            result = await save_current_partition_profile(
                hmc=state.hmc,
                system_name_or_uuid=S,
                lpar_name_or_uuid=P,
                name="source",
                overwrite=ProfileOverwrite("e1"),
                **kwargs,
            )
            assert result.recovery_verified
        else:
            result = await delete_partition_profile(
                hmc=state.hmc,
                system_name_or_uuid=S,
                lpar_name_or_uuid=P,
                profile_selector="source",
                expected_etag="e1",
                **kwargs,
            )
        assert result.execution == "completed" and result.requested_change == "verified"
    state.hmc.list_logical_partitions.assert_not_called()
    assert all(
        "/LogicalPartition/" not in path
        for method, path, _ in state.calls
        if method not in {"DELETE"}
    )


@pytest.mark.asyncio
async def test_async_recovery_creation_never_admits_force_save(service):
    original = service.request

    def asynchronous(method, path, **kwargs):
        response = original(method, path, **kwargs)
        return httpx.Response(202) if method == "PUT" else response

    service.hmc._request_with_uuid_path_arguments.side_effect = asynchronous
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.recovery_profile is not None and not result.recovery_verified
    assert "overwrite not submitted" in result.error
    service.hmc.submit_job.assert_not_called()


@pytest.mark.asyncio
async def test_async_delete_confirmation_is_not_terminal_completion(service):
    service.delete_status = 202
    result = await delete_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown"
    assert result.requested_change == "verified"
    assert F not in service.docs


@pytest.mark.asyncio
async def test_async_patch_with_visible_changes_does_not_claim_completed_application(
    service,
):
    service.post_status = 202
    service.add_field = True
    result = await update_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        profile_selector="source",
        expected_etag="e1",
        patch=ProfilePatch(desired_memory=1024),
        exclusive_writer_window=True,
    )
    assert result.execution == "unknown" and result.requested_change == "verified"
    assert not result.diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["recovery", "job", "readback"])
async def test_save_fingerprint_failure_retains_known_state_without_more_requests(
    service, monkeypatch, stage
):
    from hmcpctl.operations.lpar.profiles import core as profiles

    failure = HMCTLSFingerprintError("private-pin")
    inventory = profiles._inventory
    stopped_calls = None

    async def fail(*args, **kwargs):
        nonlocal stopped_calls
        stopped_calls = len(service.calls)
        raise failure

    async def read_inventory(*args, **kwargs):
        if service.hmc.submit_job.called:
            return await fail()
        return await inventory(*args, **kwargs)

    if stage == "recovery":
        monkeypatch.setattr(profiles, "write_native_profile", fail)
    elif stage == "job":
        monkeypatch.setattr(profiles, "wait_for_submitted_job", fail)
    else:
        monkeypatch.setattr(profiles, "_inventory", read_inventory)
    result = await save_current_partition_profile(
        hmc=service.hmc,
        system_name_or_uuid=S,
        lpar_name_or_uuid=P,
        name="source",
        overwrite=ProfileOverwrite("e1"),
        exclusive_writer_window=True,
    )
    assert result.diagnostics == ("tls-identity-verification-failed",)
    assert "private-pin" not in result.error
    assert result.recovery_profile is not None
    assert result.recovery_verified is (stage != "recovery")
    assert (result.job is not None) is (stage != "recovery")
    assert result.requested_change == "unverified"
    assert stopped_calls is not None and len(service.calls) == stopped_calls


@pytest.mark.parametrize(
    "operation",
    [
        list_partition_profiles,
        read_partition_profile,
        update_partition_profile,
        set_default_partition_profile,
        save_current_partition_profile,
        delete_partition_profile,
    ],
)
def test_profile_operations_use_partition_first_selectors(operation):
    parameters = inspect.signature(operation).parameters
    assert list(parameters)[:2] == ["hmc", "lpar_name_or_uuid"]
    assert parameters["system_name_or_uuid"].kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize(
    "stage,status", [("submission", 200), ("readback", 200), ("readback", 202)]
)
async def test_profile_mutation_tls_failure_retains_execution_and_stops(
    service, kind, action, stage, status
):
    state = NativeService(kind)
    state.post_status = status
    state.delete_status = status
    native_request = state.request
    dispatched = False
    stopped_calls = None
    writes = []

    def request(method, path, **kwargs):
        nonlocal dispatched, stopped_calls
        if method in {"POST", "DELETE"}:
            dispatched = True
            writes.append(method)
        if dispatched and (
            stage == "submission"
            and method in {"POST", "DELETE"}
            or stage == "readback"
            and method == "GET"
        ):
            stopped_calls = len(state.hmc.mock_calls)
            raise HMCTLSFingerprintError("private-pin")
        return native_request(method, path, **kwargs)

    state.hmc._request_with_uuid_path_arguments.side_effect = request
    arguments = {
        "hmc": state.hmc,
        "system_name_or_uuid": S,
        "lpar_name_or_uuid": P,
        "profile_selector": "source",
        "expected_etag": "e1",
        "partition_type": kind,
        "exclusive_writer_window": True,
    }
    if action == "update":
        result = await update_partition_profile(
            **arguments, patch=ProfilePatch(desired_memory=1024)
        )
    else:
        result = await delete_partition_profile(**arguments)
    assert result.diagnostics == ("tls-identity-verification-failed",)
    assert "private-pin" not in result.error
    assert "Reconcile known profile and job state before retrying" in result.error
    assert result.execution == (
        "completed" if stage == "readback" and status == 200 else "unknown"
    )
    assert result.requested_change == result.preservation == "unverified"
    assert result.before_etag == "e1" and result.after_etag is None
    assert result.profile_uuid == F and result.partition_type == kind
    assert writes == ["POST" if action == "update" else "DELETE"]
    assert stopped_calls is not None and len(state.hmc.mock_calls) == stopped_calls
    state.hmc.submit_job.assert_not_awaited()


@pytest.mark.parametrize(
    "link",
    [
        "https://hmc.test:443/rest/api/uom/jobs/J1",
        "https://HMC.test/rest/api/uom/jobs/J1",
        "/rest/api/uom/jobs/J1",
    ],
)
def test_profile_job_host_matches_dns_case(service, link):
    service.hmc.config.host = "Hmc.TEST"
    entry = {"Resource": {"JobID": "J1"}, "link": link}
    assert _job_identity(service.hmc, entry, "J1") == "J1"


@pytest.mark.parametrize(
    "host,link",
    [
        ("Hmc.TEST", "https://other.test/rest/api/uom/jobs/J1"),
        ("Hmc.TEST", "http://hmc.test/rest/api/uom/jobs/J1"),
        ("Hmc.TEST", "https://hmc.test:12443/rest/api/uom/jobs/J1"),
        ("Hmc.TEST", "https://hmc.test/rest/api/uom/jobs/j1"),
        ("fe80::1%enA", "https://[fe80::1%ena]/rest/api/uom/jobs/J1"),
    ],
)
def test_profile_job_host_rejects_other_endpoint_or_job(service, host, link):
    service.hmc.config.host = host
    entry = {"Resource": {"JobID": "J1"}, "link": link}
    with pytest.raises(ValueError, match="profile job polling link"):
        _job_identity(service.hmc, entry, "J1")


async def fresh_save(service):
    return await save_current_partition_profile(
        service.hmc, P, "new", system_name_or_uuid=S, exclusive_writer_window=True
    )


def fresh_xml(name):
    raw = (
        Path(__file__).parents[1] / "fixtures/live/save-current-fresh.xml"
    ).read_text()
    return raw.replace(LPAR, P).replace("J1", "job-1").replace(">saved<", f">{name}<")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old,new",
    [
        ("", ""),
        ("</Results>", "<ErrorData/></Results>"),
        ("</Progress>", "<errorData/></Progress>"),
        ("<Status>", "<ErrorData>private</ErrorData><Status>"),
        ("<TargetUuid>", "<TargetUuid>wrong"),
        ("<JobID>", "<JobID>other"),
        ("<RequestURL", "<RequestURLx"),
        ("SaveCurrentConfig</", "PowerOn</"),
        ("LogicalPartition</", "VirtualIOServer</"),
        (">new<", ">wrong<"),
        (">0<", "> 0 <"),
        (">0<", ">1<"),
        ("<Results>", "<Results>text"),
        ("<Results>", '<Results xmlns="urn:wrong">'),
        (
            "</Results>",
            "<JobParameter><ParameterName>result</ParameterName></JobParameter></Results>",
        ),
        ("</JobParameters>", "<JobParameter/></JobParameters>"),
        (
            "</Results>",
            "<JobParameter><ParameterName>returnCode</ParameterName></JobParameter></Results>",
        ),
        ("COMPLETED_OK", "COMPLETED_WITH_ERROR"),
        ("<content ", '<content ErrorData="failed" '),
        ("</author>", '<link rel="SELF" href="/rest/api/uom/jobs/J2"/></author>'),
        ('rel="via"', 'rel="other"'),
        ("<title>", "<title>other</title><title>"),
        ('rel="SELF"', 'rel="other"'),
        ("<Atom/>", "<Atom><ErrorData/></Atom>"),
        ("</CompletedTasks>", "<ErrorData/></CompletedTasks>"),
        ("bare", "bare"),
        ("</content>", "</content><ErrorData>private</ErrorData>"),
        ('Config" rel=', 'Config?#" rel='),
        ("<Status>", '<Status xmlns="urn:wrong">'),
        ("<JobID>", "<JobID>wrong</JobID><JobID>"),
    ],
)
async def test_captured_save(service, old, new):
    xml = fresh_xml("new").replace(old, new)
    if old == "bare":
        xml = "<JobResponse" + xml.split("<JobResponse")[1].split("</content>")[0]
    service.terminal_xml = xml
    if new == "<JobID>other":
        service.submitted_xml = (
            fresh_xml("new")
            .replace("COMPLETED_OK", "FAILED_TO_START")
            .replace("returnCode", "ErrorData")
            .replace(">0<", ">private<")
        )
    outcome = await fresh_save(service)
    assert outcome.execution == ("unknown" if old else "completed")
    assert "private" not in str(outcome)
    assert outcome.job.job is None and service.hmc._request.await_count == 1
    if new == "<JobID>other":
        assert outcome.job.status == "FAILED_TO_START"
        assert outcome.job.error == "Job ended with status FAILED_TO_START"
    elif old == "COMPLETED_OK":
        assert outcome.job.status == new
        assert outcome.job.error == "Job ended with status COMPLETED_WITH_ERROR"
    else:
        ambiguous = old == "<JobID>" or ("urn:wrong" in new and old == "<Status>")
        assert outcome.job.status == ("NOT_STARTED" if ambiguous else "COMPLETED_OK")
        assert outcome.job.error is None
    if not old:
        assert outcome.requested_change == "verified" and outcome.return_code == "0"


@pytest.mark.asyncio
async def test_no_contained_readback(service):
    service.terminal_xml = fresh_xml("new")
    service.feed_transform = lambda xml: f'<feed xmlns="{A}"/>'
    service.hmc.list_child.side_effect = lambda *a: []
    outcome = await fresh_save(service)
    assert outcome.execution == "unknown" and outcome.requested_change == "unverified"
    assert "selector" in outcome.error


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["case", "inner", "second"])
@pytest.mark.parametrize("full_result", [True, False])
async def test_readback_identity(service, fault, full_result):
    if not full_result:
        service.terminal_xml = fresh_xml("new")
    original = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    service.docs[original] = service.docs.pop(G)
    field(service.docs[original], "Metadata/Atom/AtomID").text = original
    service.etags[original] = service.etags.pop(G)
    if fault == "second":
        read = service.hmc.list_child.side_effect
        service.hmc.list_child.side_effect = lambda *a: [
            r
            for r in read(*a)
            if service.hmc.list_child.call_count != 1 or r["UUID"] != original
        ]

    original_submit = service.submit

    def submit(*args):
        submitted = original_submit(*args)
        if fault == "inner":
            # Keep the feed consistent so the detail must establish its own identity.
            service.feed_transform = lambda xml: (
                ">66666666-6666-4666-8666-666666666666<".join(
                    xml.rsplit(f">{original}<", 1)
                )
            )
            field(
                service.docs["66666666-6666-4666-8666-666666666666"],
                "Metadata/Atom/AtomID",
            ).text = original
            return submitted
        del service.docs[original]
        service.docs[original.upper()] = service.docs.pop(
            "66666666-6666-4666-8666-666666666666"
        )
        field(
            service.docs[original.upper()], "Metadata/Atom/AtomID"
        ).text = original.upper()
        service.etags[original.upper()] = "new"
        return submitted

    service.submit = submit
    outcome = await fresh_save(service)
    assert outcome.execution == ("completed" if full_result else "unknown")
    assert outcome.requested_change == "unverified" and "identity" in outcome.error


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["default", "force", "vios"])
async def test_short_form_requires_fresh_lpar_save(service, operation):
    if operation == "vios":
        service = NativeService("VirtualIOServer")
    name = "new" if operation == "vios" else "source"
    service.terminal_xml = fresh_xml(name)
    service.hmc.wait_for_job_entry.return_value = parse_hmc_feed(
        service.terminal_xml, "job"
    )[0]
    service.hmc.wait_for_job_entry.side_effect = None
    kwargs = {
        "system_name_or_uuid": S,
        "exclusive_writer_window": True,
        "partition_type": service.kind,
    }
    if operation == "default":
        outcome = await set_default_partition_profile(service.hmc, P, name, **kwargs)
    else:
        overwrite = ProfileOverwrite("e1") if operation == "force" else None
        outcome = await save_current_partition_profile(
            service.hmc, P, name, overwrite=overwrite, **kwargs
        )
    assert outcome.execution == "unknown" and outcome.requested_change == "unverified"
    assert outcome.job.status == "COMPLETED_OK"


def conflicting_profile(xml, fault):
    root = ET.fromstring(xml)
    profile = root.find(f".//{N}LogicalPartitionProfile")
    association = field(profile, "AssociatedPartition")
    href = association.get("href")
    if fault == "mixed":
        association.text = href.replace(P, F)
    elif fault == "link":
        link = ET.SubElement(association, N + "link", href=href)
        ET.SubElement(link, N + "link", href=href.replace(P, F))
    else:
        ET.SubElement(profile, "{urn:other}ProfileName").text = "other"
    return ET.tostring(root, encoding="unicode")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["mixed", "link", "name"])
@pytest.mark.parametrize("feed", [True, False])
async def test_captured_save_requires_unambiguous_parent_and_name(service, feed, fault):
    service.terminal_xml = fresh_xml("new")

    def observe(method, path, **kwargs):
        response = service.request(method, path, **kwargs)
        suffix = (
            "LogicalPartitionProfile"
            if feed
            else "66666666-6666-4666-8666-666666666666"
        )
        if service.job_number and path.endswith(suffix):
            return httpx.Response(
                200,
                text=conflicting_profile(response.text, fault),
                request=httpx.Request(method, "https://hmc.test" + path),
            )
        return response

    service.hmc._request_with_uuid_path_arguments.side_effect = observe
    outcome = await fresh_save(service)
    assert outcome.execution == "unknown" and outcome.requested_change == "unverified"
    assert outcome.job.status == "COMPLETED_OK" and outcome.job.job is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["self", "nested", "nested-id", "range", "header", "scoped", "base"]
)
async def test_captured_save_requires_complete_detail(service, fault):
    service.terminal_xml = fresh_xml("new")
    uuid = "66666666-6666-4666-8666-666666666666"

    def detail(method, path, **kwargs):
        response = service.request(method, path, **kwargs)
        if not path.endswith(uuid):
            return response
        if fault in {"range", "header"}:
            if fault == "range":
                response.headers["Content-Range"] = "bytes 1-30/100"
            else:
                response.headers["Link"] = '<page2>; rel="next"'
            return response
        kind = f"LogicalPartition/{P}/LogicalPartitionProfile"
        target = (
            f"ManagedSystem/{S}/{kind}/{uuid}" if fault == "scoped" else f"{kind}/{F}"
        )
        link = f'<link rel="SELF" href="https://hmc.test/rest/api/uom/{target}"/>'
        if fault == "nested":
            link = f"<entry><id>urn:uuid:{F}</id></entry>"
        if fault == "nested-id":
            direct = f'<link rel="SELF" href="{path}"/>'
            link = direct * 20 + f"<author><id>urn:uuid:{F}</id></author>"
        if fault == "base":
            link = '<author xml:base="https://other.test/"/>'
        xml = response.text.replace("<content>", link + "<content>")
        return httpx.Response(200, text=xml, headers={"ETag": "e2"})

    service.hmc._request_with_uuid_path_arguments.side_effect = detail
    outcome = await fresh_save(service)
    assert outcome.execution == ("completed" if fault == "scoped" else "unknown")
    assert outcome.job.status == "COMPLETED_OK" and outcome.job.job is None
    assert sum(path.endswith(uuid) for _, path, _ in service.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["duplicate-name", "wrong-name", "pagination", "inner-id"]
)
async def test_captured_save_requires_consistent_feed(service, fault):
    service.terminal_xml = fresh_xml("new")
    service.hmc.list_child = partial(HMCClient.list_child, service.hmc)
    service.hmc._get = partial(HMCClient._get, service.hmc)

    def transform(xml):
        if fault == "duplicate-name":
            return xml.replace(">source<", ">new<")
        if fault == "wrong-name":
            return xml.replace(">new<", ">different<")
        if fault == "pagination":
            return xml.replace("</feed>", '<link rel="next" href="page2"/></feed>')
        return xml.replace(">66666666-6666-4666-8666-666666666666<", f">{F}<")

    service.feed_transform = transform
    outcome = await fresh_save(service)
    assert outcome.execution == "unknown" and outcome.requested_change == "unverified"
    assert outcome.job.status == "COMPLETED_OK" and outcome.job.job is None
    assert (
        sum(
            path.endswith("/LogicalPartitionProfile")
            for method, path, _ in service.calls
            if method == "GET"
        )
        == 3
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "old,new",
    [
        ("COMPLETED_OK", "FAILED_TO_START"),
        ("<Status>", f'<Status xmlns:w="{WEB_NS}" w:ErrorData="private">'),
        ("nulljobs/job-1", "nulljobs/other"),
        (
            "</published>",
            '</published><link rel="SELF" href="/rest/api/uom/jobs/other"/>',
        ),
        (">0<", ">1<"),
        ("<Status>", "<ErrorData>private</ErrorData><Status>"),
        (
            "</Results>",
            "<JobParameter><ParameterName>result</ParameterName></JobParameter></Results>",
        ),
        ("</Results>", "<ErrorData>private</ErrorData></Results>"),
    ],
)
async def test_captured_save_refuses_contradictory_submission(service, old, new):
    service.terminal_xml = fresh_xml("new")
    service.submitted_xml = service.terminal_xml.replace(old, new)
    outcome = await fresh_save(service)
    assert outcome.execution == "unknown" and outcome.requested_change == "unverified"
    assert outcome.job.status == "COMPLETED_OK" and outcome.job.job is None
    assert "private" not in str(outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("interim", [False, True])
@pytest.mark.parametrize(
    "old, new",
    [
        ("", ""),
        (">job-1<", ">job-9<"),
        (">0<", ">1<text>0</text><"),
        (">0<", "> 0 <"),
        (">returnCode<", ">wrong<text>returnCode</text><"),
        ("</content>", f'</content><Status xmlns="{WEB_NS}">FAILED_TO_START</Status>'),
        ("feed", f'<Status xmlns="{WEB_NS}">FAILED_TO_START</Status>'),
        (
            "</JobRequestInstance>",
            (
                "<ParameterName>force</ParameterName><ParameterValue>true</ParameterValue>"
                "</JobRequestInstance>"
            ),
        ),
        (
            "</JobRequestInstance>",
            "<ParameterValue>other</ParameterValue></JobRequestInstance>",
        ),
        (
            "</JobRequestInstance>",
            "<ParameterName>force</ParameterName></JobRequestInstance>",
        ),
        (
            "<JobRequestInstance>",
            f'<JobRequestInstance xmlns:w="{WEB_NS}" w:ErrorData="private">',
        ),
        ("<Progress>", f'<Progress xmlns:w="{WEB_NS}" w:errorData="private">'),
        (
            "</content>",
            (
                f'</content><JobParameters xmlns="{WEB_NS}">'
                "<JobParameter><ParameterName>force</ParameterName>"
                "<ParameterValue>true</ParameterValue></JobParameter></JobParameters>"
            ),
        ),
        ("</author>", '<link rel="SELF" href="/rest/api/uom/jobs/other"/></author>'),
        ("</content>", "</content><ErrorData>private</ErrorData>"),
        ("SaveCurrentConfig</", "PowerOn</"),
        ("LogicalPartition</", "VirtualIOServer</"),
        ("do/SaveCurrentConfig", "do/PowerOn"),
        ("do/SaveCurrentConfig", "do/savecurrentconfig"),
        ("<JobParameters>", "<JobParameters/>"),
        ("<JobParameter>", "<Wrapper><JobParameter>"),
        (
            'do/SaveCurrentConfig" rel="via"/>',
            'do/PowerOn" rel="via">PowerOn</RequestURL>',
        ),
        (">new<", "> new <"),
        (">new<", ">other<"),
        (
            "</JobParameters>",
            (
                "<JobParameter><ParameterName>force</ParameterName>"
                "<ParameterValue>true</ParameterValue></JobParameter></JobParameters>"
            ),
        ),
    ],
)
async def test_every_job_echo_must_agree(service, monkeypatch, interim, old, new):
    valid = fresh_xml("new")
    running = valid.replace("COMPLETED_OK", "RUNNING")
    first = running.replace(old, new)
    if old == "feed":
        first = f'<feed xmlns="{A}">{running}{new}</feed>'
    elif old == "<JobParameters>":
        first = running.split(old)[0] + new + running.split("</JobParameters>")[1]
    elif old == "<JobParameter>":
        first = first.replace("</JobParameter>", "</JobParameter></Wrapper>").replace(
            ">new<", ">wrong<"
        )
    service.terminal_xml = valid
    if interim:
        monkeypatch.setattr("asyncio.sleep", AsyncMock())
        request = httpx.Request("GET", "https://hmc.test/rest/api/uom/jobs/job-1")
        service.hmc._request.side_effect = [
            httpx.Response(200, text=body, request=request)
            for body in (first, running, valid)
        ]
    else:
        service.submitted_xml = first

    outcome = await fresh_save(service)
    assert outcome.execution == ("unknown" if old else "completed")
    assert service.hmc._submit_job_response.await_count == 1
    if interim or old != ">job-1<":
        assert outcome.job.status == "COMPLETED_OK" and outcome.job.job is None
        assert service.hmc._request.await_count == (3 if interim else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["etag", "xml", "duplicate", None])
async def test_delete_pairs_feed_aliases_without_relaxing_freshness(service, fault):
    key = MIXED.lower()
    service.docs[key] = service.docs.pop(G)
    field(service.docs[key], "Metadata/Atom/AtomID").text = key
    service.etags[key] = service.etags.pop(G)
    feed = service.hmc.list_child.side_effect

    def inventory(*args):
        rows = feed(*args)
        if service.hmc.list_child.await_count == 2:
            if fault == "etag":
                service.etags[key] = "new"
            if fault == "xml":
                field(service.docs[key], "SettingID").text = "changed"
            if fault == "duplicate":
                rows.append({"UUID": key.upper()})
            return rows
        return [{**row, "UUID": row["UUID"].upper()} for row in rows]

    def read(method, path, **kwargs):
        return service.request(method, path.replace(key.upper(), key), **kwargs)

    service.hmc.list_child.side_effect = inventory
    service.hmc._request_with_uuid_path_arguments.side_effect = read
    deletion = delete_partition_profile(
        service.hmc,
        P,
        "source",
        "e1",
        system_name_or_uuid=S,
        exclusive_writer_window=True,
    )
    if fault:
        with pytest.raises(ValueError, match="changed|duplicate"):
            await deletion
        assert F in service.docs
    else:
        outcome = await deletion
        assert outcome.requested_change == outcome.preservation == "verified"
        assert set(service.docs) == {key}


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_delete_accepts_replies_that_change_uuid_case(service, changed):
    kept = "b" + MIXED[1:]
    for old, new in ((F, MIXED), (G, kept)):
        root = service.docs[new] = service.docs.pop(old)
        service.etags[new] = service.etags.pop(old)
        field(root, "Metadata/Atom/AtomID").text = new
        peers = ET.SubElement(root, N + "PowerControlPartitions", {"kb": "CUD"})
        link = f"https://hmc.test/rest/api/uom/LogicalPartition/{new}"
        ET.SubElement(peers, N + "link", {"href": link})
    reads = 0

    def request(method, path, **kwargs):
        nonlocal reads
        reply = service.request(method, path, **kwargs)
        if method != "GET":
            return reply
        text = reply.text
        for uuid in (MIXED, kept):
            text = text.replace(uuid, (uuid, uuid.upper(), uuid.lower())[reads % 3])
        # Two profiles before the delete are read twice, and the kept one once after it.
        if changed and reads == 4:
            text = text.replace("/LogicalPartition/b", "/LogicalPartition/c")
            text = text.replace("/LogicalPartition/B", "/LogicalPartition/C")
        reads += 1
        return httpx.Response(200, text=text, headers=reply.headers)

    service.hmc._request_with_uuid_path_arguments.side_effect = request
    outcome = await delete_partition_profile(
        service.hmc,
        P,
        "source",
        "e1",
        system_name_or_uuid=S,
        exclusive_writer_window=True,
    )
    assert reads == 5
    assert [path for method, path, _ in service.calls if method == "DELETE"] == [
        f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{MIXED}"
    ]
    if changed:
        assert outcome.requested_change != "verified"
        assert "content/identity changed" in outcome.error
    else:
        assert outcome.requested_change == outcome.preservation == "verified"


@pytest.fixture
def respelled(service, monkeypatch):
    """A service that answers in uppercase UUIDs after its first write or job."""
    monkeypatch.setitem(globals(), "P", MIXED)
    monkeypatch.setitem(globals(), "F", "b" + MIXED[1:])
    state = NativeService()
    state.nested, state.other = "c" + MIXED[1:], None
    atom = field(state.docs[F], "IOConfigurationInstance/Metadata/Atom")
    ET.SubElement(atom, N + "AtomID").text = state.nested

    def request(method, path, **kwargs):
        written = any(call[0] != "GET" for call in state.calls)
        reply = state.request(method, path, **kwargs)
        if method != "GET" or not written:
            return reply
        text = reply.text
        for uuid in (P, F, state.nested):
            text = text.replace(uuid, uuid.upper())
        if state.other is not None:
            text = text.replace(state.nested.upper(), state.other)
        return httpx.Response(200, text=text, headers=reply.headers)

    state.hmc._request_with_uuid_path_arguments.side_effect = request
    return state


async def write_or_copy(state, operation):
    scope = {"system_name_or_uuid": S, "exclusive_writer_window": True}
    if operation == "update":
        patch = ProfilePatch(desired_memory=1024)
        return await update_partition_profile(
            state.hmc, P, "source", "e1", patch, **scope
        )
    if operation == "default":
        return await set_default_partition_profile(state.hmc, P, "source", **scope)
    return await save_current_partition_profile(
        state.hmc, P, "source", overwrite=ProfileOverwrite("e1"), **scope
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "writes"),
    [("update", ["POST"]), ("default", ["JOB"]), ("overwrite", ["PUT", "JOB"])],
)
async def test_readback_ignores_uuid_letter_case(respelled, operation, writes):
    outcome = await write_or_copy(respelled, operation)
    assert outcome.error is None and outcome.differences == ()
    assert outcome.requested_change == outcome.preservation == "verified"
    calls = [call for call in respelled.calls if call[0] != "GET"]
    assert [method for method, *_ in calls] == writes
    assert all(f"/LogicalPartition/{P}/" in path for _, path, _ in calls)
    for method, path, kwargs in calls:
        if method == "POST":
            assert path.endswith(F) and F in kwargs["content"]
        if method in {"POST", "PUT"}:
            assert respelled.nested in kwargs["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "default", "overwrite"])
@pytest.mark.parametrize("other", ["D" + MIXED[1:].upper(), MIXED.upper()[:-1], ""])
async def test_readback_reports_another_uuid(respelled, operation, other):
    respelled.other = other
    outcome = await write_or_copy(respelled, operation)
    (difference,) = outcome.differences
    assert difference.before["text"] == respelled.nested
    assert difference.after["text"] == other
    if operation == "overwrite":
        assert "recovery copy differs" in outcome.error
        assert not outcome.recovery_verified
        assert "JOB" not in [method for method, *_ in respelled.calls]
    else:
        assert outcome.requested_change == "verified"
        assert outcome.preservation == "drifted"


@pytest.mark.parametrize(
    ("atom_id", "same"), [(MIXED.upper(), True), ("b" + MIXED[1:], False)]
)
def test_saved_profile_identity_ignores_only_letter_case(atom_id, same):
    from hmcpctl.operations.lpar.profiles.core import _same_identity

    before, after = profile(), profile()
    field(before, "Metadata/Atom/AtomID").text = MIXED
    field(after, "Metadata/Atom/AtomID").text = atom_id
    left, right = (
        NativeProfile(MIXED, "source", "1", "e1", root, "", {})
        for root in (before, after)
    )
    assert _same_identity(left, right) is same


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [*INVALID_UUIDS, *NON_STRING_UUIDS])
async def test_delete_refuses_malformed_profile_before_mutation(service, invalid):
    service.hmc.list_child = AsyncMock(return_value=[{"UUID": invalid}])
    with pytest.raises((ValueError, TypeError)):
        await delete_partition_profile(
            service.hmc,
            P,
            "source",
            "e1",
            system_name_or_uuid=S,
            exclusive_writer_window=True,
        )
    assert not service.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["target", "job", "link", "refresh"])
async def test_profile_identity_on_case_variant_partition(service, monkeypatch, phase):
    monkeypatch.setitem(globals(), "P", MIXED)
    state = NativeService()
    if phase == "target":
        state.hmc.get_uom.side_effect = lambda *a: {
            "UUID": P.lower(),
            "Resource": state.parent,
        }
    if phase in ("link", "refresh"):
        state.parent["AssociatedPartitionProfile"] = {
            "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{P.upper()}/LogicalPartitionProfile/{G}"
        }
        if phase == "refresh":
            changed = deepcopy(state.parent)
            active = changed["AssociatedPartitionProfile"]
            active["href"] = active["href"].replace(P.upper(), P.lower())
            state.hmc.get_uom.side_effect = [
                {"UUID": P, "Resource": parent} for parent in (state.parent, changed)
            ]
        result = await delete_partition_profile(
            state.hmc,
            P,
            "source",
            "e1",
            system_name_or_uuid=S,
            exclusive_writer_window=True,
        )
    else:
        state.terminal_xml = fresh_xml("new").replace(
            P, P.lower() if phase == "job" else P
        )
        result = await fresh_save(state)
    assert result.requested_change == "verified"
    assert any(f"/{P}/" in path for method, path, _ in state.calls if method != "GET")


@pytest.mark.asyncio
@pytest.mark.parametrize("atom_id", [G, "invalid", MIXED.upper()])
async def test_delete_binds_root_atom_id_before_submission(service, atom_id):
    key = MIXED.lower()
    service.docs[key] = service.docs.pop(F)
    service.etags[key] = service.etags.pop(F)
    field(service.docs[key], "Metadata/Atom/AtomID").text = atom_id
    deletion = delete_partition_profile(
        service.hmc,
        P,
        "source",
        "e1",
        system_name_or_uuid=S,
        exclusive_writer_window=True,
    )
    if atom_id == MIXED.upper():
        outcome = await deletion
        assert outcome.requested_change == outcome.preservation == "verified"
        assert set(service.docs) == {G}
    else:
        with pytest.raises(ValueError, match="identity"):
            await deletion
        assert all(method == "GET" for method, *_ in service.calls)
