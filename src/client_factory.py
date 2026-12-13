"""Build the Service Layer client for the configured mode (live or simulated)."""
from __future__ import annotations

from pathlib import Path

from src.config import Settings
from src.service_layer import ServiceLayerClient


def build_client(settings: Settings, password: str, root: str | Path) -> ServiceLayerClient:
    """Live: the real Service Layer. Simulated: the same client over the
    in-process simulator transport (no network)."""
    if settings.mode == "simulated":
        from src.simulator import SimulatedServiceLayer

        data_dir = Path(settings.sample_data_dir)
        if not data_dir.is_absolute():
            data_dir = Path(root) / data_dir
        return ServiceLayerClient(settings.base_url, settings.company_db, settings.username,
                                  password, timeout=settings.timeout,
                                  transport=SimulatedServiceLayer(data_dir))
    return ServiceLayerClient(settings.base_url, settings.company_db, settings.username,
                              password, verify=settings.verify, timeout=settings.timeout)
