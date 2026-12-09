"""Tests for presentation-neutral user profile operations."""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest

from hmcpctl.documents.access import UserProfileFields
from hmcpctl.errors import HMCError
from hmcpctl.operations.users.core import (
    CreateUserRequest,
    ModifyUserPatch,
    create_user,
    modify_user,
)


@pytest.mark.asyncio
async def test_create_user_builds_document_from_typed_request() -> None:
    hmc = AsyncMock()
    hmc.create_hmc_user.return_value = {"Resource": {"UserID": "alice"}}
    request = CreateUserRequest(
        user_id="alice",
        fields=UserProfileFields(
            password="secret",  # pragma: allowlist secret -- synthetic fixture
            authentication_type="Local",
            description="operator",
        ),
    )

    result = await create_user(hmc, "console-1", request)

    document = hmc.create_hmc_user.await_args.args[1]
    assert '<UserID ksv="V1_17_0" kb="COR" kxe="false">alice</UserID>' in document
    assert (
        '<UserDescription ksv="V1_17_0" kb="CUD" kxe="false">operator</UserDescription>'
        in document
    )
    assert result == {"Resource": {"UserID": "alice"}}


@pytest.mark.asyncio
async def test_create_user_without_a_description_sends_the_hmcs_default() -> None:
    """V10R3 refused a create without UserDescription: REST0344, "UserDescription
    is missing or invalid" (#1414). mkhmcusr's default is "HMC User"."""
    hmc = AsyncMock()
    request = CreateUserRequest(
        user_id="alice",
        fields=UserProfileFields(
            password="",
            authentication_type="Kerberos",
            remote_user_id="primary/instance@EXAMPLE.TEST",
        ),
    )

    await create_user(hmc, "console-1", request)

    document = hmc.create_hmc_user.await_args.args[1]
    assert (
        '<UserDescription ksv="V1_17_0" kb="CUD" kxe="false">HMC User</UserDescription>'
        in document
    )


@pytest.mark.asyncio
async def test_modify_user_without_a_description_leaves_it_unchanged() -> None:
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = {
        "Resource": {"UserID": "alice", "AuthenticationType": "local"}
    }

    await modify_user(
        hmc, "console-1", "profile-1", ModifyUserPatch(verify_session_timeout=0)
    )

    assert "UserDescription" not in hmc.modify_hmc_user.await_args.args[2]


_PROFILE = {
    "UUID": "profile-1",
    "Resource": {"UserID": "alice", "AuthenticationType": "local"},
}


@pytest.mark.asyncio
async def test_create_user_sends_verify_session_timeout_as_minutes() -> None:
    hmc = AsyncMock()
    request = CreateUserRequest(
        user_id="alice",
        fields=UserProfileFields(
            password="secret",  # pragma: allowlist secret -- synthetic fixture
            authentication_type="Local",
            verify_session_timeout=15,
        ),
    )

    await create_user(hmc, "console-1", request)

    document = hmc.create_hmc_user.await_args.args[1]
    assert (
        '<VerifySessionTimeout ksv="V1_17_0" kb="CUD" kxe="false">15'
        "</VerifySessionTimeout>" in document
    )


@pytest.mark.asyncio
async def test_modify_user_sends_the_profiles_read_only_user_id() -> None:
    """V10R3 refused a modify without UserID: REST0344, "UserID is missing or
    invalid" (#1381). The tool takes no user_id, so it is read from the profile."""
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = {
        "UUID": "profile-1",
        "Resource": {
            "UserID": {"@attrs": {"kb": "COR"}, "text": "alice"},
            "AuthenticationType": {"@attrs": {"kb": "CUD"}, "text": "ldap"},
        },
    }

    await modify_user(
        hmc, "console-1", "profile-1", ModifyUserPatch(verify_session_timeout=0)
    )

    hmc.get_hmc_user.assert_awaited_once_with("console-1", "profile-1")
    document = hmc.modify_hmc_user.await_args.args[2]
    assert '<UserID ksv="V1_17_0" kb="COR" kxe="false">alice</UserID>' in document
    assert (
        '<AuthenticationType ksv="V1_17_0" kb="CUD" kxe="false">ldap'
        "</AuthenticationType>" in document
    )
    assert (
        '<VerifySessionTimeout ksv="V1_17_0" kb="CUD" kxe="false">0'
        "</VerifySessionTimeout>" in document
    )


@pytest.mark.asyncio
async def test_modify_user_without_a_password_sends_the_empty_password_element():
    """V10R3 refuses a modify body without UserProfilePassword (REST0344, #1409)."""
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = _PROFILE

    await modify_user(hmc, "console-1", "profile-1", ModifyUserPatch(description="d"))

    document = hmc.modify_hmc_user.await_args.args[2]
    assert '<UserProfilePassword ksv="V1_17_0" kb="CUD" kxe="false"/>' in document


@pytest.mark.asyncio
async def test_modify_user_sends_a_supplied_password() -> None:
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = _PROFILE

    await modify_user(
        hmc,
        "console-1",
        "profile-1",
        ModifyUserPatch(password="n3w"),  # pragma: allowlist secret -- synthetic
    )

    document = hmc.modify_hmc_user.await_args.args[2]
    assert (
        '<UserProfilePassword ksv="V1_17_0" kb="CUD" kxe="false">n3w'
        "</UserProfilePassword>" in document
    )
    assert document.count("UserProfilePassword") == 2


@pytest.mark.asyncio
async def test_modify_user_sends_a_supplied_authentication_type_over_the_profiles():
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = _PROFILE

    await modify_user(
        hmc, "console-1", "profile-1", ModifyUserPatch(authentication_type="Kerberos")
    )

    document = hmc.modify_hmc_user.await_args.args[2]
    assert ">kerberos</AuthenticationType>" in document
    assert ">local</AuthenticationType>" not in document


@pytest.mark.asyncio
async def test_modify_user_sends_remote_user_id_before_the_task_role():
    """A modify builds the create's document, so it carries the schema position
    a V10R3 create needed for RemoteUserID (REST0001 when sent last, #1414)."""
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = _PROFILE

    await modify_user(
        hmc,
        "console-1",
        "profile-1",
        ModifyUserPatch(
            authentication_type="Kerberos",
            associated_task_role="hmcviewer",
            remote_user_id="primary/instance@EXAMPLE.TEST",
            allow_ssh_remote_access=False,
        ),
    )

    document = hmc.modify_hmc_user.await_args.args[2]
    order = [
        document.index(f"<{name} ")
        for name in (
            "AuthenticationType",
            "UserProfilePassword",
            "RemoteUserID",
            "AssociatedTaskRole",
            "AllowSSHRemoteAccess",
        )
    ]
    assert order == sorted(order)


@pytest.mark.asyncio
async def test_modify_user_needs_no_profile_authentication_type_when_supplied():
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = {"Resource": {"UserID": "alice"}}

    await modify_user(
        hmc, "console-1", "profile-1", ModifyUserPatch(authentication_type="Local")
    )

    assert ">local</AuthenticationType>" in hmc.modify_hmc_user.await_args.args[2]


@pytest.mark.asyncio
async def test_modify_user_resends_an_upper_case_profile_authentication_type():
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = {
        "Resource": {"UserID": "alice", "AuthenticationType": "LDAP"}
    }

    await modify_user(hmc, "console-1", "profile-1", ModifyUserPatch())

    assert ">ldap</AuthenticationType>" in hmc.modify_hmc_user.await_args.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "message"),
    [
        (None, "returned no UserID"),
        (
            {"UUID": "profile-1", "Resource": {"AuthenticationType": "local"}},
            "returned no UserID",
        ),
        (
            {"Resource": {"UserID": "", "AuthenticationType": "local"}},
            "returned no UserID",
        ),
        ({"Resource": {"UserID": "alice"}}, "returned no AuthenticationType"),
        (
            {"Resource": {"UserID": "alice", "AuthenticationType": "radius"}},
            "AuthenticationType 'radius'.*cannot resend",
        ),
    ],
    ids=[
        "profile-missing",
        "user-id-missing",
        "user-id-empty",
        "authentication-type-missing",
        "authentication-type-unknown",
    ],
)
async def test_modify_user_refuses_before_posting_without_required_fields(
    profile: object, message: str
) -> None:
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = profile

    with pytest.raises(HMCError, match=f"profile-1.*{message}"):
        await modify_user(hmc, "console-1", "profile-1", ModifyUserPatch())

    hmc.modify_hmc_user.assert_not_awaited()


@pytest.mark.parametrize("value", [True, False, -1])
@pytest.mark.parametrize(
    "build",
    [
        lambda value: CreateUserRequest(
            user_id="alice",
            fields=UserProfileFields(
                password="secret",  # pragma: allowlist secret -- synthetic fixture
                authentication_type="Local",
                verify_session_timeout=value,
            ),
        ),
        lambda value: ModifyUserPatch(verify_session_timeout=value),
    ],
    ids=["create", "modify"],
)
def test_verify_session_timeout_must_be_non_negative_minutes(
    build: Callable[[object], object], value: object
) -> None:
    with pytest.raises(ValueError, match="verify_session_timeout .*minutes"):
        build(value)


@pytest.mark.asyncio
async def test_modify_user_preserves_explicit_clear_values() -> None:
    hmc = AsyncMock()
    hmc.get_hmc_user.return_value = _PROFILE
    hmc.modify_hmc_user.return_value = None
    patch = ModifyUserPatch(
        description="",
        associated_resource_roles=[],
        allow_ssh_remote_access=False,
    )

    result = await modify_user(hmc, "console-1", "profile-1", patch)

    document = hmc.modify_hmc_user.await_args.args[2]
    assert (
        '<UserDescription ksv="V1_17_0" kb="CUD" kxe="false"></UserDescription>'
        in document
    )
    assert '<AssociatedResourceRoles ksv="V1_17_0" kb="CUD" kxe="false"/>' in document
    assert (
        '<AllowSSHRemoteAccess ksv="V1_17_0" kb="CUD" kxe="false">false</AllowSSHRemoteAccess>'
        in document
    )
    assert result is None


@pytest.mark.parametrize(
    "fields",
    [
        UserProfileFields(authentication_type="Local"),
        UserProfileFields(password="x"),  # pragma: allowlist secret -- synthetic
    ],
    ids=["no-password", "no-authentication-type"],
)
def test_create_user_request_requires_password_and_authentication_type(
    fields: UserProfileFields,
) -> None:
    with pytest.raises(ValueError, match="password and an authentication_type"):
        CreateUserRequest(user_id="alice", fields=fields)
