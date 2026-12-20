"""OPC UA server exposing the simulated devices as a very simple tree.

    Objects/
      Unit_<unit_id>/            one object per simulated device (Modbus unit id)
        Coil_0  .. Coil_15       Boolean, read/write   (commands: PLC -> model)
        DI_0    .. DI_15         Boolean, read only    (states:   model -> PLC)
        HR_0    .. HR_15         Int32 0..65535, read/write   (holding registers)
        IR_0    .. IR_15         Int32 0..65535, read only    (input registers)

The names and the read/write rules follow the Modbus view of the device, so
the same model can be driven from a Modbus PLC *or* from an OPC UA client such
as FluidSIM: the client writes Coil_n / HR_n and reads DI_n / IR_n.

The DataBank of each device stays the single source of truth. Whatever writes
to it (Modbus client, browser through WebSocket, OPC UA client) is mirrored to
the OPC UA nodes, and OPC UA client writes are applied to the DataBank and
forwarded to the browsers, exactly like a Modbus write.

Only the first N_BITS / N_REGS addresses of each space are exposed (the full
65536-element spaces would mean a quarter of a million nodes).

Security: NoSecurity + anonymous only. FluidSIM 6 refuses the (self-signed)
certificate of the server, so a secured endpoint is of no use with it.
"""

import asyncio
import json
import logging
import threading
from typing import Callable, Dict, Optional, Tuple

from asyncua import Server, ua
from asyncua.common.callback import CallbackType

logger = logging.getLogger(__name__)

NAMESPACE_URI = "urn:plcplayground:bridge"
APPLICATION_URI = "urn:plcplayground:bridge:server"

# kind -> (node name prefix, OPC UA type, writable by OPC UA clients, WS event type)
KINDS = {
    "coils": ("Coil", ua.VariantType.Boolean, True, "setCoils"),
    "discrete_inputs": ("DI", ua.VariantType.Boolean, False, None),
    "holding_registers": ("HR", ua.VariantType.Int32, True, "setHoldingRegisters"),
    "input_registers": ("IR", ua.VariantType.Int32, False, None),
}
_GETTERS = {
    "coils": "get_coils",
    "discrete_inputs": "get_discrete_inputs",
    "holding_registers": "get_holding_registers",
    "input_registers": "get_input_registers",
}

Key = Tuple[int, str, int]  # (unit_id, kind, address)


class OpcUaBridge:
    def __init__(self, host: str = "0.0.0.0", port: int = 4840, n_bits: int = 16, n_regs: int = 16):
        self.host = host
        self.port = port
        self.n_bits = n_bits
        self.n_regs = n_regs
        # Set by app.py once the WebSocket server exists: notify(unit_id, json_str)
        self.notify_ws: Optional[Callable[[int, str], None]] = None
        self.registry = None  # set by app.py: used to look up DataBanks

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ready = threading.Event()
        self._nodes: Dict[Key, object] = {}      # Key -> asyncua Node
        self._keys: Dict[str, Key] = {}          # nodeid string -> Key
        self._cache: Dict[Key, object] = {}      # last value pushed to / received from OPC UA
        self._units = set()
        self._idx = 0
        self._server: Optional[Server] = None

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._thread_main, name="opcua", daemon=True).start()

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception:
            logger.exception("OPC UA server stopped (port %d busy?) -- Modbus/WebSocket keep running", self.port)
        finally:
            self._loop = None
            self._ready.clear()

    async def _run(self) -> None:
        server = Server()
        await server.init()
        server.set_endpoint(f"opc.tcp://{self.host}:{self.port}/plcplayground")
        server.set_server_name("PLC Playground bridge")
        await server.set_application_uri(APPLICATION_URI)
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        self._idx = await server.register_namespace(NAMESPACE_URI)
        server.subscribe_server_callback(CallbackType.PostWrite, self._on_post_write)
        self._server = server

        async with server:
            self._loop = asyncio.get_running_loop()
            logger.info("opc ua server started on opc.tcp://%s:%d/plcplayground", self.host, self.port)
            # Devices that were registered before we were up.
            if self.registry is not None:
                for device in self.registry:
                    await self._add_device(device)
            self._ready.set()
            await asyncio.Event().wait()  # run forever

    # ---- calls from the other threads (Modbus / WebSocket / registry) -----

    def device_created(self, device) -> None:
        loop = self._loop
        if loop is not None and self._ready.is_set():
            asyncio.run_coroutine_threadsafe(self._add_device(device), loop)
        # else: _run() adds every registered device once the server is up

    def bank_changed(self, unit_id: int, kind: str, address: int, values) -> None:
        loop = self._loop
        if loop is not None and self._ready.is_set():
            asyncio.run_coroutine_threadsafe(self._push(unit_id, kind, address, list(values)), loop)

    # ---- address space ---------------------------------------------------

    def _count(self, kind: str) -> int:
        return self.n_bits if KINDS[kind][1] == ua.VariantType.Boolean else self.n_regs

    @staticmethod
    def _convert(kind: str, value):
        return bool(value) if KINDS[kind][1] == ua.VariantType.Boolean else int(value)

    async def _add_device(self, device) -> None:
        unit_id = device.unit_id
        if unit_id in self._units:
            return
        self._units.add(unit_id)
        obj = await self._server.nodes.objects.add_object(
            ua.NodeId(f"u{unit_id}", self._idx), ua.QualifiedName(f"Unit_{unit_id}", self._idx)
        )
        for kind, (prefix, vtype, writable, _) in KINDS.items():
            count = self._count(kind)
            current = getattr(device.data_bank, _GETTERS[kind])(0, count) or [0] * count
            for address in range(count):
                value = self._convert(kind, current[address])
                nid = ua.NodeId(f"u{unit_id}.{prefix}{address}", self._idx)
                node = await obj.add_variable(
                    nid, ua.QualifiedName(f"{prefix}_{address}", self._idx),
                    ua.Variant(value, vtype), datatype=ua.NodeId(int(vtype)),
                )
                if writable:
                    await node.set_writable()
                key = (unit_id, kind, address)
                self._nodes[key] = node
                self._keys[nid.to_string()] = key
                self._cache[key] = value
        logger.info("opc ua: exposed Unit_%d (%d bits + %d registers per direction)", unit_id, self.n_bits, self.n_regs)

    async def _push(self, unit_id: int, kind: str, address: int, values) -> None:
        """DataBank -> OPC UA node."""
        vtype = KINDS[kind][1]
        for offset, raw in enumerate(values):
            key = (unit_id, kind, address + offset)
            node = self._nodes.get(key)
            if node is None:
                continue  # beyond the exposed range, or device not exposed yet
            value = self._convert(kind, raw)
            if self._cache.get(key) == value:
                continue
            self._cache[key] = value
            await node.write_value(ua.Variant(value, vtype))

    # ---- OPC UA client write -> DataBank (+ browsers) ------------------------

    async def _on_post_write(self, event, dispatcher=None) -> None:
        if not event.is_external:  # our own server-side writes
            return
        for wv, status in zip(event.request_params.NodesToWrite, event.response_params):
            if wv.AttributeId != ua.AttributeIds.Value or not status.is_good():
                continue
            key = self._keys.get(wv.NodeId.to_string())
            if key is None:
                continue
            try:
                self._apply_client_write(key, wv.Value.Value.Value)
            except Exception:
                logger.exception("opc ua write to %s failed", key)

    def _apply_client_write(self, key: Key, raw) -> None:
        unit_id, kind, address = key
        _, vtype, writable, ws_type = KINDS[kind]
        device = self.registry.get(unit_id) if self.registry else None
        if device is None:
            return
        if not writable:
            # Read-only space: put the real value back on the node.
            current = getattr(device.data_bank, _GETTERS[kind])(address, 1)
            self._cache.pop(key, None)
            if current:
                asyncio.ensure_future(self._push(unit_id, kind, address, current))
            return

        # What the node holds right now. The DataBank write below triggers
        # bank_changed(), which pushes the *stored* value back to the node
        # unless it is identical -- so a value that gets clamped (negative or
        # > 65535 registers) is corrected on the node automatically.
        self._cache[key] = self._convert(kind, raw)
        if vtype == ua.VariantType.Boolean:
            value = bool(raw)
        else:
            value = int(round(float(raw))) & 0xFFFF
        # Clients such as FluidSIM rewrite every output on each simulation step.
        # An unchanged value must not reach the DataBank nor the browsers,
        # otherwise every write is logged, echoed and queued for nothing.
        current = getattr(device.data_bank, _GETTERS[kind])(address, 1)
        if current and current[0] == value:
            return
        if vtype == ua.VariantType.Boolean:
            ok = device.data_bank.set_coils(address, [value])
        else:
            ok = device.data_bank.set_holding_registers(address, [value])
        if not ok:
            return
        logger.info("opc ua client wrote Unit_%d %s[%d] = %s", unit_id, kind, address, value)
        if self.notify_ws is not None:
            event = {"type": ws_type, "address": address, "value": [value]}
            self.notify_ws(unit_id, json.dumps(event))