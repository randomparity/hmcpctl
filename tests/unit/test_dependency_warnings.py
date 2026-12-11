"""The process owner's dependency warning filter is exact (ADR 0453)."""

import warnings

import pytest
from cryptography.utils import CryptographyDeprecationWarning

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

DSA_MESSAGE = (
    "DSA is deprecated and support will be removed in a future release. "
    "Use a more modern signature algorithm."
)


def _emit(message: str, module: str) -> list[warnings.WarningMessage]:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        silence_dependency_import_warnings()
        warnings.warn_explicit(
            message,
            CryptographyDeprecationWarning,
            filename="emitter.py",
            lineno=1,
            module=module,
        )
    return caught


@pytest.mark.parametrize("module", ["asyncssh.crypto.misc", "asyncssh.crypto.dsa"])
def test_asyncssh_dsa_deprecation_is_ignored(module: str) -> None:
    assert _emit(DSA_MESSAGE, module) == []


@pytest.mark.parametrize(
    ("message", "module"),
    [
        ("Blowfish has been deprecated", "asyncssh.crypto.cipher"),
        (DSA_MESSAGE, "asyncssh.public_key"),
        (DSA_MESSAGE, "consumer.module"),
    ],
)
def test_other_cryptography_deprecations_stay_visible(
    message: str, module: str
) -> None:
    caught = _emit(message, module)

    assert [str(item.message) for item in caught] == [message]
    assert caught[0].category is CryptographyDeprecationWarning


def test_installation_leaves_filters_untouched_until_called() -> None:
    with warnings.catch_warnings():
        before = list(warnings.filters)
        import hmcpctl._dependency_warnings  # noqa: F401

        assert warnings.filters == before
