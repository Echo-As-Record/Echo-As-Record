"""The connection surface for trusted, independently run Ear modules."""

from ear_module_sdk.context import ModuleContext
from ear_module_sdk.interactions import (
    InteractionCapacity,
    InteractionConflict,
    InteractionNotFound,
    InteractionUnavailable,
    ModuleInteractions,
)
from ear_module_sdk.materials import MaterialConsumer, MaterialSender
from ear_module_sdk.task_settings import TaskSettings
from ear_module_sdk.tasks import ModuleTaskClient, ModuleTaskCompletionUnknown, ModuleTaskError

API_VERSION = 1

__all__ = [
    "API_VERSION",
    "InteractionCapacity",
    "InteractionConflict",
    "InteractionNotFound",
    "InteractionUnavailable",
    "MaterialConsumer",
    "MaterialSender",
    "ModuleContext",
    "ModuleInteractions",
    "ModuleTaskClient",
    "ModuleTaskCompletionUnknown",
    "ModuleTaskError",
    "TaskSettings",
]
