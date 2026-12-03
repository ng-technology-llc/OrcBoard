"""Workspace seat configuration reading."""

import os
import lead_health


def _workspace_seat(facts, wid):
    """Retrieve seat.json information for workspace wid from facts or coord_dirs (#716)."""
    if not facts:
        return None
    coord = (facts.get("lead_coord") or {}).get(wid)
    if isinstance(coord, dict) and "seat" in coord:
        return coord.get("seat")
    coord_dirs = (facts.get("coord_dirs") or {}).get(wid) or []
    newest = None
    for d in coord_dirs:
        p = os.path.join(d, "seat.json")
        try:
            st = os.stat(p)
        except OSError:
            continue
        if newest is None or st.st_mtime_ns > newest[1].st_mtime_ns:
            newest = (p, st)
    if newest is not None:
        seat, err = lead_health.read_seat(newest[0])
        return {"present": True, "error": err, **(seat or {"pane": None, "session": None})}
    return None
