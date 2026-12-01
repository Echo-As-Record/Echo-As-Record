"""The connection surface for trusted, independently run Ear modules."""

from ear_module_sdk.context import ModuleContext
from ear_module_sdk.materials import MaterialConsumer, MaterialSender

API_VERSION = 1

__all__ = ["API_VERSION", "MaterialConsumer", "MaterialSender", "ModuleContext"]
