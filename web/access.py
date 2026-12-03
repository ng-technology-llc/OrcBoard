"""HTTP host, port and remote access validation."""

import ipaddress
import json
import os
from pathlib import Path

import readonly

HOST = "127.0.0.1"
PORT = int(os.environ.get("ORCBOARD_PORT", "7788"))

# The devices allowed to read the board through `tailscale serve` (#665); see docs/remote-access.md. Read on each
# request, so editing it takes effect at once. Missing, empty or unreadable = no remote request is served.
REMOTE_CONFIG = Path(os.environ.get("ORCBOARD_REMOTE_CONFIG", "~/.config/orcboard/remote.json")).expanduser()

# Any of these marks a request as proxied (`tailscale serve` adds X-Forwarded-* and Tailscale-*). A request from a
# local process carries none of them, so this Mac talking to itself is served exactly as before.
FORWARD_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-real-ip", "forwarded")


def _allowed_hosts():
    """Host and Origin values (lowercase host:port) this board answers to.

    Only loopback names by default, so a web page that rebinds its DNS name to 127.0.0.1
    still sends a foreign Host and is refused. ORCBOARD_ALLOWED_HOSTS adds more names.
    """
    names = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
    if not readonly.ENABLED:
        extra = os.environ.get("ORCBOARD_ALLOWED_HOSTS", "")
        names.update(part.strip().lower() for part in extra.split(",") if part.strip())
    return names


def _remote_config():
    """({tailnet address: device name}, {host names}) from REMOTE_CONFIG; empty when it is missing or unreadable."""
    try:
        raw = json.loads(REMOTE_CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, set()
    if not isinstance(raw, dict):
        return {}, set()
    devices = {}
    for item in raw.get("devices") if isinstance(raw.get("devices"), list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("address"), str):
            continue
        try:
            address = ipaddress.ip_address(item["address"].strip())
        except ValueError:
            continue
        devices.setdefault(address, item["name"].strip() or str(address))
    hosts = raw.get("hosts") if isinstance(raw.get("hosts"), list) else []
    return devices, {h.strip().lower() for h in hosts if isinstance(h, str) and h.strip()}


def _forwarded(headers):
    return any(name.lower() in FORWARD_HEADERS or name.lower().startswith("tailscale-") for name in headers.keys())


def remote_device(headers):
    """The listed device a proxied request comes from, as (name, allowed hosts); None when it is not allowed.

    `tailscale serve` replaces X-Forwarded-For with the one tailnet address the connection came from, so exactly one
    value that is a plain address is required: a list, a port, a name or a second header line is refused. The Host
    must be one of the listed names (or ORCBOARD_ALLOWED_HOSTS); the loopback names do not count for a remote request.
    """
    values = headers.get_all("X-Forwarded-For") or []
    if len(values) != 1:
        return None
    try:
        address = ipaddress.ip_address(values[0].strip())
    except ValueError:
        return None
    devices, hosts = _remote_config()
    name = devices.get(address)
    if name is None:
        return None
    hosts |= _allowed_hosts() - {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
    if (headers.get("Host") or "").strip().lower() not in hosts:
        return None
    return name, hosts

_exported = (HOST, PORT, REMOTE_CONFIG, FORWARD_HEADERS, _allowed_hosts, _remote_config, _forwarded, remote_device)
