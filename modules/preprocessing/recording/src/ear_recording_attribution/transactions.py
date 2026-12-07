"""Recognize only deterministic collisions local to this writer."""

from ear_storage_client import Context
from ear_storage_client.worker_transactions import CommitJournal as CommitJournal
from ear_storage_client.worker_transactions import Transactions as StorageTransactions

from ear_recording_attribution.state import STATE_ID, derived_id


class Transactions(StorageTransactions):
    def retry_collision(self, conflict, context: Context) -> bool:
        return conflict.reason == "id_exists" and (
            (conflict.data_type == "recording_attribution_state" and conflict.id == STATE_ID)
            or (
                conflict.data_type == "recording_attribution_feedback_result"
                and context.depth == 0
                and context.root_feedback_id != "system"
                and conflict.id == derived_id("feedback_result:v1", context.root_feedback_id)
            )
        )
