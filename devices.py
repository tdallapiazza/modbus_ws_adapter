"""Registry of simulated hardware models, keyed by Modbus unit id.

Unlike a static config, devices are NOT declared up front. A device (its
DataBank + identity) is created lazily, the first time a browser opens a
WebSocket connection for a given unit_id (see WsServer.handler). The Modbus
side only ever *reads* the registry -- it never creates a device on its
own, since a PLC polling a unit_id nobody has simulated yet should get a
proper Modbus error, not a freshly-spun-up empty device.

Note: this registry never evicts devices, so it grows for as long as the
process runs / for every distinct unit_id ever used. That's fine for a
small, trusted set of simulated models; if unit_ids are numerous or
short-lived in your deployment, add eviction (e.g. drop a device when its
last WebSocket client disconnects) or a max-devices guard.
"""

import logging
import threading
from functools import partial
from typing import Callable, Dict, NamedTuple, Optional

from pyModbusTCP.server import DataBank

logger = logging.getLogger(__name__)

MIN_UNIT_ID = 0
MAX_UNIT_ID = 255


class NotifyingDataBank(DataBank):
    """DataBank that reports every successful write through ``on_change``.

    ``on_change(kind, address, values)`` is called after each set_* call, from
    whichever thread did the write (Modbus server thread, WebSocket client
    thread or the OPC UA thread). ``kind`` is one of "coils",
    "discrete_inputs", "holding_registers", "input_registers".
    """

    def __init__(self, on_change: Optional[Callable] = None):
        super().__init__()
        self._on_change = on_change

    def _emit(self, kind, address, values):
        if self._on_change is not None:
            try:
                self._on_change(kind, address, values)
            except Exception:
                logger.exception("on_change listener failed (kind=%s address=%s)", kind, address)

    def set_coils(self, address, bit_list, srv_info=None):
        ok = super().set_coils(address, bit_list, srv_info)
        if ok:
            self._emit("coils", address, [bool(b) for b in bit_list])
        return ok

    def set_discrete_inputs(self, address, bit_list):
        ok = super().set_discrete_inputs(address, bit_list)
        if ok:
            self._emit("discrete_inputs", address, [bool(b) for b in bit_list])
        return ok

    def set_holding_registers(self, address, word_list, srv_info=None):
        ok = super().set_holding_registers(address, word_list, srv_info)
        if ok:
            self._emit("holding_registers", address, [int(w) for w in word_list])
        return ok

    def set_input_registers(self, address, word_list):
        ok = super().set_input_registers(address, word_list)
        if ok:
            self._emit("input_registers", address, [int(w) for w in word_list])
        return ok


class Device(NamedTuple):
    unit_id: int
    name: str
    data_bank: DataBank


class DeviceRegistry:
    """Holds one isolated DataBank per unit id, created on demand."""

    def __init__(
        self,
        on_bank_change: Optional[Callable] = None,
        on_device_created: Optional[Callable] = None,
    ):
        """``on_bank_change(unit_id, kind, address, values)`` is called after
        every write to any device's DataBank; ``on_device_created(device)``
        once, right after a new device has been registered."""
        self._devices: Dict[int, Device] = {}
        self._lock = threading.Lock()
        self._on_bank_change = on_bank_change
        self._on_device_created = on_device_created

    def get(self, unit_id: int) -> Optional[Device]:
        """Read-only lookup used by the Modbus side. Never creates a device."""
        with self._lock:
            return self._devices.get(unit_id)

    def get_or_create(self, unit_id: int, name: Optional[str] = None) -> Device:
        """Used by the WebSocket side: lazily creates a Device (and its
        DataBank) the first time a browser connects for this unit_id.
        Returns the existing device if one is already registered.
        """
        if not (MIN_UNIT_ID <= unit_id <= MAX_UNIT_ID):
            raise ValueError(f"unit_id must be between {MIN_UNIT_ID} and {MAX_UNIT_ID}")

        created = False
        with self._lock:
            device = self._devices.get(unit_id)
            if device is None:
                listener = (
                    partial(self._on_bank_change, unit_id) if self._on_bank_change else None
                )
                device = Device(
                    unit_id=unit_id,
                    name=name or f"model-{unit_id}",
                    data_bank=NotifyingDataBank(on_change=listener),
                )
                self._devices[unit_id] = device
                created = True
                logger.info("created simulated device unit_id=%d name=%r", unit_id, device.name)
        # Outside the lock: the callback may take its time or call back into us.
        if created and self._on_device_created is not None:
            try:
                self._on_device_created(device)
            except Exception:
                logger.exception("on_device_created callback failed")
        return device

    def __iter__(self):
        with self._lock:
            return iter(list(self._devices.values()))