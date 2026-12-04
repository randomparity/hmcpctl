"""Complete synthetic credentials for offline runner scenarios."""

from hmcpctl.config import HMCConfig


def offline_hmc_config(**fields) -> HMCConfig:
    return HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "operator",
            "password": "fixture",  # pragma: allowlist secret - inert test input
        }
        | fields
    )
