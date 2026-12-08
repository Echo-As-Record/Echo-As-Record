"""Non-terminal handoff while waiting for a verified per-account service drain."""


class PurgeInProgress(Exception):
    """Release shared scheduling capacity; retry only the same persisted operation."""
