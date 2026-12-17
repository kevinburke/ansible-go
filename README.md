# fastagent

A drop-in Ansible accelerator. Replace your remote execution path with a
persistent Go agent and cut playbook run times.

```
SSH + pipelining (baseline):  133s
fastagent (overrides firing): 34s      (~75% faster, 3.9x)
```

Measured on a converged 250-task playbook (stat, file, copy, command, shell,
apt, systemd; every task "ok", with become) against a host 59 ms away over
Tailscale. Median of 5 alternating runs each, with fastagent 0.11.2 and
Ansible 2.21.4; ranges were 132-137s and 33-36s. Reproduce with
`scripts/bench/bench.sh HOST`. Speedup grows with task count, network latency,
and number of changed tasks. On a fast LAN with mostly-converged ("ok") tasks
the gap is smaller: the floor is set by Ansible's own per-task Python overhead
(~50ms per task, measured on an earlier version), not the connection plugin.

The speedup comes from **action plugin overrides** that replace Python module
transfer with direct Go RPCs for common modules (`command`, `shell`, `copy`,
`file`, `stat`, `slurp`, `apt`, `systemd`). For the overrides to fire, the
`kevinburke.fastagent` plugin paths must be wired into Ansible's module
resolution — see [Wire up the override routing](#wire-up-the-override-routing).
Without that step, fastagent is roughly the same speed as plain SSH (or
slightly slower — the persistent daemon adds a hop without offsetting Python
startup).

Fastagent keeps standard Ansible YAML, inventory, variables, and templating
unchanged. It substitutes a faster execution engine underneath using supported
Ansible extension points (connection plugin and action plugin overrides).

## Requirements

**Controller** (the machine running `ansible-playbook`):

- Ansible 2.12 or newer
- Python 3.8 or newer
- `ssh` and `curl` (`curl` is used to download the agent binary on first use;
  not needed if you build from source)
- Network access to `github.com` for the first-time agent download (or a
  locally built binary — see [Building from source](#building-from-source))

**Remote hosts** (the machines being managed):

- Linux on `amd64` or `arm64`
- Works on glibc and musl distros (Debian, Ubuntu, RHEL/Rocky/Alma, Fedora,
  Amazon Linux, Alpine) — the agent is a statically linked Go binary, no libc
  dependency
- `sudo` access for the connecting user, since the agent runs as root to
  handle privilege escalation
- `systemd` is only required if you use the `systemd` action plugin override;
  everything else is independent of init system

The agent binary is ~5 MB and is uploaded to `~/.ansible/fastagent/` on the
remote host on first run. It auto-exits after 1 hour of inactivity.

## Install

### Option A — From Ansible Galaxy (recommended)

```bash
ansible-galaxy collection install kevinburke.fastagent
```

### Option B — Via `requirements.yml` (recommended for teams)

Add to your playbook repo's `requirements.yml`:

```yaml
collections:
  - name: kevinburke.fastagent
```

Install:

```bash
ansible-galaxy collection install -r requirements.yml
```

### Option C — From a Git tag

```bash
ansible-galaxy collection install \
    git+https://github.com/kevinburke/ansible-go.git,v0.3.3
```

This pulls the collection straight from this repo at a specific tag.
Useful if you want to pin to an exact commit.

After install, the connection plugin auto-downloads the prebuilt Linux agent
binary from GitHub Releases on first use and caches it under
`~/.ansible/fastagent/` on the controller. **No Go toolchain required.**

## Enable it on a host

In your inventory, set the connection on the hosts you want to accelerate.
The connection name is the FQCN `kevinburke.fastagent.fastagent`.

YAML inventory:

```yaml
all:
  children:
    fastagent_canary:
      hosts:
        web1.example.com:
        web2.example.com:
      vars:
        ansible_connection: kevinburke.fastagent.fastagent
        ansible_user: deploy
```

Or INI:

```ini
[fastagent_canary]
web1.example.com
web2.example.com

[fastagent_canary:vars]
ansible_connection=kevinburke.fastagent.fastagent
ansible_user=deploy
```

Set `ansible_user` explicitly when the play uses `become`, even if
`~/.ssh/config` already sets `User` for the host. Ansible never sees the SSH
config's user, and the root daemon needs to know which account may connect to
its socket. Without it, fastagent stops with an error naming the host.

Or via `group_vars/`:

```yaml
# group_vars/fastagent_canary.yml
ansible_connection: kevinburke.fastagent.fastagent
```

**Avoid setting `ansible_connection` in a `group_vars/` file that test
playbooks load via `vars_files`.** Ansible variable precedence means a
`vars_files` entry overrides the play-level `connection: local` keyword,
causing fastagent to try SSHing into localhost. If your tests load
`group_vars/all.yml` this way, set `ansible_connection` in the inventory
file's `[all:vars]` section instead — inventory variables don't leak into
`vars_files` includes.

For a first rollout, put **one or two non-critical hosts** in a `fastagent_canary`
group and leave the rest of your fleet alone — they'll keep using the default
SSH connection. Expand the group as you build confidence. See
[Disabling fastagent](#disabling-fastagent) for the escape hatch.

## Verify it works

Smoke test from the controller:

```bash
ansible fastagent_canary -m ping -vvv
```

Look for these things in the output:

1. `FASTAGENT:` log lines showing the bootstrap sequence (binary upload → daemon
   start → SSH socket forwarding up). These appear on the **first** task only.
2. `pong` in the result — the daemon is up and answering RPCs.
3. The first task takes a few seconds longer than usual because of the
   bootstrap. From the second task onward, latency drops sharply.

To time the difference end-to-end on a real playbook, use the `profile_tasks`
callback:

```bash
ANSIBLE_STDOUT_CALLBACK=profile_tasks \
    ansible-playbook -i inventory site.yml --limit fastagent_canary
```

Compare against the same playbook run without the connection override.

## Wire up the override routing (required for speedup)

**This step is required.** Without it, fastagent's action overrides never
fire, and you'll see roughly the same wall-clock time as plain SSH (with
some extra hop overhead). The persistent connection alone doesn't help
because Ansible's native SSH ControlMaster already provides connection
reuse.

Once installed as a collection, Ansible's resolver maps unqualified module
names like `command:` to `ansible.builtin.command` — *not* to our
`kevinburke.fastagent.command`. So the action plugin override never gets
selected. You need to point Ansible at our plugin directories explicitly.

### Recommended: legacy action_plugins path in `ansible.cfg` (one line, fleet-wide)

```ini
[defaults]
action_plugins = ~/.ansible/collections/ansible_collections/kevinburke/fastagent/plugins/action

[ssh_connection]
pipelining = True
```

This places fastagent's action plugins into Ansible's `ansible.legacy`
namespace, which is searched **before** `ansible.builtin` for unqualified
names. Every task — including tasks inside roles — picks up the override
automatically. No per-play or per-role changes needed.

`pipelining = True` is independently important: without it, every
non-overridden module pays an extra `put_file` round-trip per task. The
fastagent connection plugin honors this setting just like the SSH plugin.

#### Do NOT also set `library = .../fastagent/plugins/modules`

Earlier versions of this guide recommended pairing `action_plugins = …`
with `library = …/fastagent/plugins/modules` to put fastagent's module
shims on the legacy module search path too. **Do not do this.** The
files under `plugins/modules/` are refusal shims whose only job is to
error out if someone dispatches them directly instead of through the
action plugin. Ansible-core's action plugins internally call
`_execute_module(module_name="ansible.legacy.stat" / "copy" / "file", …)`
(for example: `unarchive` stats `dest/` that way before extracting;
`template` renders and then dispatches through `ansible.legacy.copy`).
Those calls resolve through the legacy `library` path before falling
back to `ansible.builtin`. If fastagent's shims are on that path, every
affected core action plugin fails with:

```
kevinburke.fastagent.<name> shim was invoked directly. The action
plugin override should have handled this task. Fallbacks must pass
module_name='ansible.builtin.<name>' to _execute_module().
```

Leaving `library` unset lets `ansible.legacy.*` fall through to
`ansible.builtin.*` while the `action_plugins` path above still gives
you the unqualified-name shadowing fastagent depends on.

#### One-shot install snippet

If you'd rather not hand-edit `ansible.cfg`, run this once from the root
of your playbook repo. It installs the collection and idempotently appends
the stanza so re-running the snippet is a no-op:

```bash
ansible-galaxy collection install kevinburke.fastagent

grep -q 'kevinburke/fastagent/plugins/action' ansible.cfg 2>/dev/null || \
cat >> ansible.cfg <<'EOF'

[defaults]
action_plugins = ~/.ansible/collections/ansible_collections/kevinburke/fastagent/plugins/action

[ssh_connection]
pipelining = True
EOF
```

The path assumes the default `ansible-galaxy` install location
(`~/.ansible/collections/`). If you set `ANSIBLE_COLLECTIONS_PATH` or use
`ansible-galaxy collection install -p <dir>` to install somewhere else,
adjust the path accordingly — it needs to point at
`<install-root>/ansible_collections/kevinburke/fastagent/plugins/action`.

### Alternative: per-play and per-role `collections:` keyword

If you'd rather stay collection-pure (no legacy paths), declare the
collection at every level:

```yaml
- hosts: web
  collections:
    - kevinburke.fastagent
  roles:
    - common_hardening
```

```yaml
# roles/common_hardening/meta/main.yml
collections:
  - kevinburke.fastagent
```

Both are required: the play-level `collections:` keyword does **not**
propagate into tasks inside roles. Each role that runs overridden modules
needs its own `meta/main.yml` declaration. This is invasive in large
playbooks, which is why we recommend the legacy-paths approach.

### Module name forms

```yaml
# Fast — override fires (with either setup approach above):
- command: uptime

# Fast — override fires (FQCN bypasses the resolution dance):
- kevinburke.fastagent.command: uptime

# No speedup — Ansible resolves directly to builtin, our override never sees it:
- ansible.builtin.command: uptime
```

To strip FQCN-prefixed module names back to unqualified in an existing
playbook:

```bash
find roles/ -name '*.yml' -exec \
    sed -i 's/ansible\.builtin\.\([a-z0-9_]*\):/\1:/g' {} +
```

Modules without an override (e.g. `git`, `user`, `cron`, `lineinfile`,
`community.general.ufw`) still work normally — they go through the standard
Ansible module path. Pipelining keeps the per-task overhead low for those,
but no Go RPC fast path exists. `template:` has its own small override:
Ansible's builtin template action renders locally and then invokes the
`copy` action plugin (which is overridden), and fastagent's template
action skips the remote tmp dir the builtin one makes but never uses.

## How it works

1. On first connect, the connection plugin uploads a small Go binary to the
   remote host and starts it as a persistent daemon on a Unix socket.
2. An SSH socket forwarding session bridges a local Unix socket to the remote
   daemon. This session persists across tasks.
3. Each Ansible task connects to the local socket (~1 ms), sends JSON-RPC
   requests to the daemon, and disconnects. No SSH process per task.
4. Action plugin overrides for common modules bypass Python module transfer
   entirely, sending RPCs directly to the daemon.

Tasks using modules without overrides still work normally through the
standard Ansible module execution path, at roughly the same speed as
plain SSH.

## What gets accelerated

| Module | Override | How |
|--------|----------|-----|
| `command`, `shell` | Action plugin | Exec RPC, no module transfer |
| `file` | Action plugin | File/Stat RPC |
| `stat` | Action plugin | Stat RPC |
| `slurp` | Action plugin | ReadFile RPC (absolute paths, base64 reads) |
| `copy`, `template` | Action plugin | One WriteFile RPC; the agent compares checksums |
| `apt` | Action plugin | Package RPC with dpkg cache |
| `systemd` | Action plugin | Service RPC |
| Everything else | Connection plugin | Persistent daemon + SSH forwarding |

The `slurp` override reuses ReadFile on existing agents. Relative or expanded
paths, `armor: false`, async tasks and unsupported privilege changes use
`ansible.builtin.slurp`. Read errors also fall back to preserve stock diagnostics.

The `apt` override includes two optimizations:

- **dpkg cache**: reads `/var/lib/dpkg/status` once, then skips `apt-get
  install` entirely for already-installed packages (map lookup instead of
  subprocess).
- **update_cache dedup**: tracks when `apt-get update` last ran; skips
  redundant updates within 60 seconds (configurable via `cache_valid_time`).

For the exact supported subset, fallback behavior, and current known gaps, see
[docs/compatibility.md](docs/compatibility.md). The current compatibility audit
baseline is `ansible-core 2.20.4`; the collection declares support for
Ansible `>=2.12.0`.

## Architecture

```
Controller                          Remote Host
+------------------+                +------------------+
| Ansible          |                | fastagent daemon |
|   |              |   SSH socket   |   (Go binary)    |
|   +-> local sock +---forwarding-->+   Unix socket    |
|       (~1ms)     |   (persists)   |   (persists)     |
+------------------+                +------------------+
```

- **Daemon**: persistent Go process on the remote host. Accepts JSON-RPC over
  a Unix socket. Handles Exec, Stat, ReadFile, WriteFile, File, Package,
  Service and EnsureFiles RPCs. Auto-exits after 1 hour idle.
- **Systemd**: the first Service RPC opens a D-Bus session to the existing
  system bus. The daemon reuses it across controller connections and closes
  it at shutdown. The Go systemd library uses separate persistent sockets for
  method calls and completion signals. Service requests execute sequentially,
  read fresh state, and wait for job completion unless `no_block` is explicit.
  `daemon_reload` uses the same session. D-Bus method replies have a
  30-second deadline; job waits retain systemd's configured timeouts. Errors
  never replay mutations, and a later request can reconnect. The host must have a running system bus.
- **SSH forwarding**: a dedicated `ssh -fN -L local.sock:remote.sock` master
  runs once per connection configuration and bridges the local and remote
  sockets. It persists across tasks and forks, with its own `<local socket>.ctl`
  control socket instead of the user's shared SSH ControlMaster.
- **Connection plugin**: on each task, connects to the local socket, sends
  RPCs, disconnects. First task starts SSH forwarding, then bootstraps the
  daemon through that SSH master's control socket. Architecture, home,
  version, readiness and startup probes, as well as binary uploads, reuse
  one authenticated transport even without a user-configured `ControlPath`.
- **Action plugins**: intercept common modules and send RPCs directly instead
  of transferring Python modules.

The first task includes this setup time, even for a cheap `stat`. With cached
facts, that cost moves from fact gathering to the next remote task. Privileged
and unprivileged tasks use separate tunnels. Bootstrap fails if its SSH master
disappears instead of silently opening another connection, and failed bootstrap
retires the tunnel while allowing any active channels to finish.

Socket names include a hash of the SSH arguments, controller UID, working
directory, authentication environment, agent path, version, and privilege
mode. Different SSH users, ports, keys, and proxy options get separate local
forwarders and remote daemon paths. The shorter names also support long
hostnames. Ansible's per-task `become_user` is still passed with each Exec RPC;
it does not change the daemon's identity.

The identity describes connection settings, not the contents of SSH config or
key files. Existing SSH sessions, including OpenSSH ControlMaster connections,
retain their authenticated state until closed. Editing credentials in place
does not force an existing session to reauthenticate.

Daemon startup is serialized by a lock file beside the socket. Keep that file
in place: removing a live lock file would allow a second starter to bypass it.
The daemon owns stale-socket cleanup, and bootstrap never kills other daemons.

The controller side has an analogous lock: setting up the local forwarding
socket (bootstrapping the daemon and starting `ssh -L`) is serialized per
socket by a `<local socket>.lock` file, so two Ansible forks that
`delegate_to` the same host at the same time don't race each other's `ssh -L`
bind. The loser waits on the lock (bounded, so a wedged holder can't hang
every fork forever) and then reuses the winner's connection. Keep this file
in place too, for the same reason.

### SSH tunnel cleanup

A failed local Hello triggers tunnel retirement under the socket setup lock.
Fastagent sends `ssh -F none -S <local socket>.ctl -O stop <host>` to its dedicated
master, then removes the forwarding socket pathname and starts a replacement.
OpenSSH stops accepting control requests and exits after existing forwarded
connections finish. Active RPCs retain their existing streams. Cleanup uses
OpenSSH itself and does not require `lsof`. A failed control request is a visible
connection error: fastagent preserves the socket and refuses to replace it.

A tunnel can also be missing its `.ctl` socket: one started by an older
plugin never had one, and systemd-tmpfiles' age-based cleanup of `/tmp`
(`q /tmp ... 10d` on Debian) deletes it. Cleanup skips sockets listed in
`/proc/net/unix`, but OpenSSH binds its control socket under a temporary name
and links it into place, so `.ctl` is never listed. The `-L` listener is
bound in place and survives. Every fastagent connection therefore refreshes
the timestamps of its forwarding and control sockets, so a tunnel in use
keeps its `.ctl`.

A tunnel idle for longer than the cleanup age loses it, and by then its
remote daemon has idled out. Its listener still accepts local connections,
and OpenSSH closes or resets each one when the remote socket refuses it. So
when a tunnel without `.ctl` fails its Hello, fastagent probes it end to end:

- Nothing listens (ENOENT or ECONNREFUSED): it is replaced.
- The daemon answers: the tunnel is preserved and the connection fails.
- Accepted, then closed or reset before any reply: the tunnel is dead. On
  Linux, fastagent stops it and starts a replacement, but only when exactly
  one process of this user, running the configured `ssh_executable` with
  `-N ... -L <local socket>:<remote socket>`, holds the listener the pathname
  names now (matched by socket diagnostics), and that process has no
  connected Unix sockets. It is sent SIGTERM through a pidfd, so a reused PID
  is never signalled, and the play prints a warning naming it.
- No answer within two seconds: a slow link looks the same as a dead one,
  so nothing is stopped.

Whenever fastagent cannot prove a tunnel dead and its own, the connection
fails with the forwarder's PID, when it found one, and the command to stop
it. On other platforms it names the `-L` argument to look for. A stale
`.ctl` file whose master cannot answer must also be inspected before
removing it.

On Linux, audit accumulated tunnels with:

```bash
python3 scripts/audit-ssh-tunnels.py
```

The audit reads `/proc`, checks executable, user, forwarding arguments, and
socket ownership, then uses Linux socket diagnostics to match each listener's
filesystem inode to the socket pathname. It then sends one Hello through each
listener the pathname still names, the same end-to-end probe as above. A
listener that is accepted and then reset is `candidate: dead end to end`;
unreachable duplicates with no connected Unix sockets are
`candidate: unreachable and idle`. Keep every live or active tunnel, and any
whose probe was inconclusive, even when several processes list the same
pathname. `(no .ctl)` marks tunnels fastagent cannot ask to drain. A
socket's filesystem inode is not the kernel socket inode, and PPID 1 is
normal for `ssh -f`. The audit never signals processes or removes files.
Before stopping a candidate, recheck its identity and open sockets; use a
pidfd to avoid signalling a reused PID. Never use a broad `pkill ssh` or
unlink a socket to fix duplicates.

If an RPC response is lost or malformed, fastagent reports an unknown execution
outcome and stops using that stream. It does not retry the submitted operation;
check the remote state before retrying a mutation yourself.

The default connection mode has one exception. Each Ansible task opens a new
connection to the local socket, and the Hello that proves the daemon is live
goes out in the same write as the task's first request, which saves a round
trip per task. If that Hello gets no answer, the socket may be stale (the
daemon idle-timed out, or the host rebooted), and the connection sets up a new
daemon and forwarder and sends the request again. The request carries a random
token, and a daemon runs a given token at most once, so if the first copy did
arrive, the second is refused and the task fails with an unknown execution
outcome. A daemon also refuses every request on a connection whose Hello named
another version.

### Experimental persistent RPC channel

The SSH master already persists, but opening a new forwarded channel for each
task still costs a network round trip. Enable the controller-local relay to
reuse that channel across task workers:

```bash
FASTAGENT_PERSISTENT_RPC=true ansible-playbook site.yml
```

Alternatively, set `fastagent_persistent_rpc: true` in inventory. This is
disabled by default. It requires only the updated collection; the remote Go
agent and wire protocol are unchanged.

One small Python process owns the verified channel for each playbook process
and connection identity. Workers connect over a private local Unix socket;
their Hello is answered locally from the relay's verified backend connection.
The relay remaps request IDs and sends operations sequentially. It preserves
Ansible task order and existing check/diff behavior, without adding service
parallelism. Different hosts, SSH settings, and privileged/unprivileged
connections remain separate. Per-task `become_user` still travels with Exec.
Concurrent tasks sharing an identity queue behind each other, so a long
operation can delay other tasks targeting the same host.

The relay exits after 60 seconds without requests; an active or queued request
prevents idle shutdown. It adds no execution deadline. A backend transport or
protocol error stops the relay and fails its callers with an unknown execution
outcome. It never reconnects and replays that operation. Later tasks may start
a fresh relay; inspect remote state before retrying a failed mutation.

Relay sockets live at `/tmp/fastagent-rpc1-<uid>-<parent-pid>-<identity>.sock`,
with mode `0600`. Startup/backend failures are recorded beside them in `.log`;
request contents are not logged. The socket is removed on normal exit. Keep
the adjacent lock files in place while a playbook or relay may still be alive.

In an alternating three-run comparison over a roughly 56 ms link, a workload
of 100 unchanged template, file, stat, service-query, and controller tasks,
plus five warmup tasks, took a median **16.94 s directly versus 12.39 s with
the relay** (27% faster).
This measures that workload, not a complete deployment; savings depend on task
count, network latency, and how much time the remote operations take.

## Updating

```bash
ansible-galaxy collection install --upgrade -r requirements.yml
```

Daemon socket names are versioned. After an upgrade the connection plugin
uploads the matching binary if needed and uses a separate daemon socket.
Older daemons expire when idle; bootstrap does not terminate them. Every new
connection verifies the remote version with Hello, and the daemon runs nothing
on a connection whose Hello named another version.

## Disabling fastagent

To take a single host **out** of fastagent without uninstalling anything,
override `ansible_connection` in `host_vars/`:

```yaml
# host_vars/web1.example.com.yml
ansible_connection: ssh
```

The host falls back to standard SSH on the next run. Useful as an escape
hatch if a particular host triggers a bug.

Unused daemons expire after one hour without active connections. To uninstall
the remote binaries, first stop using fastagent and allow its daemons to exit,
then remove the binaries from the configured `fastagent_agent_path` location.

To disable the auto-download of the agent binary on the controller (e.g. for
air-gapped environments where you ship the binary out-of-band):

```bash
export FASTAGENT_DOWNLOAD_URL=
```

…or set `fastagent_download_url: ""` in inventory.

## Troubleshooting

### Verbose output

```bash
ansible-playbook playbook.yml -vvv
```

At `-vvv`, the connection plugin logs every step (`FASTAGENT: ...`) and the
daemon enables debug-level logging (every RPC is logged with millisecond
timestamps).

### Daemon log

The daemon logs beside its socket. The exact path appears in the daemon launch
command in `-vvv` output. To find the available logs on the remote host:

```bash
ssh myhost 'sudo ls -l /tmp/fastagent-*.sock.log'
```

### Common issues

**"failed to download agent binary from \<URL\>"**

The connection plugin tries to download the prebuilt binary from GitHub
Releases on first use. If the controller can't reach `github.com`:

1. Check the URL works manually — copy the URL from the error message and
   `curl -I <url>`.
2. If you're behind a proxy, set the standard `https_proxy` / `HTTPS_PROXY`
   env var on the controller.
3. As a fallback, build the release binaries locally from a clean checkout
   of the release tag (`git checkout v<version> && make deploy`). They are
   placed in `~/.ansible/fastagent/`, which the connection plugin checks
   **before** attempting any download.

**"remote /tmp is full" / "has no free inodes" / "is not writable"**

Both the controller and the remote host keep fastagent's sockets, lock files,
PID file and daemon log in `/tmp`. When the remote daemon cannot create its
socket, the start script prints `df -Pk /tmp`, `df -Pi /tmp` and the tail of
the daemon log, and the plugin summarizes them. The daemon's own error often
cannot be logged in this case, because the log is on the same full
filesystem. Free space (or inodes) in `/tmp` and rerun. The same applies on
the controller: lock and `ssh -L` failures with `No space left on device`
report the free space left in the controller's `/tmp`.

**"local socket not available, setting up" on every task**

The SSH forwarding session died between tasks. Check if the SSH ControlMaster
is working:

```bash
ssh -O check myhost
```

**"timeout waiting for socket"**

The daemon failed to start. Check the daemon log on the remote host. Common
causes: the binary wasn't uploaded (version mismatch), or a stale daemon
process is holding the socket.

**"failed to start daemon" or hanging**

Inspect the log and PID file for the exact remote socket shown in `-vvv`
output. A lock held by an unresponsive or inaccessible daemon is an error;
startup does not bypass it. If manual termination is necessary, verify that
the PID still belongs to the daemon serving that socket before signaling it.
Do not remove active socket or lock files, or kill all fastagent processes:
other configurations may be using them.

**Tasks return different results than with SSH**

Fastagent action overrides return a simplified result dict. If a downstream
task depends on specific fields from a `register:` result (e.g. `result.uid`
from `file`), the override may not include them. Fix: check what fields your
playbook uses and add them to the override, or set `ansible_connection: ssh`
in `host_vars/` to fall back per-host.

**Temp directories owned by root**

The daemon runs as root. Commands that should run as the connecting user
(e.g. temp dir creation) are wrapped with `runuser`. If you see permission
errors on `~/.ansible/tmp/`, fix with:

```bash
ssh myhost "sudo chown -R youruser:youruser ~/.ansible/tmp"
```

## Building from source

To run an unreleased commit or your own changes against a playbook repo:

```bash
make dev-install
~/.ansible/fastagent-dev/run ansible-playbook -i inventory site.yml
```

This builds the checkout, uncommitted changes included, under its own
development version (such as `0.9.0-dev.g39d5d0285149`), installs it next
to the release, and uses it only for commands run through
`~/.ansible/fastagent-dev/run`. See [docs/testing.md](docs/testing.md) for
details.

For air-gapped hosts that can't download the release binaries, build them
from a clean checkout of the release tag:

```bash
git checkout v<version>
make deploy
```

This cross-compiles for `linux/amd64` and `linux/arm64` and copies the
binaries to `~/.ansible/fastagent/` under the release name. The connection
plugin checks this directory **before** attempting any download. `make
deploy` refuses to run from any other checkout, because every deploy from
the machine would upload what it installs. Requires Go 1.21+.

To cut a full release (binaries plus collection tarball):

```bash
make release
```

To run the release end-to-end with safety checks (tag, push, GitHub release,
optional Galaxy publish), see `scripts/release.sh`.

## Security

The daemon runs as root (via `sudo`) to handle privilege escalation. The Unix
socket is restricted to the connecting user's group (`root:<user_group>`,
mode `0770`). Other users on the remote host cannot connect to it.

The daemon auto-exits after 1 hour of inactivity (configurable via
`--idle-timeout`).

## License

MIT. See [LICENSE](LICENSE).

A few functions in the agent (`statcompat.go`) are Go translations of
CPython and ansible-core code, so that `stat` results match stock byte for
byte. Those stay under their upstream licenses, CPython's PSF License and
ansible-core's BSD-2-Clause; see
[THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES) for the sources, versions and
license texts. Code copied or translated from another project must be
listed there, and each translated function's doc comment must name its
source and say what was changed; `notices_test.go` enforces this.

### File batches

Custom action plugins can call `EnsureFiles` (capability `ensure_files`, added
in 0.13.0) with `paths`, `owner`, `group`, a four-digit `mode` (0000–0777),
optional `workers` (1–16, default 4), and `check_mode`. Parents must already
exist. Paths must be unique, absolute regular files; symlinks are rejected.
The agent resolves ownership once, validates the entire batch before writing,
then creates missing files and repairs metadata without reading, truncating or
touching existing contents or timestamps. Check mode only inspects metadata.

The result has `changed`, optional `failed`/`msg`, and ordered `files` entries
with `path`, `changed`, `before`, `after` and optional `failed`/`msg`. All workers
finish before the response. On application failure, `after` is the intended
metadata, and per-file failures expose partial work. Callers must fail the task
when `failed` is true. A caller may fall back to another implementation only on
method-not-found (`-32601`), which guarantees the batch did not run; it must
never replay a batch after an ambiguous transport error or malformed result.

This batches independent file operations only. Ansible tasks and dependent
RPCs do not automatically run concurrently. Install files before reloading
systemd, and finish the reload before starting the affected services.
