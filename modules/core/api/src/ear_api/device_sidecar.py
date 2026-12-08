"""Compatibility entry point; the actual process and lifecycle belong to the device module."""

from ear_device_exchange.worker import WorkerConfig as SidecarConfig
from ear_device_exchange.worker import main, run

__all__ = ["SidecarConfig", "main", "run"]

if __name__ == "__main__":
    main()
