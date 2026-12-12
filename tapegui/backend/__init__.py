from .base import (AlertSeverity, CartridgeInfo, DriveInfo, DriveState,  # noqa: F401
                   DriveStatus, TapeAlert, TapeBackend, TapeError)
from .ltfs import LtfsManager  # noqa: F401


def create_backends(config, mock: bool = False):
    """Return (TapeBackend, LtfsManager)."""
    if mock:
        from .mock import MockLtfsManager, MockTapeBackend, MockWorld
        world = MockWorld()
        return MockTapeBackend(world), MockLtfsManager(config, world)
    from .windows import WindowsTapeBackend
    return WindowsTapeBackend(), LtfsManager(config)
