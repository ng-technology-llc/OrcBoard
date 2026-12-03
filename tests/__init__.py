"""Test package setup."""

import ipaddress
import sys

from . import _isolation as _isolation  # noqa: F401
from . import _real_model_guard as _real_model_guard  # noqa: F401
from . import _real_state_guard as _real_state_guard  # noqa: F401

# The live board's port. Tests reach a board only through a copy they start themselves, on another port.
BOARD_PORT = 7788


def _is_loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host)
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False  # a host name other than localhost: outside loopback
    return address.is_loopback or address.is_unspecified


def _network_guard(event, args):
    """Network guard (#1866, P1 二·3): every socket connect goes through the "socket.connect" audit event, raised
    before the system call (socket.connect, connect_ex, create_connection, urllib, http.client, asyncio). Port 7788
    and any address outside loopback are stopped; every other loopback port (a server.py copy or a server the test
    starts) stays open. The hit is recorded, so swallowing the error still fails the run."""
    if event != "socket.connect":
        return
    address = args[1]
    if not isinstance(address, tuple) or len(address) < 2:
        return  # AF_UNIX paths and the like are not network connections
    host, port = address[0], address[1]
    shown = f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"
    if port == BOARD_PORT:
        raise _isolation.guard_hit(f"测试连了线上看板的端口：{shown}")
    if not _is_loopback(host):
        raise _isolation.guard_hit(f"测试连了回环以外的地址：{shown}")


_real_model_guard.install()
_real_state_guard.install()
if not globals().get("_network_guard_added"):
    sys.addaudithook(_network_guard)
    _network_guard_added = True
