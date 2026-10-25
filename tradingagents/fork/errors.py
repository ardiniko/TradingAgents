"""Typed fork errors.

Provider errors carry a return code and a fixed category only. They never
embed raw CLI stdout/stderr, which can hold account text (MISTAKES #19).
"""


class ProviderError(Exception):
    """A provider call failed. ``category`` is a fixed token, ``returncode`` the CLI exit code."""

    default_category = "error"

    def __init__(self, category: str | None = None, returncode: int | None = None):
        self.category = category or self.default_category
        self.returncode = returncode
        super().__init__(f"{self.category} (rc={returncode})")


class ProviderRateLimited(ProviderError):
    default_category = "rate_limited"


class ProviderAuthError(ProviderError):
    default_category = "auth"


class RoleCapabilityError(ValueError):
    """A role is mapped to a provider that cannot do what the role needs (e.g. tools)."""
