"""Read-only client support entry points and their compatible admission rules."""

import re

DIAGNOSTICS = "/v1/client-support/diagnostics"
RECORDING_RECEIPTS = "/v1/client-support/recording-receipts"
LOCATION_RECEIPTS = "/v1/client-support/location-receipts"

_RECEIPT = re.compile(
    r"(?P<base>/v1/client-support/(?:recording|location)-receipts)(?P<tail>/[^/]+)?"
)
_LEGACY = {RECORDING_RECEIPTS: "/v1/recording-uploads", LOCATION_RECEIPTS: "/v1/location-uploads"}


def admission_path(method: str, path: str) -> str:
    """Select the same account, Host and Origin rules as the legacy GET routes."""
    if method != "GET":
        return path
    if path == DIAGNOSTICS:
        return "/health/ready"
    receipt = _RECEIPT.fullmatch(path)
    if receipt is not None:
        return _LEGACY[receipt["base"]] + (receipt["tail"] or "")
    return path
