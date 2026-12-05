"""How a pane or workspace on a remote Herdr machine is written (#2612): `<machine label>/<remote id>`.

The one place this spelling is defined. orc/base/_herdr.py, act/ and domain/ all import it from here, so a remote id is
built, split and recognised the same way everywhere, e.g. `host-a/w1:p2` or `host-b/w3`."""

import re

REMOTE_PANE_ID = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9]+:[A-Za-z0-9]+|t[a-z]*[0-9][0-9a-z]*)$")
_REMOTE_ID = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9:]+)$")


def remote_id(machine, local_id):
    """The id of a pane or workspace on `machine`, given its id on that machine."""
    return f"{machine}/{local_id}"


def split_remote(value):
    """(machine label, id on that machine) for a remote id; (None, value) for a local one."""
    match = _REMOTE_ID.match(value or "")
    if not match:
        return None, value
    return match.group(1), match.group(2)


def is_remote(value):
    """Whether value names a pane or workspace on a remote machine."""
    return split_remote(value)[0] is not None
