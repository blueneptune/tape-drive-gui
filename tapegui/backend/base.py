"""Backend-neutral data model and the drive interface the UI talks to.

Everything the GUI knows about the tape drive goes through `TapeBackend`.
Keeping this boundary small and data-only (plain dataclasses, no Qt) is what
makes it practical to swap the Python implementation for a Rust one later
(e.g. via PyO3, or a small JSON-over-stdio helper process).
"""
from __future__ import annotations

import abc
import enum
from dataclasses import dataclass, field


class DriveState(enum.Enum):
    READY = "Ready"
    NO_MEDIA = "No tape loaded"
    NOT_READY = "Not ready"
    BUSY = "Busy"
    IN_USE = "In use by another program (LTFS?)"
    NOT_FOUND = "Drive not found"
    ACCESS_DENIED = "Access denied (run as Administrator)"
    ERROR = "Error"


class AlertSeverity(enum.Enum):
    INFO = "Info"
    WARNING = "Warning"
    CRITICAL = "Critical"


@dataclass
class TapeAlert:
    flag: int
    name: str
    severity: AlertSeverity


@dataclass
class DriveInfo:
    vendor: str = ""
    product: str = ""
    firmware: str = ""
    serial: str = ""


@dataclass
class CartridgeInfo:
    """Mostly read from the cartridge memory chip (MAM)."""
    serial: str = ""
    barcode: str = ""
    manufacturer: str = ""
    manufacture_date: str = ""
    medium_type: str = ""          # Data / Cleaning / WORM
    user_label: str = ""
    application: str = ""          # e.g. "IBM LTFS 2.4"
    load_count: int | None = None
    write_protected: bool | None = None
    partitions: int | None = None
    # Capacities in MiB, per partition (LTFS uses 2 partitions: index + data)
    capacity_mib: list[int] = field(default_factory=list)
    remaining_mib: list[int] = field(default_factory=list)
    lifetime_written_mib: int | None = None
    lifetime_read_mib: int | None = None

    @property
    def total_capacity_mib(self) -> int:
        return sum(self.capacity_mib)

    @property
    def total_remaining_mib(self) -> int:
        return sum(self.remaining_mib)


@dataclass
class DriveStatus:
    device: str
    state: DriveState
    message: str = ""
    drive: DriveInfo | None = None
    cartridge: CartridgeInfo | None = None
    alerts: list[TapeAlert] = field(default_factory=list)
    position_block: int | None = None


class TapeError(Exception):
    """Raised by backends for any drive operation failure."""


class TapeBackend(abc.ABC):
    """Raw drive control. Implementations must be safe to call from a worker
    thread; the UI never calls these on the GUI thread."""

    @abc.abstractmethod
    def list_devices(self) -> list[str]:
        """Device paths that look like tape drives, e.g. [r'\\\\.\\Tape0']."""

    @abc.abstractmethod
    def status(self, device: str) -> DriveStatus:
        """Full status snapshot. Must not raise for 'normal' conditions such as
        no tape or drive held by LTFS: those are reported via DriveState."""

    @abc.abstractmethod
    def load(self, device: str) -> None: ...

    @abc.abstractmethod
    def eject(self, device: str) -> None: ...

    @abc.abstractmethod
    def rewind(self, device: str) -> None: ...

    @abc.abstractmethod
    def erase(self, device: str, long: bool = False) -> None:
        """Short erase writes EOD at BOT (seconds). Long erase overwrites the
        whole tape (LTO-6: several hours)."""
