"""fastagent connection plugin for Ansible.

Bootstraps and communicates with a persistent Go agent on the remote host
via SSH. The agent speaks newline-delimited JSON-RPC over stdio.

Usage in inventory:
    ansible_connection: fastagent

Or via ansible.cfg / CLI:
    -c fastagent
"""

from __future__ import annotations

DOCUMENTATION = r"""
name: fastagent
short_description: Connect via a persistent Go agent over SSH
description:
    - This connection plugin bootstraps a Go agent binary on the remote host
      via SSH and communicates with it using JSON-RPC over stdio.
    - It preserves existing SSH authentication (keys, agent forwarding, config).
author: Kevin Burke
version_added: "0.1.0"
options:
    host:
        description: Hostname/IP to connect to
        default: inventory_hostname
        vars:
            - name: inventory_hostname
            - name: ansible_host
            - name: ansible_ssh_host
    port:
        description: >
            SSH port. Unset by default, so ssh takes the port from its own
            configuration (~/.ssh/config or an ssh_args -F file) and
            otherwise uses 22.
        type: int
        ini:
            - section: defaults
              key: remote_port
        env:
            - name: ANSIBLE_REMOTE_PORT
        vars:
            - name: ansible_port
            - name: ansible_ssh_port
    remote_user:
        description: User to log in as
        ini:
            - section: defaults
              key: remote_user
        env:
            - name: ANSIBLE_REMOTE_USER
        vars:
            - name: ansible_user
            - name: ansible_ssh_user
    ssh_executable:
        description: SSH executable to use
        default: ssh
        ini:
            - section: ssh_connection
              key: ssh_executable
        env:
            - name: ANSIBLE_SSH_EXECUTABLE
        vars:
            - name: ansible_ssh_executable
    ssh_args:
        description: Extra SSH arguments
        default: ""
        ini:
            - section: ssh_connection
              key: ssh_args
        env:
            - name: ANSIBLE_SSH_ARGS
        vars:
            - name: ansible_ssh_extra_args
    agent_path:
        description: >
            Path on the remote host where the agent binary is stored.
            The string {version} is replaced with the agent version,
            {os} with the target OS, and {arch} with the target architecture.
            The daemon runs as the SSH user (direct) or as root (when
            become is enabled), so the binary can always live in the
            connecting user's home — the become_user never needs to exec
            it itself.
        default: "~/.ansible/fastagent/fastagent-{version}-{os}-{arch}"
        vars:
            - name: fastagent_agent_path
    local_agent_dir:
        description: >
            Local directory containing pre-built agent binaries.
            Expected layout: fastagent-linux-amd64, fastagent-linux-arm64, etc.
        vars:
            - name: fastagent_local_agent_dir
    download_url:
        description: >
            URL template used to download the agent binary when it is not
            already present locally. The tokens {version} and {arch} are
            substituted with the agent version and target architecture
            (amd64 or arm64). Set to an empty string to disable auto-download.
        default: "https://github.com/kevinburke/ansible-go/releases/download/v{version}/fastagent-{version}-linux-{arch}"
        env:
            - name: FASTAGENT_DOWNLOAD_URL
        vars:
            - name: fastagent_download_url
    private_key:
        description: SSH private key file
        ini:
            - section: defaults
              key: private_key_file
        env:
            - name: ANSIBLE_PRIVATE_KEY_FILE
        vars:
            - name: ansible_ssh_private_key_file
            - name: ansible_private_key_file
    pipelining:
        description: >
            Whether to send module contents to the remote interpreter via
            stdin instead of writing a temp file first. When enabled,
            non-overridden modules avoid an extra put_file round trip.
            Has no effect on action-plugin overrides (apt, copy, file, etc.),
            which already bypass module execution entirely.
        type: bool
        default: false
        ini:
            - section: defaults
              key: pipelining
            - section: connection
              key: pipelining
            - section: ssh_connection
              key: pipelining
        env:
            - name: ANSIBLE_PIPELINING
            - name: ANSIBLE_SSH_PIPELINING
            - name: FASTAGENT_PIPELINING
        vars:
            - name: ansible_pipelining
            - name: ansible_ssh_pipelining
    persistent_rpc:
        description:
            - Reuse one controller-side RPC channel across Ansible task workers.
            - Requests for one connection identity are serialized. Failed requests are never replayed.
            - The controller relay exits after 60 idle seconds; active requests have no added deadline.
            - This experimental option is disabled by default.
        type: bool
        default: false
        env:
            - name: FASTAGENT_PERSISTENT_RPC
        vars:
            - name: fastagent_persistent_rpc
"""

import base64
import contextlib
import fcntl
import hashlib
import errno
import json
import os
import select
import shlex
import shutil
import signal
import socket as socket_mod
import stat
import subprocess
import tempfile
import time as time_mod
import typing as t
from ansible.errors import AnsibleConnectionFailure, AnsibleFileNotFound
from ansible.plugins.connection import ConnectionBase
from ansible.utils.display import Display
from ansible.module_utils.common.text.converters import to_bytes

from ansible_collections.kevinburke.fastagent.plugins.module_utils.fastagent_client import (
    FastAgentClient,
    FastAgentError,
)
from ansible_collections.kevinburke.fastagent.plugins.module_utils import ssh_forwarders

display = Display()

# Remote half of the agent upload, run as `sh -c SCRIPT sh DEST SIZE` with
# the binary on stdin. It writes a temporary file next to DEST, checks the
# byte count so a dropped connection can't install a truncated binary,
# and renames it into place so a concurrent bootstrap never execs a
# partial file. Any failure exits non-zero and removes the temporary file.
_INSTALL_AGENT_SCRIPT = r'''set -eu
dest=$1
size=$2
mkdir -p -- "$(dirname -- "$dest")"
tmp="$dest.upload.$$"
trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp"
actual=$(wc -c < "$tmp" | tr -d ' ')
if [ "$actual" != "$size" ]; then
    echo "fastagent: received $actual bytes for $dest, expected $size" >&2
    exit 1
fi
chmod -- 0755 "$tmp"
mv -f -- "$tmp" "$dest"
trap - EXIT
'''

# Agent version must match the Go constant.
AGENT_VERSION = "0.15.0"

# Bound on how long a controller process waits for another process's
# local-socket setup lock (see _local_socket_setup_lock) before giving up.
# Keeps a wedged holder (e.g. a hung ssh) from hanging every other fork
# hitting the same host forever; a timeout is a loud, clear failure instead.
_LOCAL_SOCKET_LOCK_TIMEOUT = 30.0
_LOCAL_SOCKET_LOCK_POLL = 0.1

# How long the end-to-end probe of a forwarder with no control socket waits
# for the daemon's Hello. Silence is never treated as proof of death.
_TUNNEL_PROBE_TIMEOUT = 2.0
# How long a forwarder fastagent proved dead may take to exit on SIGTERM,
# and how long its connections may take to close before it is preserved.
_FORWARDER_EXIT_TIMEOUT = 5.0
_FORWARDER_IDLE_WAIT = 1.0


def _open_local_socket_lock(path: str) -> t.BinaryIO:
    """Open (creating if needed) the advisory lock file beside local_socket.

    Mirrors the safety checks daemon.go's openDaemonLock applies to the
    *remote* daemon's own startup lock: refuse a symlink (O_NOFOLLOW),
    anything that isn't a plain regular file, a file owned by someone
    else, or one with any group/other permission bit set. The inode is
    left in place afterward (never unlinked) so every racing process
    flocks the same file instead of silently creating and locking
    unrelated ones.
    """
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as e:
        hint = ""
        if e.errno in _FS_FULL_ERRNOS:
            hint = _local_fs_hint(os.path.dirname(path))
        raise AnsibleConnectionFailure(
            f"fastagent: cannot open local socket setup lock {path}: {e}{hint}"
        )
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) & 0o077 != 0):
            raise AnsibleConnectionFailure(
                f"fastagent: refusing unsafe local socket setup lock {path} "
                f"(must be a regular file owned by uid {os.getuid()} with "
                f"no group/other permission bits)"
            )
    except BaseException:
        os.close(fd)
        raise
    return os.fdopen(fd, "r+b")


# Errors meaning a filesystem cannot accept new files. Both ends keep their
# sockets, locks and logs in /tmp, so when /tmp fills up these surface as
# low-level failures that do not mention /tmp; the helpers below add the
# missing context.
_FS_FULL_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EROFS})
_FS_FULL_MESSAGES = (
    "no space left on device",
    "disk quota exceeded",
    "read-only file system",
)

# Below this many KiB available, treat a remote filesystem as full. The
# daemon needs only a few small files, but ext4 reserves blocks for root, so
# "available" may read slightly above zero for a user who cannot write.
_REMOTE_FS_FULL_KIB = 1024

# Prefix for section headers in the remote startup diagnostics (see
# _remote_fs_diag_cmd). Chosen so it cannot be confused with df or log
# output.
_DIAG_MARKER = "==> fastagent-diag "


def _refresh_tunnel_timestamps(local_socket: str) -> None:
    """Keep /tmp's age-based cleanup away from a tunnel that is in use.

    systemd-tmpfiles (`q /tmp ... 10d` on Debian) deletes files whose
    timestamps are all older than the age, skipping sockets listed in
    /proc/net/unix. OpenSSH binds its control socket under a temporary
    name and links it into place, so `<local socket>.ctl` is never listed
    and was deleted under live tunnels, after which fastagent could not
    retire them (2026-12-16). macOS ages /tmp by access time and has no
    such exception. Touching both paths on every connection keeps any
    tunnel used within the cleanup age intact; one idle for longer is
    replaced by _replace_unmanaged_forwarder. Missing paths are normal.
    """
    if os.utime not in os.supports_follow_symlinks:
        return
    for path in (local_socket, local_socket + ".ctl"):
        try:
            os.utime(path, follow_symlinks=False)
        except FileNotFoundError:
            pass
        except OSError as e:
            # Not fatal: the replacement path still handles a lost .ctl.
            display.warning(f"fastagent: cannot refresh timestamps on {path}: {e}")


def _local_fs_hint(directory: str) -> str:
    """Describe free space in a local directory for an error message."""
    try:
        st = os.statvfs(directory)
    except OSError as e:
        return f" (could not check free space in {directory}: {e})"
    free_kib = st.f_bavail * st.f_frsize // 1024
    return (
        f". Local {directory} has {free_kib} KiB and {st.f_favail} inodes "
        f"available; fastagent keeps its forwarding sockets and lock files "
        f"there, so free space in {directory} and retry"
    )


def _remote_fs_diag_cmd(directory: str, log_path: str) -> str:
    """Shell fragment that prints startup diagnostics to stderr.

    Runs only after the daemon failed to create its socket, so it adds no
    round trip on the success path. The daemon's own error usually cannot
    help when the filesystem is full: its log lives on the same filesystem
    (and under sudo, stderr is discarded), so gather the evidence from the
    outside instead. `df -P` keeps each filesystem on one
    line; _parse_df reads the result.
    """
    d = shlex.quote(directory)
    log = shlex.quote(log_path)
    m = _DIAG_MARKER
    return (
        f"{{ test -w {d} || echo '{m}not-writable';"
        f" echo '{m}df-k'; df -Pk {d};"
        f" echo '{m}df-i'; df -Pi {d};"
        f" echo '{m}log'; tail -n 20 {log}; }} >&2 2>&1;"
    )


def _parse_df(
    lines: list[str], total_names: tuple[str, ...], free_names: tuple[str, ...],
) -> tuple[str | None, str | None, str] | None:
    """Return (total, free, percent used) from `df -P` or `df -Pi` output.

    Columns are looked up by header name rather than position: GNU, busybox
    and BSD df disagree on the inode layout, and some builds add columns
    (coreutils on macOS prints two "Capacity" columns). Values are aligned
    from the right because a filesystem name may contain spaces; the mount
    point is assumed not to (it is our own socket directory).
    """
    rows = [line.split() for line in lines if line.strip()]
    if len(rows) < 2:
        return None
    header, row = rows[0], rows[1]
    if header[-2:] == ["Mounted", "on"]:
        header = header[:-2] + ["Mounted on"]
    if len(header) < 2 or len(row) < len(header):
        return None
    cols = dict(zip(header[1:], row[len(row) - len(header) + 1:]))
    total = next((cols[n] for n in total_names if n in cols), None)
    free = next((cols[n] for n in free_names if n in cols), None)
    used = next((v for v in cols.values() if v.endswith("%")), "?")
    return total, free, used


def _remote_fs_hint(directory: str, stderr: str) -> str | None:
    """Explain a daemon startup failure caused by a full or read-only dir.

    Reads the sections printed by _remote_fs_diag_cmd. Returns None when
    the evidence does not point at the filesystem, so callers fall back to
    the raw output.
    """
    sections: dict[str, list[str]] = {}
    current = None
    for line in stderr.splitlines():
        if line.startswith(_DIAG_MARKER):
            current = line[len(_DIAG_MARKER):].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)

    problems = []
    if "not-writable" in sections:
        problems.append("is not writable (read-only filesystem or permissions)")
    blocks = _parse_df(sections.get("df-k", []), ("1024-blocks",), ("Available",))
    if blocks is not None:
        _, avail, capacity = blocks
        if avail is not None and avail.isdigit() and int(avail) < _REMOTE_FS_FULL_KIB:
            problems.append(f"is full ({avail} KiB available, {capacity} used)")
    # GNU prints IFree; busybox reuses "Available" for free inodes.
    inodes = _parse_df(sections.get("df-i", []), ("Inodes",), ("IFree", "Available"))
    if inodes is not None:
        total, ifree, iuse = inodes
        # btrfs and some others report 0 total inodes; skip them.
        if (total is not None and total.isdigit() and int(total) > 0
                and ifree == "0"):
            problems.append(f"has no free inodes ({iuse} used)")
    if not problems:
        log = "\n".join(sections.get("log", [])).lower()
        if any(msg in log for msg in _FS_FULL_MESSAGES):
            problems.append("cannot accept new files (see the daemon log below)")
    if not problems:
        return None
    return (
        f"remote {directory} {' and '.join(problems)}. The daemon keeps its "
        f"socket, lock, PID and log files in {directory}; free space there "
        f"and retry"
    )


class _AgentHandledBecome:
    """Wrap ansible's sudo become plugin so it never builds a sudo command.

    The agent performs become itself (the Exec RPC's become_user field),
    so ActionBase must not prefix commands with `sudo -u <user> …`. But
    ansible-core also reads `connection.become` to decide whether become
    is in effect at all — most importantly ActionBase._is_become_unprivileged,
    which gates the _fixup_perms2 step that grants an unprivileged
    become_user access to files uploaded into the remote tmpdir. So the
    plugin stays attached, and only build_become_command is neutralized.
    Every other attribute (options, name, prompt, ...) is forwarded to
    the real plugin.
    """

    # Marker for fastagent's action plugins: become is handled by the
    # agent, as opposed to an unsupported become method that ansible
    # must apply itself. Its name is AGENT_HANDLES_BECOME_ATTR in
    # module_utils/fastagent_client.py; plugins read it through
    # ansible_applies_become() there.
    fastagent_handles_become = True

    def __init__(self, plugin) -> None:
        self._plugin = plugin

    def build_become_command(self, cmd, shell):
        return cmd

    def __getattr__(self, name):
        return getattr(self._plugin, name)


class Connection(ConnectionBase):
    """fastagent connection plugin."""

    transport = "fastagent"
    # Capability flag — actual enablement is controlled by the `pipelining`
    # option (read by Ansible into play_context.pipelining at task time).
    has_pipelining = True
    supports_persistence = False

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        super().__init__(*args, **kwargs)
        self._socket: socket_mod.socket | None = None
        self._agent_client: FastAgentClient | None = None
        # Set per-task in set_become_plugin(): True if the task is run
        # with become. The actual target user is read from
        # self._play_context.become_user at exec_command time — see
        # the comment on set_become_plugin for why the plugin itself
        # isn't a reliable source here.
        self._use_become: bool = False
        self._socket_identity: str | None = None
        # Arguments to _setup_local_socket for the current identity, kept
        # for _recover_deferred_hello.
        self._setup_args: tuple | None = None
        self._rpc_enabled = False

    def set_become_plugin(self, plugin) -> None:
        """Attach Ansible's sudo plugin without its command wrap.

        Ansible's default `set_become_plugin` attaches the become plugin
        to `self.become`, and `ActionBase._low_level_execute_command`
        wraps every module invocation with `sudo -u <user> sh -c …`
        whenever `self._connection.become` is truthy. That wrap runs
        inside our agent's exec context — which is already root — and
        tries to drop to the target user. Fine for sudoers, but for a
        dedicated app user that isn't in `/etc/sudoers` (e.g. `returns`)
        it fails with `<user> is not in the sudoers file`.

        Fastagent handles become itself: the connection passes
        `become_user` to the Exec RPC, and the agent wraps with sudo at
        dispatch (running as root, so sudoers policy never applies).
        To suppress Ansible's redundant wrap, `self.become` is an
        _AgentHandledBecome whose build_become_command returns the
        command unchanged.

        An earlier version suppressed the wrap by leaving `self.become`
        as None. That also hid become from the rest of ansible-core:
        ActionBase._is_become_unprivileged() returned False, so
        _fixup_perms2 never gave an unprivileged become_user access to
        files uploaded into the remote tmpdir, and builtin copy/template
        (and unarchive, script, ...) under `become_user: <app user>`
        failed with "Source ... not found".

        The target user is still read from
        `self._play_context.become_user` at exec_command time (see
        get_become_user), which ansible templates from the task
        (play_context.py:189) before handing it to the connection.

        Called once per task by ansible-core's TaskExecutor before the
        action plugin runs.
        """
        if plugin is None:
            self.become = None
            self._use_become = False
            return
        if plugin.name != "sudo":
            # Unrecognized become method — let ansible handle it the
            # normal way. Agent-side sudo wrap only covers `sudo`.
            display.warning(
                f"fastagent: unsupported become_method {plugin.name!r}, "
                f"falling back to ansible's own become wrap"
            )
            self.become = plugin
            self._use_become = False
            return
        self._use_become = True
        self.become = _AgentHandledBecome(plugin)

    def get_become_user(self) -> str | None:
        """Return the task's effective non-root become_user, or None.

        Single source of truth for "which user should the agent's Exec
        RPC run this task as?" Used by exec_command and by action plugin
        overrides (command, copy, file, stat) that talk to the agent
        directly and so can't rely on the exec_command code path.

        Returns None when become is off, or when become_user is root
        (the daemon already runs as root under become, so sudo -u root
        would be a no-op fork+exec per RPC).

        Note: we do NOT short-circuit when remote_user == become_user.
        ansible-core's classic SSH path can skip the per-task sudo wrap
        in that case (BECOME_ALLOW_SAME_USER=False) because the SSH
        session itself is already running as remote_user. Fastagent's
        model is different: when the play uses become anywhere, the
        daemon is launched with `sudo -n` and runs as root regardless
        of the SSH user (so it can sudo to *any* become_user the play
        requests). Skipping the per-RPC wrap when remote_user matches
        become_user would leave the command running as root, not as
        the target user — files end up owned by root and git refuses
        to operate on the resulting trees with "dubious ownership".
        """
        if not self._use_become:
            return None
        become_user = self._play_context.become_user or "root"
        if become_user == "root":
            return None
        return become_user

    def _connect(self) -> Connection:
        use_become = self._use_become
        rpc_enabled = self.get_option("persistent_rpc")

        host = self.get_option("host")
        user = self.get_option("remote_user")
        port = self.get_option("port")

        # The daemon must run as root whenever the play uses become, so it
        # can sudo to any become_user the play requests. The bootstrap
        # therefore wraps the daemon launch with `sudo -n` — except when
        # the SSH user is already root, in which case the wrap is
        # redundant and, on minimal hosts that don't ship the sudo
        # package (e.g. Proxmox, where `ansible_user: root` connects
        # directly), the wrap fails with `sudo: command not found`
        # before the daemon ever starts. Mirrors ansible-core's
        # BECOME_ALLOW_SAME_USER=False default at action/__init__.py:1416,
        # which skips become entirely when remote_user equals become_user.
        wrap_with_sudo = use_become and user != "root"

        # A root daemon creates its socket mode 0700 and opens it only to the
        # --allow-user account. Without a user the daemon starts anyway, and
        # then resets every connection from the SSH user ("Connection reset
        # by peer"). A User line in ~/.ssh/config does not help: Ansible
        # never sees it. Fail here, before any SSH, naming the fix.
        if wrap_with_sudo and not user:
            raise AnsibleConnectionFailure(
                f"fastagent: no remote user for {host}. This play uses become, "
                "so the daemon runs as root and must be told which user may "
                "connect to its socket; without that every connection would "
                "be refused. Set ansible_user (or remote_user) for this host, "
                "even if ~/.ssh/config already sets User."
            )

        # Include the actual SSH arguments, including omitted user/port options
        # that SSH may resolve from its configuration. Hashing keeps arbitrary
        # hostnames and options out of filenames and below Unix socket limits.
        identity = {
            "schema": 1, "version": AGENT_VERSION, "uid": os.getuid(),
            "ssh": self._build_ssh_command(host, user, port, "")[:-1],
            "cwd": os.getcwd(), "become": use_become,
            "agent_path": self.get_option("agent_path"),
            "environment": {key: os.environ.get(key, "") for key in (
                "HOME", "PATH", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
            )},
        }
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:32]
        if (self._connected and getattr(self, "_socket_identity", None) == digest
                and self._rpc_enabled == rpc_enabled):
            if self._agent_client is None or not self._agent_client.broken:
                return self
            # An earlier request failed mid-stream (for example, the ssh -L
            # forwarder died). That request is reported as "outcome
            # unknown" and never replayed, but later requests get a new
            # stream; setup below replaces a dead forwarder or daemon.
            display.vvv("FASTAGENT: RPC stream broke, reconnecting", host=host)
        self.close()
        self._socket_identity = digest
        self._rpc_enabled = rpc_enabled
        mode = "root-" if use_become else ""
        remote_socket = f"/tmp/fastagent-{mode}{AGENT_VERSION}-{digest}.sock"
        local_socket = f"/tmp/fastagent-local-{os.getuid()}-{digest}.sock"
        _refresh_tunnel_timestamps(local_socket)

        if "-dev." in AGENT_VERSION:
            # Stamped by scripts/dev-install.sh. Ansible prints a repeated
            # warning once per run.
            display.warning(f"fastagent: using development build {AGENT_VERSION}")

        self._setup_args = (host, user, port, local_socket, remote_socket, wrap_with_sudo)

        if rpc_enabled:
            self._connect_rpc_relay(digest, local_socket, host)
            return self

        # Fast path: try connecting to the local forwarding socket directly.
        # This is a local Unix socket connect (~1ms), no SSH involved. The
        # Hello that proves the daemon is live goes out with the task's
        # first request instead of costing a round trip of its own; if it
        # fails, _recover_deferred_hello runs the setup below then.
        if self._try_local_socket(local_socket, host, verify=False):
            return self

        display.vvv(f"FASTAGENT: local socket not available, setting up", host=host)

        self._setup_local_socket(*self._setup_args)
        return self

    def _connect_rpc_relay(self, digest, local_socket, host):
        from ansible_collections.kevinburke.fastagent.plugins.module_utils import rpc_relay

        # Workers share the playbook parent's PID. Separate playbook processes
        # must not serialize their long-running commands through one relay.
        # The existing digest isolates SSH options, cwd, version and privilege.
        relay_path = f"/tmp/fastagent-rpc1-{os.getuid()}-{os.getppid()}-{digest}.sock"

        def connect():
            try:
                rpc_relay.check_socket(relay_path)
            except FileNotFoundError:
                return False
            # Unlike the SSH forwarding socket, Hello here is answered locally
            # from the verified backend channel. Do not defer it: a lost relay
            # reply must never trigger the direct connection's recovery/replay.
            return self._try_local_socket(relay_path, host, verify=True)

        if connect():
            return
        with self._local_socket_setup_lock(relay_path, host):
            if connect():
                return
            # Bootstrap/repair SSH exactly as the direct path does. No user
            # request has been sent yet, so setup can safely establish a fresh
            # channel. The child verifies its own channel before listening.
            if not self._try_local_socket(local_socket, host):
                self._setup_local_socket(*self._setup_args)
            self.close()
            rpc_relay.launch(relay_path, local_socket, AGENT_VERSION)
            if not connect():
                raise AnsibleConnectionFailure("fastagent: new RPC relay did not answer Hello")

    def _recover_deferred_hello(self):
        """Reconnect after the fast path's deferred Hello failed.

        Called by FastAgentClient (see defer_hello) from inside the task's
        first request, with the Hello and maybe that request already sent
        on the old socket. Runs the setup the fast path skipped, which
        bootstraps the daemon or forwarder if needed and proves the new
        connection with a Hello of its own, and returns the new
        connection's streams for the client to adopt. The client object
        stays the same because action plugins hold a reference to it.
        """
        client = self._agent_client
        host = self._setup_args[0]
        display.vvv("FASTAGENT: deferred Hello failed, setting up", host=host)
        if self._socket is not None:
            try:
                self._socket.close()
            except Exception:
                pass
        self._socket = None
        self._connected = False
        try:
            self._setup_local_socket(*self._setup_args)
            streams = self._agent_client.streams()
        finally:
            self._agent_client = client
        return streams

    @contextlib.contextmanager
    def _local_socket_setup_lock(self, local_socket: str, host: str):
        """Serialize controller-side setup for one local_socket.

        Two Ansible worker processes (forks) that `delegate_to` the same
        host with the same connection settings compute the same identity
        digest and so target the same local_socket. Without this lock both
        can observe _try_local_socket() fail and both race `ssh -L` to
        bind that path — the loser's ssh gets "Address already in use" and
        the task is marked UNREACHABLE (seen in production 2026-09-23,
        running two forks with `delegate_to` against the same host).
        Commit 5388172's advisory lock (daemon.go's RunDaemon) only
        protects the *remote* daemon's own startup; two controller
        processes never contend for that lock at all, so it does nothing
        for this race.

        Held only across setup — callers should return from inside this
        context as soon as a usable connection exists, not for the life
        of the connection.
        """
        lock_path = local_socket + ".lock"
        lock_file = _open_local_socket_lock(lock_path)
        try:
            deadline = time_mod.monotonic() + _LOCAL_SOCKET_LOCK_TIMEOUT
            while True:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time_mod.monotonic() >= deadline:
                        raise AnsibleConnectionFailure(
                            f"fastagent: timed out after "
                            f"{_LOCAL_SOCKET_LOCK_TIMEOUT}s waiting for the "
                            f"local socket setup lock {lock_path} (held by "
                            f"another fastagent process for host {host!r}). "
                            f"If no fastagent connection is actually in "
                            f"progress, a previous run may have left a "
                            f"wedged process holding it; investigate and "
                            f"remove the lock file if so."
                        )
                    time_mod.sleep(_LOCAL_SOCKET_LOCK_POLL)
            display.vvv(f"FASTAGENT: acquired local socket setup lock {lock_path}", host=host)
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            lock_file.close()

    def _setup_local_socket(
        self,
        host: str,
        user: str | None,
        port: int | None,
        local_socket: str,
        remote_socket: str,
        wrap_with_sudo: bool,
    ) -> None:
        """Bootstrap the remote daemon and local forwarding for local_socket.

        Runs under _local_socket_setup_lock so at most one controller
        process performs setup for a given local_socket at a time. Sets
        self._socket / self._agent_client / self._connected as a side
        effect of _try_local_socket on success (matching _connect's
        contract); raises AnsibleConnectionFailure otherwise.
        """
        with self._local_socket_setup_lock(local_socket, host):
            # Another fork may have finished setup while we waited for the
            # lock — the common outcome once two forks race the same
            # host+identity. Re-checking here is what turns that race
            # into a cheap socket reuse instead of a second `ssh -L`
            # racing the winner's bind.
            if self._try_local_socket(local_socket, host):
                return

            # Start SSH socket forwarding if not already running. As
            # defense in depth against a bind race this lock doesn't
            # cover (e.g. a forwarder left by a pre-fix fastagent, or a
            # process that hit the lock timeout above), this may itself
            # resolve to a usable connection without raising — see the
            # "Address already in use" handling in _ensure_ssh_forwarding.
            self._ensure_ssh_forwarding(host, user, port, local_socket, remote_socket)
            if self._connected:
                return

            # OpenSSH opens the remote Unix socket only when a client uses
            # the forward, so the daemon need not exist yet. Reuse this
            # master for every bootstrap command (including binary uploads)
            # instead of authenticating a new SSH connection for each one.
            try:
                self._ensure_remote_daemon(
                    host, user, port, remote_socket, wrap_with_sudo,
                    control_socket=local_socket + ".ctl",
                )
            except BaseException:
                # Do not leave a live tunnel behind after failed bootstrap.
                # Stop accepts while preserving any active channels. If
                # retirement fails, surface that error too and keep the
                # socket reachable, as on the normal replacement path.
                self._retire_stale_forwarder(local_socket, remote_socket, host)
                raise

            # Now connect to the local socket. The local socket *file*
            # existing only means OpenSSH's local listener has bound; -L
            # unix-socket forwarding proxies each connection to the remote
            # target lazily, over an additional round-trip through the SSH
            # channel, so the very first connect can still race a
            # not-yet-ready remote-side proxy and see EOF on the Hello
            # handshake. Retry a few times with a short backoff instead of
            # failing on that first race.
            for attempt in range(5):
                if self._try_local_socket(local_socket, host):
                    return
                if attempt < 4:
                    time_mod.sleep(0.1)

            raise AnsibleConnectionFailure(
                f"fastagent: failed to connect to local forwarding socket {local_socket}"
            )

    def _try_local_socket(self, local_socket: str, host: str, verify: bool = True) -> bool:
        """Try connecting to the local forwarding socket and probe the daemon.

        A stale SSH -L forwarder pointing at a dead remote socket will accept
        local connects but the first RPC read will see EOF. So in addition to
        connecting, we send a Hello and only declare success once we get a
        valid response back with a matching version. If any step fails
        (including version mismatch) we tear down the socket so the caller
        falls through to bootstrap. The daemon's startup lock protects its
        stale-socket cleanup; the controller never kills a remote daemon.

        With verify=False only the connect happens here: the client sends
        the Hello with the first request (FastAgentClient.defer_hello), and
        a failed Hello runs the fallthrough then, via
        _recover_deferred_hello. The probe timeout stays on the socket
        until the Hello is answered.
        """
        if not os.path.exists(local_socket):
            return False

        sock = None
        try:
            sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
            # Short timeout for connect + handshake so a stale socket/tunnel
            # can't hang us. Clear it after the probe so subsequent RPC reads
            # block as long as the remote work takes (e.g. ufw reloading
            # iptables).
            sock.settimeout(2)
            sock.connect(local_socket)
            client = FastAgentClient(sock.makefile("wb"), sock.makefile("rb"))
            if verify:
                client.hello(AGENT_VERSION)
                sock.settimeout(None)
                display.vvv(f"FASTAGENT: connected via local socket", host=host)
            else:
                client.defer_hello(
                    AGENT_VERSION,
                    on_verified=lambda: sock.settimeout(None),
                    recover=self._recover_deferred_hello,
                )
                display.vvv(f"FASTAGENT: connected via local socket, Hello deferred", host=host)
            self._socket = sock
            self._agent_client = client
            self._connected = True
            return True
        except Exception as e:
            display.vvv(f"FASTAGENT: local socket probe failed: {e}", host=host)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            return False

    def _ensure_remote_daemon(
        self,
        host: str,
        user: str | None,
        port: int | None,
        remote_socket: str,
        wrap_with_sudo: bool,
        *,
        control_socket: str,
    ) -> None:
        """Ensure the remote daemon is running, bootstrapping if needed."""
        # Detect arch and deploy binary. The daemon runs as root when
        # become is enabled, so it can always exec the binary out of the
        # connecting user's home — no need to stage to a system path.
        remote_arch = self._detect_remote_arch(host, user, port, control_socket=control_socket)
        agent_path_template = self.get_option("agent_path")
        remote_agent_path = agent_path_template.format(
            version=AGENT_VERSION, os="linux", arch=remote_arch,
        )
        if remote_agent_path.startswith("~/"):
            # Resolve ~ here: the upload and launch commands quote the path,
            # so a literal ~ would never be expanded remotely.
            rc, home, stderr = self._run_bootstrap_ssh_command(
                host, user, port, "echo $HOME", control_socket=control_socket)
            if rc != 0 or not home.strip():
                raise AnsibleConnectionFailure(
                    f"fastagent: could not read $HOME on the remote host to "
                    f"resolve agent_path {agent_path_template!r} "
                    f"(ssh exit {rc}): {stderr.strip()}"
                )
            remote_agent_path = home.strip() + remote_agent_path[1:]

        self._ensure_agent_deployed(
            host, user, port, remote_agent_path, remote_arch,
            control_socket=control_socket,
        )

        agent_bin = shlex.quote(remote_agent_path)

        # Probe through the connecting user's permissions. A socket file can
        # outlive its daemon; only a complete, matching Hello proves readiness.
        hello = json.dumps({"id": 1, "method": "Hello", "params": {"version": AGENT_VERSION}})
        probe = f"printf '%s\\n' {shlex.quote(hello)} | {agent_bin} --connect --socket {shlex.quote(remote_socket)}"
        rc, stdout, _ = self._run_bootstrap_ssh_command(
            host, user, port, probe, control_socket=control_socket)
        if rc == 0:
            try:
                response = json.loads(stdout)
                if (isinstance(response, dict) and type(response.get("id")) is int
                        and response["id"] == 1 and response.get("error") is None
                        and isinstance(response.get("result"), dict)
                        and response["result"].get("version") == AGENT_VERSION):
                    display.vvv("FASTAGENT: remote daemon already running", host=host)
                    return
            except ValueError:
                pass  # A malformed probe is not evidence of a live daemon.

        # RunDaemon alone owns stale-socket cleanup, under its startup lock.
        # Never signal PID-file contents or unlink the socket from this shell:
        # another starter may have made it live since the failed probe.
        display.vvv("FASTAGENT: bootstrapping remote daemon", host=host)

        # Start the daemon. Pass --allow-user so the socket is accessible to
        # the SSH user (needed for SSH socket forwarding).
        debug_flag = " --debug" if display.verbosity >= 3 else ""
        allow_flag = f" --allow-user {shlex.quote(user)}" if user else ""
        daemon_exec_cmd = f"{agent_bin} --daemon --socket {shlex.quote(remote_socket)}{allow_flag}{debug_flag}"
        log_path = remote_socket + ".log"
        socket_dir = os.path.dirname(remote_socket)
        if wrap_with_sudo:
            # Daemon runs as root so a single instance can sudo to any
            # become_user the play requests (including non-sudoers, where
            # launching the daemon as that user would produce recursive
            # sudo-not-in-sudoers failures when ansible's own `sudo -u`
            # wrapper arrives).
            #
            # Keep the redirection inside the sudo shell too. Otherwise the
            # SSH user's shell opens {socket}.log before sudo runs, which
            # fails when a previous root-daemon start left a root-owned log.
            #
            # The background sudo process itself must also be detached from
            # SSH stdio. If sudo keeps the SSH stderr fd open while waiting
            # on the daemon, the remote shell can finish but the controller's
            # ssh process still waits until subprocess.run(timeout=30) fires.
            daemon_cmd = "sudo -n sh -c " + shlex.quote(
                f"exec {daemon_exec_cmd} </dev/null >>{shlex.quote(log_path)} 2>&1"
            )
            daemon_prefix = "sudo -n true || exit $?; "
            daemon_redirect = " </dev/null >/dev/null 2>&1"
        else:
            daemon_cmd = daemon_exec_cmd
            daemon_prefix = ""
            daemon_redirect = f" </dev/null >>{shlex.quote(log_path)} 2>&1"

        start_cmd = (
            f"{daemon_prefix}setsid {daemon_cmd}{daemon_redirect} &"
            f" for i in 1 2 3 4 5; do"
            f"   test -S {shlex.quote(remote_socket)} && exit 0;"
            f"   sleep 0.1;"
            f" done;"
            f" echo 'timeout waiting for socket' >&2;"
            f" {_remote_fs_diag_cmd(socket_dir, log_path)}"
            f" exit 1"
        )
        rc, stdout, stderr = self._run_bootstrap_ssh_command(
            host, user, port, start_cmd, control_socket=control_socket)
        if rc != 0:
            hint = _remote_fs_hint(socket_dir, stderr)
            summary = f"{hint}\n" if hint else ""
            raise AnsibleConnectionFailure(
                f"fastagent: failed to start daemon on {host}: {summary}"
                f"rc={rc}\nstdout: {stdout}\nstderr: {stderr}"
            )
        display.vvv(f"FASTAGENT: daemon started at {remote_socket}", host=host)

    def _retire_stale_forwarder(self, local_socket: str, remote_socket: str, host: str) -> None:
        """Stop our dedicated SSH master and let existing channels drain.

        OpenSSH's `-O stop` removes its control listener and, with -N,
        exits once the remaining channels close. Unlinking local_socket
        afterward prevents new clients reaching the retiring listener.
        Unlike SIGTERM, this preserves RPCs already using the tunnel.
        A failed retirement must never orphan a listener by unlinking it.
        A forwarder without a control socket is handled by
        _replace_unmanaged_forwarder.
        """
        control_socket = local_socket + ".ctl"
        if not os.path.lexists(control_socket):
            self._replace_unmanaged_forwarder(local_socket, remote_socket, host)
            return

        ssh_executable = self.get_option("ssh_executable") or "ssh"
        # -O never opens a new SSH connection. Ignore ssh_config so its
        # forwards/Match commands cannot affect this local control request.
        cmd = [ssh_executable, "-F", "none", "-S", control_socket, "-O", "stop", host]
        try:
            info = os.lstat(control_socket)
            if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise AnsibleConnectionFailure(
                    f"fastagent: unsafe SSH control socket {control_socket}; "
                    "preserving socket and refusing to start a replacement tunnel"
                )
            result = subprocess.run(cmd, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise AnsibleConnectionFailure(
                f"fastagent: cannot retire SSH forwarder at {control_socket}: {e}; "
                "preserving socket and refusing to start a replacement tunnel"
            ) from e
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            raise AnsibleConnectionFailure(
                f"fastagent: cannot retire SSH forwarder at {control_socket} "
                f"(ssh exit {result.returncode}): {stderr}; preserving socket "
                "and refusing to start a replacement tunnel"
            )
        display.vvv("FASTAGENT: retiring local SSH forwarder; active RPCs may finish", host=host)

    def _replace_unmanaged_forwarder(self, local_socket: str, remote_socket: str, host: str) -> None:
        """Clear the way for a new tunnel when local_socket has no `.ctl`.

        Two kinds of forwarder have no control socket: one started by a
        plugin older than the `.ctl` sockets, and one whose `.ctl` was
        deleted by /tmp's age-based cleanup (see
        _refresh_tunnel_timestamps). Neither can be told to drain.

        Returns when nothing listens at local_socket, or after stopping a
        forwarder that is proven both dead and ours:
          - a Hello through it is accepted and then closed or reset with no
            reply, which is what OpenSSH does when the remote socket is
            gone. Silence proves nothing: a slow link looks the same.
          - exactly one process of this user, running ssh_executable with
            `-N ... -L local_socket:remote_socket`, holds the listener the
            pathname names now (socket diagnostics, not the PID file or
            the name alone), and it has no open connection.
        It is stopped with SIGTERM through a pidfd, so a reused PID is
        never signalled. Anything short of that proof raises, naming the
        process when one was found, and preserves the socket.
        """
        control_socket = local_socket + ".ctl"
        outcome, detail = ssh_forwarders.probe(local_socket, AGENT_VERSION, _TUNNEL_PROBE_TIMEOUT)
        if outcome in (ssh_forwarders.ABSENT, ssh_forwarders.REFUSED):
            return
        if outcome == ssh_forwarders.ALIVE:
            raise AnsibleConnectionFailure(
                f"fastagent: SSH listener at {local_socket} has no control socket "
                f"{control_socket} but its daemon answers; preserving socket and "
                "refusing to start a replacement tunnel. Retry; if this repeats, stop "
                "that tunnel after its active tasks finish. See README's SSH tunnel "
                "cleanup instructions."
            )

        forward = f"{local_socket}:{remote_socket}"
        if outcome == ssh_forwarders.DEAD:
            state = (f"is dead end to end ({detail}; nothing answers at {remote_socket}) "
                     f"and has no control socket {control_socket}")
        else:
            state = (f"has no control socket {control_socket} and gave {detail}; it may "
                     "be slow rather than dead, so fastagent will not stop it")
        prefix = f"fastagent: SSH forwarder at {local_socket} {state}"
        if not ssh_forwarders.supported():
            raise AnsibleConnectionFailure(
                f"{prefix}. This controller cannot identify its owner. Stop the ssh "
                f"process started with -L {forward} (pgrep -f -- '-L {forward}') and retry."
            )

        def owners() -> list[dict]:
            try:
                return self._forwarder_owners(local_socket, remote_socket)
            except (OSError, RuntimeError) as e:
                raise AnsibleConnectionFailure(
                    f"{prefix}. Cannot identify its owner: {e}. Stop the ssh process "
                    f"started with -L {forward} (pgrep -f -- '-L {forward}') and retry."
                ) from e

        def vanished(pid: int) -> None:
            # The owner exited or stopped holding the pathname while we
            # looked. Go ahead only if nothing listens there any more.
            if ssh_forwarders.probe(local_socket, AGENT_VERSION, _TUNNEL_PROBE_TIMEOUT)[0] in (
                    ssh_forwarders.ABSENT, ssh_forwarders.REFUSED):
                return
            raise AnsibleConnectionFailure(
                f"{prefix}. Its owner, ssh pid {pid}, changed while fastagent was "
                "checking it; preserving the socket. Retry.")

        found = owners()
        if not found:
            raise AnsibleConnectionFailure(
                f"{prefix}. Preserving it: no ssh process of this user started with "
                f"-N -L {forward} holds that listener. Find its owner with "
                f"`ss -xlp src {local_socket}`, stop it, and retry."
            )
        if len(found) > 1:
            pids = ", ".join(str(row["pid"]) for row in found)
            raise AnsibleConnectionFailure(
                f"{prefix}. Preserving it: processes {pids} all hold that listener. "
                "Stop them after their tasks finish, then retry."
            )
        row = found[0]
        pid = row["pid"]
        if outcome != ssh_forwarders.DEAD:
            raise AnsibleConnectionFailure(
                f"{prefix}. Its owner is ssh pid {pid}. If no play is using it, stop "
                f"it with `kill {pid}` and retry."
            )
        expected = self._ssh_executable_path()
        if row["executable"] != expected:
            raise AnsibleConnectionFailure(
                f"{prefix}. Preserving it: pid {pid} holds that listener but runs "
                f"{row['executable']}, not {expected}. Stop it with `kill {pid}` if it "
                "is the old tunnel, then retry."
            )
        deadline = time_mod.monotonic() + _FORWARDER_IDLE_WAIT
        while row["active"]:
            # Another fork's connect may be in flight through the dead
            # forward; it closes at once. Anything longer is preserved.
            if time_mod.monotonic() >= deadline:
                raise AnsibleConnectionFailure(
                    f"{prefix}. Preserving it: its owner, ssh pid {pid}, still has "
                    f"{len(row['active'])} open Unix connection(s). Once no play uses "
                    f"it, stop it with `kill {pid}` and retry."
                )
            time_mod.sleep(0.1)
            row = next((r for r in owners() if r["pid"] == pid), None)
            if row is None:
                vanished(pid)
                return
        self._terminate_forwarder(row, prefix, owners, vanished, local_socket, remote_socket, host)

    def _ssh_executable_path(self) -> str:
        ssh_executable = self.get_option("ssh_executable") or "ssh"
        return os.path.realpath(shutil.which(ssh_executable) or ssh_executable)

    def _forwarder_owners(self, local_socket: str, remote_socket: str) -> list[dict]:
        """Processes running our exact forward that hold local_socket's listener."""
        rows = ssh_forwarders.scan(
            lambda argv: ssh_forwarders.exact_forwarding_path(argv, local_socket, remote_socket))
        return [row for row in rows if row["current"]]

    def _terminate_forwarder(self, row: dict, prefix: str, owners, vanished,
                             local_socket: str, remote_socket: str, host: str) -> None:
        pid = row["pid"]
        remedy = f"Stop it with `kill {pid}` and retry."
        try:
            pidfd = os.pidfd_open(pid)
        except ProcessLookupError:
            vanished(pid)
            return
        except (AttributeError, OSError) as e:
            raise AnsibleConnectionFailure(
                f"{prefix}. Cannot pin its owner, ssh pid {pid}: {e}. {remedy}") from e
        try:
            # Recheck now that the pidfd pins this process: a PID reused
            # before pidfd_open fails this check, and one reused after it
            # makes the signal fail instead of reaching another process.
            again = next((r for r in owners() if r["pid"] == pid), None)
            if (again is None or again["active"]
                    or again["executable"] != row["executable"]):
                raise AnsibleConnectionFailure(
                    f"{prefix}. Its owner, ssh pid {pid}, changed while fastagent was "
                    f"checking it; preserving it. {remedy}")
            display.warning(
                f"fastagent: stopping SSH forwarder pid {pid} for {local_socket}: it has "
                f"no control socket and nothing answers at {remote_socket}. "
                "Starting a new tunnel.")
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            except ProcessLookupError:
                vanished(pid)
                return
            except (AttributeError, OSError) as e:
                raise AnsibleConnectionFailure(
                    f"{prefix}. Cannot signal its owner, ssh pid {pid}: {e}. {remedy}") from e
            poller = select.poll()
            poller.register(pidfd, select.POLLIN)
            if not poller.poll(int(_FORWARDER_EXIT_TIMEOUT * 1000)):
                raise AnsibleConnectionFailure(
                    f"{prefix}. Its owner, ssh pid {pid}, did not exit within "
                    f"{_FORWARDER_EXIT_TIMEOUT:g}s of SIGTERM. Stop it with "
                    f"`kill -KILL {pid}` and retry.")
        finally:
            os.close(pidfd)
        display.vvv(f"FASTAGENT: stopped dead SSH forwarder pid {pid}", host=host)

    def _ensure_ssh_forwarding(
        self,
        host: str,
        user: str | None,
        port: int | None,
        local_socket: str,
        remote_socket: str,
    ) -> None:
        """Start a background SSH session that forwards local_socket to remote_socket."""
        # Retirement runs under the setup lock. A successful stop drains
        # active channels; removing the pathname prevents new connections
        # to the old listener. On failure leave it reachable and report it.
        self._retire_stale_forwarder(local_socket, remote_socket, host)
        if os.path.exists(local_socket):
            os.remove(local_socket)

        ssh_executable = self.get_option("ssh_executable") or "ssh"
        control_socket = local_socket + ".ctl"
        # SSH uses the first value for -o options. These must precede
        # ssh_args to isolate this tunnel from the user's shared masters.
        cmd = [ssh_executable,
               "-o", "ControlMaster=yes",
               "-o", "ControlPersist=no",
               "-o", "ExitOnForwardFailure=yes"]

        ssh_args = self.get_option("ssh_args")
        if ssh_args:
            cmd.extend(shlex.split(ssh_args))

        private_key = self.get_option("private_key")
        if private_key:
            cmd.extend(["-o", f"IdentityFile={private_key}"])

        if user:
            cmd.extend(["-o", f"User={user}"])
        if port:
            cmd.extend(["-o", f"Port={port}"])

        # -f: go to background after authentication
        # -N: no remote command
        # -L: forward local Unix socket to remote Unix socket
        cmd.extend([
            "-S", control_socket, "-f", "-N",
            "-L", f"{local_socket}:{remote_socket}",
            host,
        ])

        display.vvv(f"FASTAGENT: starting SSH forwarding: {' '.join(cmd)}", host=host)

        result = subprocess.run(cmd, capture_output=True, timeout=30)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")
            if "address already in use" in stderr.lower():
                # Defense in depth: _local_socket_setup_lock should
                # prevent two of our own processes from racing this
                # bind, but something outside that lock can still win it
                # — a forwarder left by a pre-fix fastagent build, or a
                # process that gave up waiting for the lock after its
                # timeout. Rather than fail the task, give the winner's
                # socket a few short chances to answer a Hello before
                # giving up on it.
                display.vvv(
                    f"FASTAGENT: forwarding bind raced another process, "
                    f"retrying local socket probe", host=host,
                )
                for attempt in range(3):
                    if self._try_local_socket(local_socket, host):
                        return
                    if attempt < 2:
                        time_mod.sleep(0.2)
            hint = ""
            if any(msg in stderr.lower() for msg in _FS_FULL_MESSAGES):
                hint = _local_fs_hint(os.path.dirname(local_socket))
            raise AnsibleConnectionFailure(
                f"fastagent: SSH forwarding failed: {stderr}{hint}"
            )

        # Wait for the local socket to appear.
        for _ in range(10):
            if os.path.exists(local_socket) and os.path.exists(control_socket):
                display.vvv(f"FASTAGENT: SSH forwarding established", host=host)
                return
            time_mod.sleep(0.05)

        raise AnsibleConnectionFailure(
            f"fastagent: SSH forwarding or control socket did not appear: "
            f"{local_socket}, {control_socket}"
        )

    def exec_command(
        self,
        cmd: str,
        in_data: bytes | None = None,
        sudoable: bool = True,
    ) -> tuple[int, bytes, bytes]:
        super().exec_command(cmd, in_data=in_data, sudoable=sudoable)

        # Become is handled by the agent: when set_become_plugin
        # recorded that the task is using become, we ask the agent to
        # run the command as the task's become_user via the Exec RPC's
        # become_user field. Ansible's own ActionBase wrap is
        # suppressed by our set_become_plugin override (self.become is
        # an _AgentHandledBecome whose build_become_command is a no-op),
        # so `cmd` here is the raw module invocation with no `sudo -u X`
        # prefix.
        #
        # become_user is read from self._play_context.become_user,
        # which ansible templates from the task before handing the
        # play_context to the connection; the become plugin itself
        # is not a reliable source here (see set_become_plugin for
        # the full explanation).
        #
        # become_user=root is treated as "no wrap needed" because the
        # daemon already runs as root when become is in effect;
        # wrapping with `sudo -u root` would be a no-op fork+exec per
        # RPC.
        #
        # sudoable=False is Ansible's hint that a particular command is
        # connection-layer plumbing (e.g. making an ~/.ansible/tmp dir)
        # and should run as the ssh user rather than the become target,
        # so files in the ssh user's home don't end up root-owned.
        become_user = self.get_become_user()
        if become_user is not None and not sudoable:
            become_user = self.get_option("remote_user") or None

        stdin_data = None
        if in_data is not None:
            stdin_data = in_data.decode("utf-8", errors="surrogateescape")

        try:
            result = self._usable_agent_client().exec(
                cmd_string=cmd,
                use_shell=True,
                stdin=stdin_data,
                # Pass in_data through verbatim. The agent's default of
                # appending a newline is a convenience for direct RPC callers;
                # for connection-plugin traffic (especially pipelined module
                # payloads) we must not mutate the bytes Ansible handed us.
                stdin_add_newline=False,
                become_user=become_user,
            )
        except IOError as e:
            return (1, b"", to_bytes(f"fastagent exec_command failed: {e}"))
        except FastAgentError as e:
            return (1, b"", to_bytes(str(e)))

        stdout = to_bytes(result.get("stdout", ""))
        stderr = to_bytes(result.get("stderr", ""))
        rc = result.get("rc", 0)
        return (rc, stdout, stderr)

    def put_file(self, in_path: str, out_path: str) -> None:
        super().put_file(in_path, out_path)

        if not os.path.exists(in_path):
            raise AnsibleFileNotFound(f"file not found: {in_path}")

        display.vvv(f"FASTAGENT: put_file {in_path} -> {out_path}", host=self.get_option("host"))

        with open(in_path, "rb") as f:
            data = f.read()

        content_b64 = base64.b64encode(data).decode("ascii")

        # Set ownership to the connecting user so files in ~/.ansible/tmp/
        # aren't owned by root.
        remote_user = self.get_option("remote_user")

        try:
            self._usable_agent_client().write_file(
                dest=out_path,
                content=content_b64,
                owner=remote_user,
                group=remote_user,
            )
        except (FastAgentError, IOError) as e:
            raise AnsibleConnectionFailure(f"fastagent put_file failed: {e}")

    def fetch_file(self, in_path: str, out_path: str) -> None:
        super().fetch_file(in_path, out_path)

        display.vvv(f"FASTAGENT: fetch_file {in_path} -> {out_path}", host=self.get_option("host"))

        try:
            result = self._usable_agent_client().read_file(in_path)
        except (FastAgentError, IOError) as e:
            raise AnsibleConnectionFailure(f"fastagent fetch_file failed: {e}")

        data = base64.b64decode(result["content"])
        out_dir = os.path.dirname(out_path)
        if out_dir and not os.path.exists(out_dir):
            os.makedirs(out_dir)
        with open(out_path, "wb") as f:
            f.write(data)

    def _usable_agent_client(self) -> FastAgentClient:
        """Return the agent client, reconnecting first if its stream broke.

        ansible-core's ensure_connect (run by super().exec_command() and
        friends) only reconnects when _connected is False, which a broken
        stream leaves True. Without this, one failed request, such as a
        loop item interrupted by a dead forwarder, would fail every later
        request in the same worker with "RPC stream is unusable".
        """
        if self._agent_client is None or self._agent_client.broken:
            self._connect()
        return self._agent_client

    def close(self) -> None:
        # Close the local socket connection. The SSH forwarding session and
        # remote daemon both stay alive for the next task.
        if self._socket is not None:
            display.vvv("FASTAGENT: closing socket", host=self.get_option("host"))
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None
            self._agent_client = None
        self._connected = False

    def reset(self) -> None:
        self.close()
        self._connect()

    def _build_ssh_command(
        self,
        host: str,
        user: str | None,
        port: int | None,
        remote_cmd: str,
    ) -> list[str]:
        """Build configured SSH arguments, also used for connection identity.

        This builder describes configured connection options only. Bootstrap
        sessions select their control socket with a separate helper.
        """
        ssh_executable = self.get_option("ssh_executable") or "ssh"
        cmd = [ssh_executable]

        ssh_args = self.get_option("ssh_args")
        if ssh_args:
            cmd.extend(shlex.split(ssh_args))

        private_key = self.get_option("private_key")
        if private_key:
            cmd.extend(["-o", f"IdentityFile={private_key}"])

        if user:
            cmd.extend(["-o", f"User={user}"])
        if port:
            cmd.extend(["-o", f"Port={port}"])

        # Disable pseudo-terminal allocation (we want raw stdio).
        cmd.append("-T")

        cmd.append(host)
        cmd.append(remote_cmd)

        return cmd

    def _build_bootstrap_ssh_command(
        self,
        host: str,
        user: str | None,
        port: int | None,
        remote_cmd: str,
        *,
        control_socket: str,
    ) -> list[str]:
        """Open a session through an existing master, with no fresh transport.

        The caller supplies the control socket; this helper never stores it
        on the connection or owns the master's lifecycle. Keep the regular
        SSH builder independent so identity calculation cannot change during
        bootstrap, including while recovering a stale tunnel.
        """
        cmd = self._build_ssh_command(host, user, port, remote_cmd)
        # First -o wins: refuse to create a new transport if the master dies.
        cmd[1:1] = ["-o", "ControlMaster=no", "-o", "ProxyCommand=false"]
        # Last -S wins, overriding any shared user master in ssh_args.
        cmd[-2:-2] = ["-S", control_socket]
        return cmd

    def _run_bootstrap_ssh_command(
        self,
        host: str,
        user: str | None,
        port: int | None,
        remote_cmd: str,
        *,
        control_socket: str,
    ) -> tuple[int, str, str]:
        """Run through the bootstrap master and return (rc, stdout, stderr)."""
        ssh_cmd = self._build_bootstrap_ssh_command(
            host, user, port, remote_cmd, control_socket=control_socket)
        result = subprocess.run(
            ssh_cmd,
            capture_output=True,
            timeout=30,
        )
        return (
            result.returncode,
            result.stdout.decode("utf-8", errors="replace"),
            result.stderr.decode("utf-8", errors="replace"),
        )

    def _detect_remote_arch(
        self,
        host: str,
        user: str | None,
        port: int | None,
        *,
        control_socket: str,
    ) -> str:
        """Detect the remote host's architecture."""
        rc, stdout, stderr = self._run_bootstrap_ssh_command(
            host, user, port, "uname -m", control_socket=control_socket)
        if rc != 0:
            raise AnsibleConnectionFailure(
                f"fastagent: failed to detect remote arch: {stderr}"
            )
        uname = stdout.strip()
        arch_map = {
            "x86_64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
        }
        arch = arch_map.get(uname)
        if arch is None:
            raise AnsibleConnectionFailure(
                f"fastagent: unsupported remote architecture: {uname}"
            )
        display.vvv(f"FASTAGENT: detected remote arch: {uname} -> {arch}", host=host)
        return arch

    def _ensure_agent_deployed(
        self,
        host: str,
        user: str | None,
        port: int | None,
        remote_path: str,
        arch: str,
        *,
        control_socket: str,
    ) -> None:
        """Upload agent binary if not already present with the correct version."""
        # Check if the correct version is already deployed.
        rc, stdout, _ = self._run_bootstrap_ssh_command(
            host, user, port,
            f"{shlex.quote(remote_path)} --version 2>/dev/null || true",
            control_socket=control_socket,
        )
        # `fastagent --version` prints "fastagent <version>". Match it
        # exactly: a substring test accepted any agent whose version
        # contains ours, such as a development build of this release.
        if rc == 0 and stdout.split() == ["fastagent", AGENT_VERSION]:
            display.vvv("FASTAGENT: agent already deployed", host=host)
            return

        # Find local binary (or download a prebuilt one).
        local_binary = self._find_local_binary(arch)
        if local_binary is None:
            raise AnsibleConnectionFailure(
                f"fastagent: cannot find local agent binary for linux-{arch} "
                f"and fastagent_download_url is empty. Build from source with "
                f"`make build` or set fastagent_local_agent_dir."
            )

        display.vvv(f"FASTAGENT: uploading {local_binary} -> {remote_path}", host=host)

        # Stream the binary through the same dedicated master as every
        # bootstrap probe. Preserve configured SSH arguments, with the
        # bootstrap helper explicitly selecting our control socket. A
        # separate scp invocation would need each option translated for
        # scp, and used to get only -i and -P.
        size = os.path.getsize(local_binary)
        remote_cmd = (
            f"sh -c {shlex.quote(_INSTALL_AGENT_SCRIPT)} sh "
            f"{shlex.quote(remote_path)} {size}"
        )
        ssh_cmd = self._build_bootstrap_ssh_command(
            host, user, port, remote_cmd, control_socket=control_socket)
        with open(local_binary, "rb") as stdin:
            result = subprocess.run(
                ssh_cmd, stdin=stdin, capture_output=True, timeout=120,
            )
        if result.returncode != 0:
            raise AnsibleConnectionFailure(
                f"fastagent: agent upload to {remote_path} failed "
                f"(ssh exit {result.returncode}): "
                f"{result.stderr.decode('utf-8', errors='replace').strip()}"
            )

        display.vvv("FASTAGENT: agent deployed successfully", host=host)

    def _find_local_binary(self, arch: str) -> str | None:
        """Find or download the local agent binary for the given architecture.

        Resolution order:
        1. fastagent_local_agent_dir (explicit override)
        2. ~/.ansible/fastagent/ (canonical cache — also where downloads land)
        3. tmp/ next to the repo root (for in-repo development builds)
        4. Download from fastagent_download_url if set
        """
        binary_name = f"fastagent-linux-{arch}"
        versioned_name = f"fastagent-{AGENT_VERSION}-linux-{arch}"

        # Check explicit config.
        local_dir = self.get_option("local_agent_dir")
        if local_dir:
            local_dir = os.path.expanduser(local_dir)
            for name in (versioned_name, binary_name):
                path = os.path.join(local_dir, name)
                if os.path.isfile(path):
                    return path

        # Check ~/.ansible/fastagent/ (canonical cache location).
        cache_dir = os.path.join(os.path.expanduser("~"), ".ansible", "fastagent")
        for name in (versioned_name, binary_name):
            path = os.path.join(cache_dir, name)
            if os.path.isfile(path):
                return path

        # Check tmp/ at the repo root (for in-repo development builds).
        # __file__ is plugins/connection/fastagent.py, so go up three levels.
        repo_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        for subdir in ("tmp", "build"):
            path = os.path.join(repo_root, subdir, binary_name)
            if os.path.isfile(path):
                return path

        # Fall back to downloading a pre-built binary from the configured URL.
        return self._download_binary(arch, cache_dir, versioned_name)

    def _download_binary(
        self, arch: str, cache_dir: str, versioned_name: str
    ) -> str | None:
        """Download the agent binary from the configured release URL.

        Returns the path to the cached binary on success, None on failure or
        when auto-download is disabled.

        Uses curl in a subprocess instead of urllib to avoid SSL crashes in
        Ansible's forked worker processes (macOS fork + SSL is unsafe).
        """
        url_template = self.get_option("download_url")
        if not url_template:
            return None

        url = url_template.format(version=AGENT_VERSION, arch=arch)
        dest_path = os.path.join(cache_dir, versioned_name)

        display.v(
            f"FASTAGENT: downloading agent binary from {url} -> {dest_path}",
        )

        try:
            os.makedirs(cache_dir, exist_ok=True)
        except OSError as exc:
            display.warning(
                f"fastagent: could not create cache dir {cache_dir}: {exc}"
            )
            return None

        # Write to a temp file in the same directory so the final rename is
        # atomic even if another process is racing us.
        tmp_fd, tmp_path = None, None
        try:
            tmp_fd, tmp_path = tempfile.mkstemp(
                prefix=f".{versioned_name}.", dir=cache_dir
            )
            os.close(tmp_fd)
            tmp_fd = None

            result = subprocess.run(
                [
                    "curl",
                    "--silent", "--show-error",
                    "--fail",
                    "--location",
                    "--output", tmp_path,
                    "--user-agent", f"fastagent/{AGENT_VERSION}",
                    "--max-time", "120",
                    url,
                ],
                capture_output=True,
                timeout=130,
            )
            if result.returncode != 0:
                stderr = result.stderr.decode("utf-8", errors="replace").strip()
                raise AnsibleConnectionFailure(
                    f"fastagent: download of {url} failed (curl exit {result.returncode}): "
                    f"{stderr}"
                )

            # Sanity check: the binary should be at least 1 MB.
            file_size = os.path.getsize(tmp_path)
            if file_size < 1_000_000:
                raise AnsibleConnectionFailure(
                    f"fastagent: downloaded file is suspiciously small "
                    f"({file_size} bytes) from {url}"
                )

            os.chmod(tmp_path, 0o755)
            os.replace(tmp_path, dest_path)
            tmp_path = None
            display.v(f"FASTAGENT: cached agent binary at {dest_path}")
            return dest_path
        except AnsibleConnectionFailure:
            raise
        except Exception as exc:
            raise AnsibleConnectionFailure(
                f"fastagent: failed to download agent binary from {url}: {exc}. "
                f"Build from source with `make build` or set "
                f"fastagent_local_agent_dir to a directory containing "
                f"{versioned_name}."
            )
        finally:
            if tmp_fd is not None:
                try:
                    os.close(tmp_fd)
                except OSError:
                    pass
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
