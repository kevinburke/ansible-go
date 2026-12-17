"""Find fastagent's `ssh -f -N -L` forwarders and test them end to end.

Shared by the connection plugin, which replaces a dead forwarder it can
prove it owns, and scripts/audit-ssh-tunnels.py, which reports them.

A forwarder's local listener accepts connections whether or not anything
answers at the far end: OpenSSH opens the remote socket only after
accepting. So "the local socket accepts" proves nothing about the tunnel.
probe() sends a Hello and reads the reply. A connection the forwarder
closes or resets before replying means the remote socket is gone. A
connection that stays silent proves nothing, since a slow link looks the
same.

Process discovery reads Linux /proc and socket diagnostics (sock_diag).
The same pathname can name several kernel sockets after repeated unlinks,
so scan() matches each listener's filesystem inode, from UNIX_DIAG_VFS, to
the pathname's current inode.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import socket
import struct

# probe() outcomes.
ABSENT = "absent"      # no file at the path
REFUSED = "refused"    # a file, but nothing listening
DEAD = "dead"          # accepted, then closed or reset before any reply
ALIVE = "alive"        # a complete JSON-RPC reply to the Hello
UNKNOWN = "unknown"    # anything else, including no reply in time

_RESET_ERRNOS = (errno.ECONNRESET, errno.EPIPE, errno.ECONNABORTED)


def probe(path: str, version: str, timeout: float) -> tuple[str, str]:
    """Send one Hello through the socket at path and classify the result.

    Returns (outcome, detail). A Hello has no side effects in the daemon,
    which answers one naming any version.
    """
    hello = json.dumps({"id": 1, "method": "Hello", "params": {"version": version}}) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect(path)
        except FileNotFoundError:
            return ABSENT, "no socket file"
        except ConnectionRefusedError:
            return REFUSED, "nothing is listening"
        except OSError as e:
            return UNKNOWN, f"connect failed: {e}"
        reply = b""
        try:
            sock.sendall(hello.encode())
            while not reply.endswith(b"\n") and len(reply) < 65536:
                part = sock.recv(65536)
                if not part:
                    break
                reply += part
        except socket.timeout:
            if reply:
                return UNKNOWN, f"partial reply, then no answer within {timeout:g}s"
            return UNKNOWN, f"no answer within {timeout:g}s"
        except OSError as e:
            if e.errno in _RESET_ERRNOS and not reply:
                return DEAD, f"connection accepted, then {os.strerror(e.errno).lower()}"
            return UNKNOWN, f"read failed: {e}"
    if not reply:
        return DEAD, "connection accepted, then closed without a reply"
    try:
        response = json.loads(reply)
    except ValueError:
        return UNKNOWN, "malformed reply"
    if isinstance(response, dict) and response.get("id") == 1:
        return ALIVE, "daemon answered"
    return UNKNOWN, "unexpected reply"


def unix_sockets(proc: Path) -> dict[str, tuple[str, str, str]]:
    """Map kernel inode to (flags, state, path) for every Unix stream socket."""
    with (proc / "net/unix").open() as f:
        if f.readline().split() != "Num RefCount Protocol Flags Type St Inode Path".split():
            raise RuntimeError("unrecognized /proc/net/unix header")
        records = {}
        for line in f:
            fields = line.split(maxsplit=7)
            if len(fields) < 7:
                raise RuntimeError(f"malformed /proc/net/unix record: {line!r}")
            if fields[4] == "0001":  # SOCK_STREAM
                records[fields[6]] = (fields[3], fields[5], fields[7].strip() if len(fields) == 8 else "")
        return records


def forwarding_path(argv: list[str], uid: int) -> str | None:
    """Recognize any fastagent forwarder's -f -N -L command line.

    For the audit, which does not know the remote socket names. The plugin
    matches its own exact `-L local:remote` argument instead.
    """
    if "-f" not in argv or "-N" not in argv:
        return None
    for i, arg in enumerate(argv[:-1]):
        if arg != "-L":
            continue
        local, sep, remote = argv[i + 1].partition(":")
        if (sep and re.fullmatch(rf"/tmp/fastagent-local-{uid}-[0-9a-f]{{32}}\.sock", local)
                and re.fullmatch(r"/tmp/fastagent-(?:root-)?[^/:]+\.sock", remote)):
            return local
    return None


def exact_forwarding_path(argv: list[str], local: str, remote: str) -> str | None:
    """Return local if argv is `-N ... -L local:remote`, the plugin's own form."""
    if "-N" not in argv:
        return None
    spec = f"{local}:{remote}"
    if any(arg == "-L" and argv[i + 1] == spec for i, arg in enumerate(argv[:-1])):
        return local
    return None


def listener_files() -> dict[str, tuple[int, int]]:
    """Map kernel socket inodes to (filesystem inode, kernel device).

    SO_PEERCRED is unsuitable here: an ssh -f listener is bound before
    the fork, so the returned PID can be the already-exited parent.
    UNIX_DIAG_VFS records the actual inode held by each listener, even
    after unlink, and does not establish a forwarded connection.
    """
    # Linux uapi: NETLINK_SOCK_DIAG=4, SOCK_DIAG_BY_FAMILY=20,
    # NLM_F_REQUEST|NLM_F_DUMP=0x301, TCP_LISTEN=10, UDIAG_SHOW_VFS=2.
    request = struct.pack("=BBHIIIII", socket.AF_UNIX, 0, 0, 1 << 10, 0, 2, 0xffffffff, 0xffffffff)
    header = struct.pack("=IHHII", 16 + len(request), 20, 0x301, 1, 0)
    records = {}
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 4) as diagnostic:
        diagnostic.settimeout(5)
        diagnostic.sendto(header + request, (0, 0))
        while True:
            packet, _, flags, _ = diagnostic.recvmsg(1024 * 1024)
            if flags & socket.MSG_TRUNC:
                raise RuntimeError("truncated socket diagnostic response")
            offset = 0
            while offset < len(packet):
                length, kind, message_flags, sequence, _ = struct.unpack_from("=IHHII", packet, offset)
                if length < 16 or offset + length > len(packet) or sequence != 1:
                    raise RuntimeError("malformed socket diagnostic response")
                if message_flags & 0x10:  # NLM_F_DUMP_INTR
                    raise RuntimeError("socket diagnostic snapshot interrupted; retry")
                body = packet[offset + 16:offset + length]
                if kind == 3:  # NLMSG_DONE
                    return records
                if kind == 2:  # NLMSG_ERROR
                    error = struct.unpack_from("=i", body)[0]
                    raise OSError(-error, os.strerror(-error))
                if kind != 20 or len(body) < 16:
                    raise RuntimeError("unexpected socket diagnostic response")
                _, socktype, _, _, inode, _, _ = struct.unpack_from("=BBBBIII", body)
                attr = 16
                while attr < len(body):
                    size, field = struct.unpack_from("=HH", body, attr)
                    if size < 4 or attr + size > len(body):
                        raise RuntimeError("malformed socket diagnostic attribute")
                    if field == 1 and socktype == socket.SOCK_STREAM:  # UNIX_DIAG_VFS
                        records[str(inode)] = struct.unpack_from("=II", body, attr + 4)
                    attr += (size + 3) & ~3
                offset += (length + 3) & ~3


def supported(proc: Path = Path("/proc")) -> bool:
    """Whether this controller can identify forwarders (Linux only)."""
    return hasattr(socket, "AF_NETLINK") and (proc / "net/unix").exists()


def scan(match, proc: Path = Path("/proc"), uid: int | None = None) -> list[dict]:
    """Snapshot this user's processes whose argv match() maps to a path.

    Each row has the pid, path, argv, executable, the kernel inodes of
    listeners it holds on that path (`listeners`), connected Unix streams
    it holds (`active`: a forwarded channel or a control client), RSS, and
    `current`: whether one of its listeners is the socket the pathname
    names now. A listener on an unlinked duplicate is not current.
    """
    if uid is None:
        uid = os.getuid()
    records = unix_sockets(proc)
    rows = []
    for directory in proc.iterdir():
        if not directory.name.isdigit():
            continue
        try:
            if directory.stat().st_uid != uid:
                continue
            argv = directory.joinpath("cmdline").read_bytes().decode(errors="replace").rstrip("\0").split("\0")
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process may exit during the snapshot.
        path = match(argv)
        if path is None:
            continue
        try:
            # An upgraded SSH binary can leave older processes running
            # from the old inode, displayed by procfs with this suffix.
            executable = os.readlink(directory / "exe").removesuffix(" (deleted)")
            held = set()
            for fd in directory.joinpath("fd").iterdir():
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    held.add(target[8:-1])
            status = dict(line.split(":", 1) for line in directory.joinpath("status").read_text().splitlines())
        except (FileNotFoundError, ProcessLookupError):
            continue
        listeners = sorted(inode for inode in held if records.get(inode) == ("00010000", "01", path))
        # Any connected Unix stream counts, including control clients.
        # The SSH transport is TCP and is not counted.
        active = sorted(inode for inode in held if inode in records and records[inode][1] != "01")
        rows.append({"pid": int(directory.name), "path": path, "argv": argv,
                     "executable": executable, "listeners": listeners, "active": active,
                     "rss_kib": int(status.get("VmRSS", "0 kB").split()[0])})

    files = listener_files()
    current = {}
    for path in {row["path"] for row in rows}:
        try:
            info = os.stat(path)
        except FileNotFoundError:
            current[path] = None
        else:
            current[path] = (info.st_ino & 0xffffffff, (os.major(info.st_dev) << 20) | os.minor(info.st_dev))
    for row in rows:
        row["current"] = current[row["path"]] is not None and any(
            files.get(inode) == current[row["path"]] for inode in row["listeners"])
        row["ownership_verified"] = bool(row["listeners"]) and all(
            inode in files for inode in row["listeners"])
    return sorted(rows, key=lambda row: (row["path"], row["pid"]))
