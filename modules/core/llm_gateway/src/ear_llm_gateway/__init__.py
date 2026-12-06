"""⑦: caller-authenticated model access; model adapters are deployment capabilities."""

from typing import TYPE_CHECKING

from ear_llm_gateway.client import GatewayClient
from ear_llm_gateway.models import CallRequest, Provider, ProviderFailure, ProviderResult
from ear_llm_gateway.service import Gateway

if TYPE_CHECKING:
    from ear_llm_gateway.http import create_app


def __getattr__(name: str):
    # A profile validator needs no FastAPI server. Keep service/client types
    # bound at package initialization, independently of caller-supplied factories.
    if name != "create_app":
        raise AttributeError(name)
    from ear_llm_gateway.http import create_app

    globals()[name] = create_app
    return create_app


def __dir__():
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "CallRequest",
    "Gateway",
    "GatewayClient",
    "Provider",
    "ProviderFailure",
    "ProviderResult",
    "create_app",
]
