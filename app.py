#!/usr/bin/env python3
"""Entry point: starts the Modbus TCP server and the WebSocket bridge.

A single Modbus TCP endpoint hosts any number of independent simulated
devices, each addressed by its own Modbus unit id. Devices are created
lazily by the WebSocket side the first time a browser connects for a given
unit_id (see devices.py / ws_server.py) -- there's no fixed list to edit.
"""

import argparse
import logging

from pyModbusTCP.server import ModbusServer

from devices import DeviceRegistry
from opcua_server import OpcUaBridge
from ws_data_handler import WsDataHandler

MODBUS_HOST = "0.0.0.0"
MODBUS_PORT = 8502
WS_HOST = "0.0.0.0"
WS_PORT = 8765
OPC_HOST = "0.0.0.0"
OPC_PORT = 4860

logger = logging.getLogger(__name__)


def setup_logging(verbose: bool) -> None:
    """One line per request is far too much on a Windows console: printing
    becomes the bottleneck and requests pile up. Detailed logs only with
    --verbose."""
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING)
    logger.setLevel(logging.INFO)  # keep the start-up messages
    logging.getLogger("opcua_server").setLevel(logging.INFO if verbose else logging.WARNING)
    if verbose:
        logging.getLogger("pyModbusTCP.server").setLevel(logging.DEBUG)


def main() -> None:
    parser = argparse.ArgumentParser(description="PLC Playground bridge (Modbus TCP + WebSocket + OPC UA)")
    parser.add_argument("--opc-port", type=int, default=OPC_PORT, help=f"OPC UA TCP port (default {OPC_PORT})")
    parser.add_argument("--no-opc", action="store_true", help="do not start the OPC UA server")
    parser.add_argument("--verbose", action="store_true", help="log every Modbus, WebSocket and OPC UA request")
    args = parser.parse_args()
    setup_logging(args.verbose)

    opc = None if args.no_opc else OpcUaBridge(host=OPC_HOST, port=args.opc_port)
    registry = DeviceRegistry(
        on_bank_change=opc.bank_changed if opc else None,
        on_device_created=opc.device_created if opc else None,
    )
    data_handler = WsDataHandler(registry, ws_host=WS_HOST, ws_port=WS_PORT)
    if opc:
        opc.registry = registry
        opc.notify_ws = data_handler.ws_server.notify_clients
        opc.start()
    modbus_server = ModbusServer(
        host=MODBUS_HOST, port=MODBUS_PORT, data_hdl=data_handler, no_block=True
    )

    modbus_server.start()
    logger.info("modbus server started on %s:%d", MODBUS_HOST, MODBUS_PORT)
    logger.info("waiting for browser clients to connect and register devices...")

    try:
        # Blocks the main thread until interrupted (Ctrl+C).
        data_handler.ws_server.start()
    except KeyboardInterrupt:
        logger.info("shutting down")
    finally:
        modbus_server.stop()


if __name__ == "__main__":
    main()