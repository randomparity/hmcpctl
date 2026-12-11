"""Warning filters the hmcpctl process owner installs for third-party imports (ADR 0453).

Library import never calls this module: a filter is process-global state, and library
consumers keep control of their own (ADR 0106).
"""

import warnings


def silence_dependency_import_warnings() -> None:
    """Ignore asyncssh's DSA deprecation warnings raised by cryptography 51 at import.

    The category is ``UserWarning`` because ``CryptographyDeprecationWarning`` subclasses
    it and cryptography is not a direct dependency this package may import. The message
    and emitting-module patterns keep every other warning visible, including other
    cryptography deprecations.
    """
    warnings.filterwarnings(
        "ignore",
        message=r"DSA is deprecated",
        category=UserWarning,
        module=r"asyncssh\.crypto\.",
    )
