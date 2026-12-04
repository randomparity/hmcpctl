"""Admit packet procedure credentials independently of the shared live environment."""

from hmcpctl.config import ConfigDocument, HMCConfig, _load_profile_from_document

from .config import LiveInputError, _profile_document


def load_profile_document() -> ConfigDocument:
    """Require a present, trusted platform TOML file before packet authentication."""
    document = _profile_document()
    if document.path is None:
        raise LiveInputError(
            "Create the operator-owned live TOML profile before running this packet."
        )
    return document


def load_profile(
    profile: str | None = None, *, document: ConfigDocument | None = None
) -> HMCConfig:
    """Resolve process exports and named passwords against the single admitted document."""
    if document is None:
        document = load_profile_document()
    try:
        return _load_profile_from_document(document.data, document.path, profile)
    except ValueError:
        pass
    # Parser/validation exceptions can retain input values, including private fields.
    raise LiveInputError(
        "Check the selected live TOML profile, its fields and its named password export."
    )
