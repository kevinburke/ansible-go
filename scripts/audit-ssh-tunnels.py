#!/usr/bin/env python3
"""Read-only Linux audit of fastagent SSH forwarders.

The same pathname can name many kernel sockets after repeated unlinks. A
socket diagnostic query maps each kernel listener to its filesystem inode,
identifying the one still reachable at the pathname. A reachable listener
is then probed end to end with one Hello, because a forwarder whose remote
daemon socket is gone still accepts local connections and resets them.
This is a snapshot for review, not authorization to signal any process.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/module_utils"))
import ssh_forwarders  # noqa: E402


def audit(proc: Path = Path("/proc")) -> list[dict]:
    uid = os.getuid()
    rows = ssh_forwarders.scan(lambda argv: ssh_forwarders.forwarding_path(argv, uid), proc, uid)
    for row in rows:
        if Path(row["executable"]).name != "ssh":
            raise RuntimeError(f"PID {row['pid']}: fastagent forwarding arguments on a non-SSH executable")
    probes = {}
    for row in rows:
        path = row["path"]
        row["control_socket"] = os.path.lexists(path + ".ctl")
        if row["current"]:
            if path not in probes:
                probes[path] = ssh_forwarders.probe(path, "audit", 2.0)
            row["probe"], row["probe_detail"] = probes[path]
            if row["probe"] == ssh_forwarders.DEAD:
                # Accepted, then reset: nothing answers at the remote socket
                # (usually the daemon idled out). fastagent replaces such a
                # forwarder on next use when it can prove ownership.
                row["decision"] = ("preserve: active, dead end to end" if row["active"]
                                   else "candidate: dead end to end")
            elif row["probe"] == ssh_forwarders.ALIVE:
                row["decision"] = "preserve: reachable"
            else:
                row["decision"] = f"preserve: reachable, probe inconclusive ({row['probe_detail']})"
        elif row["active"]:
            row["decision"] = "preserve: active"
        elif not row["ownership_verified"]:
            row["decision"] = "preserve: listener ownership unverified"
        else:
            row["decision"] = "candidate: unreachable and idle"
        del row["argv"]
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print the full snapshot as JSON")
    args = parser.parse_args()
    if not ssh_forwarders.supported():
        parser.error("this audit requires Linux with readable /proc and socket diagnostics")
    rows = audit()
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print(f"{len(rows)} verified SSH processes, {len({r['path'] for r in rows})} forwarding paths, "
          f"{sum(r['rss_kib'] for r in rows) / 1024:.1f} MiB RSS")
    for decision, count in sorted(collections.Counter(r["decision"] for r in rows).items()):
        print(f"{count}: {decision}")
    for row in rows:
        control = "" if row["control_socket"] else " (no .ctl)"
        print(f"{row['pid']}: {row['decision']}: {row['path']}{control}")
    print("Read-only snapshot. Recheck ownership and activity before stopping any candidate.")


if __name__ == "__main__":
    main()
