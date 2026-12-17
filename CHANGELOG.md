# Changelog

All notable changes to fastagent are documented in this file.

## 0.15.0 — December 17, 2026

### New features

- An opt-in persistent RPC channel, enabled with
  `FASTAGENT_PERSISTENT_RPC=true` or `fastagent_persistent_rpc: true`. A
  small controller-local relay owns one verified forwarded channel per
  playbook process and connection identity, answers worker Hellos locally
  and sends operations in order, saving a round trip per task (a 100-task
  workload over a 56 ms link took 12.39 s instead of 16.94 s). It exits
  after 60 idle seconds and never replays an operation whose outcome was
  lost. The default connection and the wire protocol are unchanged.

### Bug fixes

- A tunnel whose `.ctl` control socket had been deleted no longer blocks
  every later connection with "unmanaged SSH listener ... refusing to start
  a replacement tunnel". systemd-tmpfiles' 10-day `/tmp` cleanup deletes
  `.ctl` because OpenSSH binds it under a temporary name, so the cleanup's
  in-use check never sees it; the `-L` listener survives. Once the remote
  daemon idled out, the listener accepted each connection and reset it, and
  fastagent counted "accepts a connection" as a live tunnel. It now probes
  such a tunnel end to end. One that is accepted and then reset, and whose
  owner is proven to be this user's `ssh -N -L <local>:<remote>` holding the
  listener at that pathname with no open connections, is stopped through a
  pidfd and replaced, with a warning naming the PID. Anything short of that
  proof fails with the PID and the command to stop it.
- Every connection now refreshes the timestamps of its forwarding and
  control sockets, so age-based `/tmp` cleanup leaves a tunnel in use alone.
- `scripts/audit-ssh-tunnels.py` sends one Hello through each reachable
  listener and reports a dead one as `candidate: dead end to end` instead of
  `preserve: reachable`, and marks tunnels with no `.ctl`.

## 0.14.0 — November 24, 2026

- Systemd service operations now lazily open a persistent D-Bus session shared
  across the daemon's controller connections. Requests remain sequential and
  read fresh unit state, while avoiding per-operation `systemctl` processes.
  The existing `Service` RPC now also accepts `daemon_reload`, including
  reload-only requests. Enabling/disabling units reloads the manager as
  `systemctl` does. Blocking calls wait for the actual systemd job result;
  explicit `no_block` retains its asynchronous behavior.
- Failed state reads and failed, canceled or timed-out systemd jobs now report
  errors. D-Bus method replies have a 30-second deadline; systemd
  continues to govern unit/job timeouts. Interrupted mutations report
  uncertainty rather than being replayed; a later request opens a new session
  after failure. Agent shutdown interrupts pending waits and closes the session.
- Added an opt-in smoke playbook for development builds against real systemd.
  It verifies dependencies, service lifecycle and enablement, check mode,
  nonblocking jobs, explicit job failures, recovery, and complete fixture
  cleanup. Private-bus integration tests continue to cover signal ordering
  and disconnects without modifying host services.

## 0.13.0 — November 22, 2026

- Added the `EnsureFiles` RPC for creating regular files and repairing owner,
  group and permissions in one call. It preserves existing contents and
  access/modification timestamps, supports check mode, validates every path
  before writing and rejects symlinks. A bounded worker pool defaults to four;
  ordered per-file outcomes expose partial failures after all workers finish.
  This is an explicit batch API; ordinary RPCs retain their existing ordering.
- Release builds now derive their version with the local consistency checker.
  A missing or mismatched version stops Make immediately, without downloading
  a helper or continuing with an empty artifact filename.

## 0.12.0 — November 21, 2026

### New features

- `slurp` now reads ordinary absolute paths through the agent's existing
  ReadFile RPC, including in check mode. Relative or expanded paths,
  unsupported arguments, async tasks, privilege changes, and read errors
  fall back to `ansible.builtin.slurp` to preserve stock behavior and
  diagnostics.

### Fixes

- Become now fails before connecting when Ansible has no remote user set.
  The error names the host and asks for `ansible_user`, even when SSH config
  supplies a user. Previously the root daemon started without an allowed
  socket user, causing repeated connection resets and a bootstrap failure.

- `copy` with `force: false` no longer computes an unused checksum of an
  existing destination, including a source copied into a directory. Creating
  placeholders for growing evidence logs now checks existence without reading
  the logs, while preserving existing contents and missing-file behavior.

- `systemd` now decides whether to run `systemctl` the way upstream
  Ansible's `systemd_service` module does. A unit counts as running when it
  is `active` or `activating`.
  - `stopped` stops a running or `deactivating` unit. Before, it stopped
    only `active` units, so a unit crash-looping under `Restart=`, which is
    `activating` (auto-restart) nearly all the time, was reported stopped
    and left looping.
  - `started` no longer runs `systemctl start` on an `activating` unit,
    which skipped its `RestartSec` wait.
  - `restarted` and `reloaded` start a unit that is not running, instead
    of restarting it or failing to reload it.
  - The Python module reports a state change in check mode, as upstream
    does, instead of reporting no change.

### Tools and dependencies

- Added a reproducible 250-task benchmark at `scripts/bench/bench.sh` and
  updated the README with measured results and test conditions.
- Updated `golang.org/x/sys` from v0.49.0 to v0.50.0.

## 0.11.2 — October 15, 2026

### Changes

- Bootstrap reuses the dedicated SSH tunnel master for its probes and binary
  uploads. Previously it ran the probes before starting that master, so each
  probe authenticated a new connection unless the user supplied a separate
  SSH control socket. `ControlMaster=auto` and `ControlPersist` alone did not
  enable reuse. Forwarding now starts first; OpenSSH connects to the remote
  agent socket only when an RPC client uses the tunnel. A missing master
  fails visibly, and failed bootstrap retires its tunnel without interrupting
  active channels. Bootstrap uses separate command helpers with an explicit
  control socket argument; it cannot change the ordinary SSH command builder
  or the connection identity through mutable bootstrap state.
  In a three-run comparison to columbus-buckeye, five read-only probes plus
  tunnel setup fell from a median of 4.165 seconds to 1.216 seconds. This
  measures SSH setup, not a complete Ansible task or agent deployment.
- Updated `golang.org/x/sys` from v0.48.0 to v0.49.0.

## 0.11.1 — October 6, 2026

### Bug fixes

- SSH forwarders now use dedicated control sockets. When a tunnel fails its
  Hello, fastagent asks OpenSSH to stop accepting connections before replacing
  the forwarding socket. Active RPCs finish on their existing streams, and
  the retired SSH master exits once they close. Previously, cleanup could
  silently fail when `lsof` was unavailable, leaving an unreachable SSH
  listener behind each time the socket was replaced.
- Failed control requests and unsafe control sockets now produce a visible
  connection error and preserve the forwarding socket. Healthy tunnels from
  older plugins are still reused. A failed legacy tunnel that still accepts
  connections is preserved and reported as unmanaged; a dead legacy socket
  can be replaced safely.
- The agent upload script now places `chmod`'s end-of-options marker before
  the mode, which works with both Linux and macOS. The local atomic-upload
  regression test previously failed on macOS because `chmod` interpreted
  the marker after the mode as a filename.

### Tools and documentation

- Added `scripts/audit-ssh-tunnels.py`, a read-only Linux audit that checks
  process identity, socket ownership and listener reachability. It identifies
  idle, unreachable legacy listeners as cleanup candidates while preserving
  reachable, active and unverified listeners. The README documents tunnel
  retirement and migration, and `docs/testing.md` describes the opt-in real
  SSH lifecycle regression test.

## 0.11.0 — September 29, 2026

### Changes

- Each task saves a round trip. Ansible opens a new connection to the local
  forwarding socket for every task, and the connection sent a Hello and
  waited for its answer before the task's first request. It now sends the
  Hello in the same write as that request and reads the two answers in
  order. A stale socket is still caught by the Hello, and the connection then
  sets up a new daemon and forwarder and sends the request again. The request
  carries a random `once` token, and a daemon runs a given token at most once
  across all its connections, so a request that did arrive on the old
  connection is refused rather than run twice, and the task fails with an
  unknown execution outcome. The daemon also refuses every request on a
  connection after a Hello that names another version, since the controller
  sends its first request before it has checked the version. A first request
  larger than 1 MiB still waits for the Hello's answer. The protocol change
  needs a version bump before release: the socket path includes the version,
  and a daemon from before this change would ignore the token.
- An unchanged `template` or `copy` is now one RPC instead of five (template)
  or two (copy). Stock template makes a remote tmp dir before handing off to
  copy, costing an Exec to expand `~`, an Exec to mkdir and an Exec to remove
  it, and fastagent's copy never used the dir. A new `template` action
  override, which otherwise runs ansible-core's template action, skips it on
  fastagent connections. Copy then sent a Stat for the checksum before a File
  (unchanged) or WriteFile (changed); it now sends only the WriteFile, which
  already compared checksums in the agent and, for matching content, wrote,
  backed up and validated nothing and only applied owner, group and mode.
  Check mode, diff, `force=false`, content over 64 KiB and a directory `dest`
  still Stat first. On a deploy where every template item is unchanged, this
  saves four round trips per item. `kevinburke.fastagent.template` is also
  available by name, for the `collections:` routing setup.
- WriteFile checks for a directory `dest` before doing anything else. It
  used to fail partway: with `backup`, after leaving an empty backup file
  next to the directory, and otherwise after running `validate` and writing
  a temp file, at the rename. Now it fails first, or with the new
  `report_dir` parameter returns `dest_is_dir` so the copy action can
  resolve the directory itself. WriteFile also hashes only a regular-file
  `dest`: opening a FIFO to hash it blocked the agent until a writer
  appeared. A non-regular `dest` is replaced.

- `command`/`shell` tasks with a non-root `become_user` now see their
  `environment:`. The agent had set the variables on the `sudo` process, and
  sudo's `env_reset` dropped them before the command ran, silently. For
  example, a `go install` with `GOPATH` set through `environment:` wrote to
  `~/go/bin` instead. The agent now passes them inside the sudo, as
  `/usr/bin/env -- NAME=VALUE ... <argv>`, which is also how Ansible's
  classic become path does it. An environment variable name that is empty or
  contains `=`, or a command whose name contains `=`, is now an error on this
  path, since `env` would misread it.

## 0.10.1 — September 28, 2026

### Changes

- `file` with `state=touch` and `access_time`/`modification_time` set to
  `preserve` or `now` now runs on the fast path instead of falling back to
  `ansible.builtin.file`. This is the common "pre-create a log file" pattern:
  create the file if it is missing, set owner/group/mode, and leave the
  timestamps of an existing file alone. As in stock, an existing file with
  both times preserved reports changed only when its owner, group or mode
  change, including in check mode. `preserve` on other states also runs on the
  fast path, since those states never change timestamps. Explicit timestamps,
  and `now` outside `state=touch`, still fall back. The agent rejects time
  values other than `now` and `preserve` instead of ignoring them.

## 0.10.0 — September 28, 2026

### Changes

- fastagent is MIT licensed. The agent's `stat` helpers in `statcompat.go`
  are Go translations of CPython 3.14.3 (`posixpath`, `stat.S_IMODE`) and
  ansible-core (`get_bin_path`, `is_executable`, `check_type_path`,
  `run_command`) code, and now say so: each names its upstream source and
  what was changed, and `THIRD_PARTY_NOTICES` carries the PSF and
  BSD-2-Clause license texts. The notices ship in the collection tarball and
  are attached to each GitHub release next to the agent binaries.

- `stat` has a new action plugin, written from the module's documentation and
  observed behavior rather than its source. Results match
  `ansible.builtin.stat` key for key on the fast path, including
  `mimetype`/`charset`, `attributes`/`version`, stat error messages, and
  `disk_usage_bytes` only on ansible-core 2.21 and newer. Arguments are
  validated with ansible-core's own validator, so stock reports invalid
  arguments and alias warnings itself. New fallbacks to
  `ansible.builtin.stat`: async tasks, relative paths, non-sudo become
  methods, `file`/`lsattr` output that is not UTF-8, agent errors, and
  ansible-core older than 2.20. `tests/test_stat_differential.py` compares the
  two on the controller against a local agent and, when
  `FASTAGENT_TEST_SSH_HOST` is set, on a test host through both connections.

- `copy` and `template` run `validate` on the fast path instead of falling
  back to `ansible.builtin.copy`, which uploaded the file and ran the copy
  module. The agent validates a private copy of the new content that
  already has the requested mode, owner and group, and replaces the
  destination only if the command succeeds. As observed of stock, it
  validates only when the content changes. The command is split like
  shlex (no shell), `$VAR` and `~` are expanded, and the program is looked
  up on the task environment's `PATH`. Failures return stock's result
  shape. Any backup is made before validating. `validate` values stock
  rejects with an error of its own still fall back. 20 `template` tasks
  with `validate` took 0.83s instead of 5.4s against a local VM.
  `tests/test_copy_validate_differential.py` compares the cases with stock
  on the controller and, when `FASTAGENT_TEST_SSH_HOST` is set, on a test
  host.
- The agent's WriteFile RPC now rejects parameters it does not know,
  instead of ignoring them. The Hello version check already keeps an older
  agent from serving a newer controller; this makes a mismatched
  development build fail rather than, say, write a file without the
  validation it was asked for.

- `make dev-install` builds the checkout, uncommitted changes included,
  under its own version (`<release>-dev.g<commit>[.w<tree hash>]`) and
  installs it next to the release. Only commands run through
  `~/.ansible/fastagent-dev/run` use it, and the connection plugin warns
  when it runs a development build. The agent's version names its binary
  on each host and its daemon's socket, so a dev build can't be skipped on
  a host that has the release, or leak into release deploys from the same
  machine. See docs/testing.md.
- `make deploy` only runs from a clean checkout of the release tag. It
  installs binaries under the release name in `~/.ansible/fastagent/`, and
  every deploy from the machine uploads them from there, so running it on
  a modified tree sent unreleased agents to hosts that did not have that
  release yet.

### Bug fixes

- The plugin kept the agent already on a host if its `--version` output
  merely contained the controller's version, instead of matching it
  exactly, for example a development build of the same release.
- `make build` never rebuilt `tmp/fastagent-linux-*` once they existed,
  because the targets had no prerequisites.
- A command the agent ran that was killed by signal N reported return code
  -1; stock reports -N. This affected `stat`'s `file` and `lsattr` runs,
  and `validate` uses the same code. The wait status was checked against
  `x/sys/unix`'s `WaitStatus` type, which never matches what `os/exec`
  returns.
- `copy` and `template` on the fast path left every file they wrote at mode
  0600 unless the task set `mode`, because the agent's temporary file was
  renamed into place with `os.CreateTemp`'s mode. That included replacing a
  0644 or 0755 file. As stock does, a replaced regular file now keeps its
  mode, including setuid and setgid, and under become as root it also
  keeps its owner and group. A new file gets 0666 minus the agent's umask.
  `unsafe_writes` creates new files the same way (it used 0644). A requested
  `mode`, `owner` or `group` still wins.
- After a request failed mid-stream, for example because the local `ssh -L`
  forwarder was killed, every later request in the same Ansible worker
  failed with `RPC stream is unusable after an earlier failure`. That
  covers the remaining items of a loop and each later connection call
  within the task. The failed request still fails with `execution outcome
  unknown` and is never replayed. The next request now opens a new stream,
  and replaces a dead forwarder or daemon if needed.
- The agent binary upload ignored `ssh_args`/`ansible_ssh_extra_args`: it
  ran a separate `scp` with only the key and port, so a host reached through
  `-F`, `ProxyJump`, a host alias or custom host key options connected for
  every other step but failed to upload (for example `Could not resolve
  hostname`). The binary is now streamed over the same `ssh` command as the
  rest of the bootstrap, written to a temporary file, checked for size, and
  renamed into place. `scp` is no longer needed on the controller, and the
  `scp_executable` option is removed.
- `port` defaulted to 22, and fastagent always passed `-o Port=22`,
  overriding a `Port` from `~/.ssh/config` or an `ssh_args -F` file. It now
  has no default, like ansible-core's ssh connection. Hosts that relied on
  the implicit 22 still get it from ssh. The daemon socket name changes once
  for them, so the first run starts a fresh daemon.
- A failed `echo $HOME` during bootstrap left `agent_path` as a literal
  `~/...`, which the quoted upload and launch commands never expanded. It is
  now an error.

- `template` and `copy` failed under a non-root `become_user` that is not
  the SSH user (for example `become_user: app`), with `Source
  .../.source.conf not found`. Those tasks fall back to ansible-core's copy
  action, which uploads the file into the SSH user's private tmpdir and then
  relies on ansible-core to grant the become_user access to it. The
  connection hid become from ansible-core to stop it prefixing commands with
  `sudo`, so that grant never happened. The sudo plugin is now attached with
  its command prefix disabled, and the agent still does the sudo. This also
  fixes `unarchive`, `script`, `assemble` and `uri` uploads under the same
  kind of `become_user`.

## 0.9.0 — September 28, 2026

### Features

- `stat` stays on the fast path with stock's defaults. `get_mime` and
  `get_attributes` used to force a fallback to `ansible.builtin.stat`, so a
  plain `stat: path=...` never used the agent. The agent now runs `file` and
  `lsattr` the way stock does, and the action plugin parses their output with
  stock's own code. `stat` also accepts stock's aliases (`dest`, `name`,
  `mime`, `attr`, `checksum_algo`, ...), expands `~` and `$VARS` in `path`,
  honors the task's `environment:`, and returns the fields stock returns and
  no others: float timestamps, `blocks`, `block_size`, `device_type`, and
  `disk_usage_bytes` on ansible-core 2.21+; no `owner`/`group` keys.
  Dangling-link `lnk_source`, unreadable-file checksums and stat error
  messages now match stock. A new differential test compares the two
  directly.

### Bug fixes

- `stat` and `file` reported `mode` without setuid, setgid and sticky bits
  (a 4755 file showed as 0755). `file` also printed modes below 0o100 with
  too few digits.

- Explain daemon startup failures caused by a full, inode-exhausted or
  read-only remote `/tmp`. These used to surface only as "timeout waiting for
  socket", because the daemon's error went to a log on the same full
  filesystem. On failure the start script now prints `df` output and the log
  tail, and the plugin names the cause. Controller-side lock and `ssh -L`
  failures from a full local `/tmp` report its free space.
- Write the daemon PID file before touching the socket, so a full filesystem
  fails startup before a socket can briefly appear and be mistaken for
  readiness. Daemon errors from ENOSPC, EDQUOT and EROFS name the filesystem.

## 0.8.4 — September 24, 2026

### Bug fixes

- Isolate local forwarding sockets and remote daemons by SSH arguments,
  connecting user, port, key, controller identity, working directory, and
  privilege mode. Reconnect when connection options change, and use short
  hashed socket names that also work with long hostnames.
- Serialize daemon startup with a persistent advisory lock. Only the lock
  owner may replace a stale socket; preserve non-socket files and fail on
  socket permission or PID-file errors.
- Check remote readiness with a complete, version-matched Hello instead of
  trusting a socket's existence. Remove remote process-kill and socket-removal
  commands from bootstrap so concurrent starts cannot kill another daemon.
- Propagate `--connect` I/O failures while allowing final responses to drain
  after input EOF. Bound daemon liveness probes and handle fragmented replies.
- Reject malformed RPC responses, report uncertain execution outcomes, and
  prevent further requests on a broken stream. Valid agent errors and local
  serialization failures do not poison otherwise usable connections.
- Disable the installed-package cache on dpkg-status scan failures instead
  of caching a partial package list.
- Serialize controller-side local forwarding setup per socket with its own
  advisory lock, so two forks delegating to the same host no longer race
  `ssh -L` and fail one of them with "Address already in use". Re-check the
  local socket after acquiring the lock so the loser reuses the winner's
  connection, and retry once more if a forward still loses a bind race.

## 0.8.3 — July 30, 2026

### Bug fixes

- **Retry the local forwarding socket probe instead of failing on the
  first race.** `ssh -L` unix-socket forwarding proxies the first
  connection to the remote target lazily, over an extra round-trip
  through the SSH channel, so the very first Hello probe after the
  local socket file appears could race that and see EOF, failing the
  task with "failed to connect to local forwarding socket" even though
  the remote daemon was healthy. `_connect` now retries up to 5 times
  with a 100ms backoff before giving up.

- **Reap stale SSH forwarders instead of orphaning them.**
  `_ensure_ssh_forwarding` always unlinked the old local socket and
  spawned a new `ssh -f -N -L` without killing whatever still held the
  old path open. Because `ssh -f` forks after auth, the backgrounded
  forwarder is never a child of the connection plugin's process, so a
  superseded forwarder — a stale tunnel from an earlier run, or the
  loser of a race with a concurrent `ansible-playbook` run against the
  same host — was orphaned forever once its socket path was stolen.
  `_ensure_ssh_forwarding` now shells out to `lsof -t` to find and
  SIGTERM whoever holds the path first; a missing `lsof` is non-fatal
  since the caller replaces the path regardless.

- **Require read/write access, not just the socket type, when checking
  daemon liveness.** `_ensure_remote_daemon` treated any socket-typed
  file at `remote_socket` as "daemon already running" based solely on
  `test -S`, but listing a directory entry's type only needs search
  permission on the containing directory (world-executable `/tmp`),
  not permission on the socket itself. In become mode one daemon
  socket is shared across every `become_user` on the host, but only
  the SSH user whose connection last (re)started it gets
  `--allow-user <that user>`. A play that connects as a different SSH
  user than whoever started the daemon saw "already running", never
  restarted it, and got a hard EACCES on every forwarded connection
  attempt from then on, with no amount of retrying able to fix it. The
  liveness check now also runs `test -r`/`test -w` so this case falls
  through to a restart with the right `--allow-user` instead of
  failing forever.

## 0.8.2 — June 28, 2026

### Bug fixes

- **Wait for the dpkg frontend lock instead of failing on a busy
  lock.** Every `apt-get` invocation (update, install, remove, latest)
  now passes `-o DPkg::Lock::Timeout=300`. On a freshly provisioned
  machine, `unattended-upgrades` fires right after boot and holds
  `/var/lib/dpkg/lock-frontend`; without a timeout, `apt-get` exited
  100 the instant it found the lock busy, failing the play with "Could
  not get lock /var/lib/dpkg/lock-frontend". apt-get now waits up to
  300 seconds for the lock to free, matching the behavior of
  ansible-core's apt module (which sets the same option via its
  `lock_timeout` parameter).

## 0.8.1 — May 23, 2026

### Bug fixes

- **Keep the per-task `sudo` wrap when `remote_user` matches
  `become_user`.** Version 0.8.0 skipped the per-RPC sudo wrapper
  whenever the SSH user and target become user were the same. That
  matches ansible-core's SSH behavior, but fastagent's daemon runs as
  root whenever a play uses `become`, so skipping the per-task wrap
  left those commands running as root instead of the requested user.
  Tasks such as git clones and Go installs could create root-owned
  files in the user's tree, causing later commands to fail with
  ownership errors. The bootstrap still skips `sudo` for direct root
  SSH sessions, but per-task become execution now preserves the
  `sudo -u <user>` path.

## 0.8.0 — May 9, 2026

### Bug fixes

- **Skip the bootstrap `sudo` wrap when the SSH user is already
  root.** When a play set `ansible_user: root` plus `become: true`,
  the daemon launcher wrapped the start command with
  `sudo -n true || exit $?; …`. On minimal hosts that don't ship
  the sudo package (e.g. Proxmox where root logs in directly) the
  wrap failed before the daemon ran, surfacing as
  `fastagent: failed to start daemon: rc=127 / bash: line 1:
  sudo: command not found`. The connection now skips the wrap
  whenever `remote_user == "root"`. The per-RPC sudo wrap also
  now skips when `become_user == remote_user`, matching ansible-
  core's default `BECOME_ALLOW_SAME_USER=False` behavior at
  `action/__init__.py:1416`.

## 0.7.5 — May 9, 2026

### Bug fixes

- **Stringify native scalar `command: argv:` elements before the
  fast-path scan.** When `jinja2_native_types` rendered a templated
  argv element as a non-string scalar (e.g. `argv: [qm, config,
  "{{ vmid }}"]` where `vmid` is an int), the action plugin's
  tilde/`$` pre-flight scan crashed with `'_AnsibleTaggedInt' object
  has no attribute 'startswith'` before the Exec RPC ran. The action
  plugin now coerces argv elements to strings up front, matching
  `ansible.builtin.command`'s `elements=str` argument-spec coercion.
  This complements the agent-side coercion added in 0.7.3.

## 0.7.4 — May 8, 2026

### Bug fixes

- **Detach become-daemon sudo from SSH stdio.** Version 0.7.3 moved
  daemon log redirection inside `sudo sh -c`, but the background
  `sudo` process itself still inherited SSH stdio. On become
  bootstrap, the remote shell could finish quickly while the SSH
  process waited on the background sudo fd until the controller's
  30-second subprocess timeout fired. The launcher now verifies
  non-interactive sudo in the foreground and fully detaches the
  background sudo process from SSH stdio.

## 0.7.3 — May 8, 2026

### Bug fixes

- **Accept native scalar values in `command: argv:`.** When
  `jinja2_native_types` rendered a single templated argv element as
  an integer, boolean, float, or null value, stock
  `ansible.builtin.command` stringified the value before exec but
  fastagent rejected the Exec RPC with a Go JSON unmarshal error.
  The agent now coerces scalar argv values to strings before
  execution, while arrays and objects fail with an indexed
  `argv[N]` error.

- **Open become-daemon logs as root.** When a play used
  `become: true`, the connection plugin ran the daemon under `sudo`
  but left `</dev/null >>/tmp/fastagent-root-<version>.sock.log
  2>&1` on the outer SSH user's shell. If a previous run had created
  that log as `root`, daemon startup failed before `sudo` executed
  with `Permission denied` and then `timeout waiting for socket`.
  The become daemon launch now moves the redirection inside
  `sudo sh -c`, so stale root-owned logs no longer block startup.

- **Tighten command and shell fast-path compatibility.** Non-shell
  Exec requests with only `cmd_string` now fail loudly instead of
  splitting with `strings.Fields`, `creates`/`removes` now use glob
  matching relative to `chdir`, and tasks with unsupported command
  features such as target-side argument expansion, executable
  overrides, unsupported become wrappers, or non-root
  `creates`/`removes` fall back to `ansible.builtin.command`.

- **Guard unsupported package-module options.** The `apt` and `dnf`
  fast paths now model a narrower, explicit subset of
  ansible-core's argument specs. Unsupported action-plugin options
  fall back to `ansible.builtin.apt` before the Package RPC, while
  module-shim-only routes fail before running `apt-get`, `dnf`, or
  `yum` with silently ignored arguments. `cache_valid_time` also
  implies `update_cache`, matching stock `apt`.

- **Improve `stat`, `copy`, and `systemd` parity.** `stat` now
  supports requested checksum algorithms and falls back for stock
  mime, attribute, and SELinux probes. `copy` avoids fast-path side
  effects for SELinux and preserve-mode cases, honors
  `decrypt=false` and `force=false`, rejects content-to-directory
  writes before changing the target, and surfaces diff read errors.
  `systemd` now carries `no_block` through the RPC, treats
  daemon-reload-only tasks as unchanged, and routes unsupported
  masked, scoped, and daemon-reexec cases away from the fast path.

### Documentation

- **Add the compatibility audit plan and fix workflow.** The repo now
  records how fastagent checks its module overrides against
  ansible-core behavior and classifies each option as implemented,
  fallback, or explicit failure.

## 0.7.2 — April 30, 2026

### Bug fixes

- **Honor `recurse: true` for `ansible.builtin.file` directory
  tasks.** The File RPC parsed `recurse` but ignored it when
  `state=directory`, so tasks like `file: path=/srv/git
  state=directory owner=git group=git recurse=true` updated only the
  leaf directory and left existing descendants untouched. The daemon
  now walks descendants after ensuring the directory exists, applies
  owner/group/mode only when they differ, and preserves the
  `follow:` symlink behavior sent by the action plugin.

## 0.7.1 — April 28, 2026

### Bug fixes

- **Invalidate the apt cache when `/etc/apt/sources.list.d/` changes.**
  The `apt` action's "skip apt-get update if cache is fresh"
  optimization tracked only how recently the cache had been refreshed
  and ignored modifications to the sources directory. A play that
  wrote a new `.sources` file (typically via `deb822_repository`,
  which runs in upstream Python and is invisible to fastagent) and
  then ran `apt: update_cache=true` within the freshness window would
  silently skip the update, then fail to install packages from the
  newly added repo with `Unable to locate package`. The skip now
  also requires that the recorded update time is newer than the
  latest mtime under `/etc/apt/sources.list` and one level of
  `/etc/apt/sources.list.d/`; if any source is newer, fastagent falls
  through to `apt-get update` and invalidates the dpkg cache as
  before. Both the in-memory and on-disk (`/var/lib/apt/lists/lock`
  mtime) skip paths share the same predicate.

## 0.7.0 — April 28, 2026

### Bug fixes

- **Return the full `ansible.builtin.stat` field set from the `Stat`
  RPC.** Playbooks that consumed synthesized fields like
  `q.stat.executable`, `q.stat.readable`, `q.stat.uid`,
  `q.stat.nlink`, or any of the per-bit booleans
  (`xusr`/`wusr`/`rusr`/...) crashed mid-conditional under fastagent
  with `object of type 'dict' has no attribute 'executable'` rather
  than evaluating to false: the Go agent populated only a fraction of
  the keys ansible.builtin.stat would have set, so `assert: { that:
  q.stat.executable }` raised instead of skipping. The Stat RPC now
  returns `uid`, `gid`, `inode`, `dev`, `nlink`, `ctime`, the type
  flags (`isreg`/`isblk`/`ischr`/`isfifo`/`issock`), the suid/sgid
  bits, every per-bit permission boolean, and the three
  `access(2)`-derived booleans `readable`/`writeable`/`executable`
  (queried from the kernel so `noexec` and `ro` mount flags are
  honored, matching `os.access` in stock stat). The action plugin
  copies these through, defaults missing keys to `False`/`0`/`""` so
  playbooks see the key rather than a missing attribute, and
  populates `pw_name`/`gr_name` only when the uid/gid resolved.

- **Symlink fields now follow the `ansible.builtin.stat` convention.**
  When the path is a symlink, `stat.lnk_target` is the raw
  `os.readlink` result (possibly relative) and `stat.lnk_source` is
  the resolved real path (`filepath.EvalSymlinks` /
  `os.path.realpath`). Previously the agent sent the readlink output
  as `lnk_source` and shipped no `lnk_target` at all; the action
  plugin masked the divergence by aliasing `lnk_target` to
  `lnk_source`, so playbooks that compared `lnk_target` against the
  raw symlink string saw the resolved absolute path instead.

### Internal

- **Switch the agent from `syscall` to `golang.org/x/sys/unix`.** The
  Stat RPC now reads raw `Stat_t` fields directly via `unix.Lstat` /
  `unix.Stat` instead of going through `os.Lstat` and an
  `info.Sys().(*syscall.Stat_t)` assertion, and `applyOwnershipAndMode`
  reads ownership in one syscall instead of two. No user-visible
  protocol change.

## 0.6.7 — April 26, 2026

### Bug fixes

- **Pick a traversable cwd for `become_user` execs.** Tasks that ran
  with `become_user:` and no `chdir:` inherited the daemon's own cwd
  into the child process. If the daemon was started in a directory
  the become user couldn't traverse — typically another user's
  `$HOME` at mode `0700` — any subprocess that fork/execed or walked
  the filesystem failed with `permission denied`, even though the
  binary itself was readable. Symptoms included `go install` failing
  inside the toolchain (`fork/exec /usr/local/go/pkg/tool/.../compile:
  permission denied`) and `git`/`gh` operations that walked toward
  `.git` from the inherited cwd. fastagent now defaults `cmd.Dir` to
  the target user's home directory, falling back to `/`, whenever
  `become_user` is set with no explicit `chdir`.

- **Propagate the task `environment:` block through the command/shell
  override.** The fastagent `command` action plugin called the Exec
  RPC without `env=`, so any environment declared on the task was
  silently dropped on the floor. Tasks that depended on
  `environment:` for variables like `GO111MODULE`, `GOBIN`, or
  `PATH` ran with none of them set, often surfacing as a follow-on
  error from the program rather than a missing-env error. The action
  plugin now templates and merges `self._task.environment` into a
  dict and passes it through the RPC, mirroring
  `ActionBase._compute_environment_string`.

## 0.6.6 — April 23, 2026

### Bug fixes

- **Accept numeric UID/GID strings for `owner` and `group`.** Tasks like
  `file: path=/var/data state=directory owner='1001' group='1001'` failed
  with `lookup user "1001": user: unknown user 1001` whenever the UID had
  no `/etc/passwd` entry (typical for podman/container UID ranges or
  pre-creating ownership for a service user that hasn't been added yet).
  ansible-core's file module treats numeric strings as literal IDs and
  passes them straight to `chown(2)`; fastagent now does the same.

## 0.6.5 — April 24, 2026

### Documentation

- **Stop recommending `library = .../fastagent/plugins/modules`.** The
  README's "Recommended: legacy paths in `ansible.cfg`" section and its
  one-shot install snippet both told users to set
  `library = …/fastagent/plugins/modules` alongside
  `action_plugins = …/fastagent/plugins/action`. Only the
  `action_plugins` entry is needed to shadow unqualified `copy:`,
  `stat:`, `file:`, `apt:`, `command:`, and `systemd:` with the
  fastagent overrides.

  Adding `library` to the legacy search path puts fastagent's module
  shims — whose only job is to refuse direct invocation — in front of
  every ansible-core action plugin's internal
  `_execute_module(module_name="ansible.legacy.<stat|copy|file>", …)`
  call. Core action plugins like `unarchive` (calls
  `_execute_remote_stat` on `dest/` before extracting), `template`
  (dispatches through `ansible.legacy.copy` after rendering),
  `get_url`, `archive`, and `patch` all hit the shim and die with
  "kevinburke.fastagent.<name> shim was invoked directly".

  0.6.4's `_shield_builtin_from_legacy_shims` wrapped
  `_execute_module` on the one builtin-copy instance fastagent's copy
  fallback creates, but that shield only covers that specific instance
  — every other core action plugin runs outside fastagent's call
  stack, so the only reliable fix is to keep the shims off the legacy
  module search path in the first place.

  The README now documents "do NOT also set `library = …`" inline and
  the one-shot install snippet emits `action_plugins` only.

## 0.6.4 — April 23, 2026

### Bug fixes

- **Break fallback recursion when fastagent is on the legacy
  `action_plugins` search path.** 0.6.3's copy fallback resolved the
  builtin via `action_loader.get("ansible.legacy.copy")`. That works in
  stock ansible, but any caller that puts the fastagent plugins on the
  legacy path to shadow unqualified `copy:` (the recommended
  caracal-server `ansible.cfg` layout) causes `ansible.legacy.copy` to
  resolve *back into this override*. The fallback then re-entered our
  `run()`, hit the same branch, and recursed until CPython raised
  `RecursionError: maximum recursion depth exceeded`. The visible
  failure in ansible was "Unhandled exception when retrieving
  'DISPLAY_TRACEBACK': maximum recursion depth exceeded" on any task
  the fast path punts (directory `src:`, `remote_src: true`, etc.).

  Fixed by importing `ansible.plugins.action.copy.ActionModule` by
  module path and instantiating it directly. Neither legacy-path
  shadowing nor any future loader override can alias the fallback
  target back to this class.

  Added a test that simulates the shadowed configuration
  (`action_loader.get` returns this ActionModule) and asserts the
  fallback still completes in one call.

- **Shield the builtin copy action from our own legacy shims.** Once
  the copy fallback instantiated ansible-core's builtin copy action
  directly, a second failure surfaced under the same legacy-path
  shadowing: the builtin internally calls `_execute_module(
  module_name="ansible.legacy.stat")`, `ansible.legacy.copy`, and
  `ansible.legacy.file` (via `_execute_remote_stat` and the main
  transfer paths). Those names resolve through the legacy module
  library search path, which caracal-server points at fastagent's
  module shims — files whose only job is to refuse direct invocation
  with "kevinburke.fastagent.X shim was invoked directly". The
  fallback therefore aborted mid-copy on the first stat call.

  Fixed by wrapping `_execute_module` on the fallback instance so any
  `ansible.legacy.<name>` call is rewritten to `ansible.builtin.<name>`
  before dispatch. The rewrite is scoped to the single builtin-copy
  instance the fallback creates, so global module resolution is
  untouched. Added a regression test that simulates the three internal
  legacy calls and asserts they all reach `ansible.builtin.*`.

## 0.6.3 — April 23, 2026

### Bug fixes

- **Fall back to the copy action plugin, not the copy module.** The
  fastagent copy override's `_run_builtin_copy` helper called
  `_execute_module("ansible.builtin.copy")`, which ships the copy
  *module* to the remote and runs it there. The module expects `src:`
  to be readable on the remote host — the *action plugin* is what
  walks local directories, uploads each file into a remote tempdir,
  and only then invokes the module with a remote path. Every case the
  fast path punted back to the builtin (directory `src:`,
  `_find_needle` misses, vault `get_real_file` failures, non-fastagent
  transport, and become) therefore failed with `Source <controller
  path> not found`. The simplest reproducer is a `copy: src=somedir/
  dest=...` with a directory source.

  Fixed by resolving `ansible.legacy.copy` through the action loader
  and calling its `run()`. `ansible.legacy.copy` maps to the builtin
  copy action; our override sits under `kevinburke.fastagent.copy`, so
  the legacy name can't loop back into us.

  Also aligned the Makefile `test` target with CI so
  `tests/test_copy_action.py` is actually executed — it was added in
  0.6.1 for the vault-decrypt fix but was never listed in the
  Makefile's named-module invocation, and the new directory-fallback
  regression test would have been skipped the same way.

## 0.6.2 — April 23, 2026

### Bug fixes

- **Chown `WriteFile` intermediate directories to the target user, not
  the daemon uid.** When a play used `become: true`, the fastagent
  daemon ran as root on the remote host. Its `WriteFile` RPC handler
  called `os.MkdirAll(dir, 0o755)` to create any missing parents of
  the destination and only applied the caller's `owner`/`group` to
  the final file. Intermediate directories created under the ssh
  user's home were therefore left `root:root 0o755`. That was latent
  until a later ansible run used stock ssh (or fastagent without
  become): the first task's `mkdir ~/.ansible/tmp/ansible-tmp-<ts>`
  then failed with `Permission denied` because the ssh user no longer
  had write access to its own `~/.ansible/tmp/`.

  Fixed by creating each missing intermediate segment individually and
  applying the `WriteFile` `owner`/`group` parameters (set to
  `remote_user` by the connection plugin's `put_file`) to each new
  segment. Pre-existing ancestors are left untouched, matching
  ansible's file module. If a host is already broken from an earlier
  release, fix it with `sudo chown -R <user>:<user> ~<user>/.ansible/`
  before re-running.

## 0.6.1 — April 22, 2026

### Bug fixes

- **Decrypt vault-encrypted source files in the copy fast path.** The
  fastagent copy action override read `src:` files directly with
  `open(source, "rb")`, bypassing ansible's normal vault handling. A
  task like `copy: src=garage-control/RATGDO_KEY dest=...` whose source
  was an `$ANSIBLE_VAULT;1.1;AES256` file therefore landed raw vault
  ciphertext on the remote host instead of the decrypted secret. Any
  consumer of the file (systemd `EnvironmentFile=`, an app reading the
  token, etc.) saw the ciphertext and malfunctioned; the secret was also
  left in plaintext ciphertext-form on disk, which is not what the
  playbook author asked for.

  Fixed by routing the source path through
  `self._loader.get_real_file(source, decrypt=True)`, matching how
  ansible's builtin copy action resolves the source. Unencrypted files
  are unaffected (the loader returns their original path); encrypted
  files are decrypted into a managed temp file before we read. If any
  host was deployed with 0.6.0 or earlier, check any file produced by a
  `copy:` task whose source was a vault file, and re-run the playbook
  with 0.6.1 to overwrite it.

## 0.6.0 — April 22, 2026

### Bug fixes

- **Apply task attrs to newly-created intermediate directories,
  matching ansible.** A `file:` task that created a deep directory
  tree with `owner`, `group`, or a restrictive `mode` only applied
  those attributes to the leaf directory. Any missing parents were
  still created by `os.MkdirAll` as `0755 root:root`, which diverged
  from ansible's `ensure_directory()` behavior and could break
  workloads that needed to traverse those intermediates as the target
  user. One concrete failure mode was rootless podman bind mounts
  under a freshly-created app-owned tree returning `statfs ...
  permission denied` because the parent directories stayed root-owned.

  Fixed by replacing the `MkdirAll` path with an
  ansible-matching directory walk that creates each missing segment
  individually and applies the task's owner/group/mode to every new
  intermediate. Existing ancestors are left untouched, again matching
  ansible's semantics. Regression coverage now checks both sides of
  that behavior: new intermediates receive the requested attributes,
  while pre-existing ancestors keep their current permissions.

## 0.5.9 — April 21, 2026

### Bug fixes

- **Route the command/copy/file/stat action overrides through a
  shared become-user helper.** 0.5.8 fixed `exec_command` to read
  `become_user` from `self._play_context` rather than the swallowed
  plugin, but the four action overrides still read
  `getattr(self._connection, "_become_user", None)` — an attribute
  0.5.8 deleted. `getattr` silently fell back to `None`, so command
  tasks with `become_user: "{{ app_user }}"` still hit the agent's
  Exec RPC with `become_user=None` and ran as root, tripping git's
  `dubious ownership` check on app-user-owned repos all over again.
  Same symptom as 0.5.7/0.5.8, different (and older) code path.

  Fixed by introducing `Connection.get_become_user()` as the single
  source of truth for "which user should the agent run this task
  as?". `exec_command` and all four action overrides now call it,
  and the copy/file/stat fallback guards (skip the fast path when
  becoming a non-root user) go through the same helper so they
  can't silently drift out of sync again.

## 0.5.8 — April 21, 2026

### Bug fixes

- **Read `become_user` from play_context, not the swallowed plugin.**
  0.5.7's `set_become_plugin` override captured the target user via
  `plugin.get_option("become_user")` and stored it on the connection.
  But ansible-core only populates those plugin options via
  `_set_plugin_options('become', ...)` when `connection.become is not
  None` (`task_executor.py:1085`) — and leaving `connection.become =
  None` is exactly what suppresses the `ActionBase` wrap that 0.5.7
  set out to avoid. So `get_option("become_user")` always returned
  the sudo plugin's default (`"root"`), which our code then mapped
  to "no wrap needed." Every become task ran as root.

  That was visible as git's `detected dubious ownership in repository
  at /opt/returns/data` when a root-run `git -C …` touched a
  `returns`-owned repo — the same CVE-2022-24765 protection that
  originally forced the 0.5.5 become rework.

  Fixed by reading `become_user` from `self._play_context.become_user`
  at `exec_command` time instead. Ansible templates that value from
  the task (`play_context.py:189`) before handing the play_context to
  the connection, so it reflects the task's actual `become_user`
  regardless of what the swallowed plugin's options look like.

## 0.5.7 — April 20, 2026

### Bug fixes

- **Suppress Ansible's redundant become wrap for every task, not just
  action overrides.** 0.5.5 made the agent handle become itself, and
  flipped `play_context.become = False` to stop Ansible from also
  wrapping commands. That worked for our action-plugin overrides
  (`file`, `copy`, `template`, ...) because those bypass
  `ActionBase._low_level_execute_command`, but modules without an
  override (e.g. `community.general.git_config`) still went through
  `_low_level_execute_command`, which checks `self._connection.become`
  — the *plugin object*, not the play_context flag. The ansible-side
  wrap was therefore still firing for those tasks, producing a
  `sudo -u returns sh -c …` outside our agent's own `sudo` wrap. On
  hosts where the target user isn't in `/etc/sudoers` (e.g. the
  dedicated `returns` app user) this failed with `returns is not in
  the sudoers file`.

  Fixed by overriding `Connection.set_become_plugin(plugin)` so we
  never attach the plugin to `self.become`. We capture the target
  user from `plugin.get_option("become_user")` for our own Exec RPC
  and leave `self.become = None`, which suppresses the
  `ActionBase._low_level_execute_command` wrap for every task
  regardless of whether there's an action override. The non-sudo
  become methods (`su`, `runas`, ...) still fall through to
  Ansible's built-in wrap, since the agent only knows how to drive
  `sudo`.

## 0.5.6 — April 20, 2026

### Bug fixes

- **Detect controller/daemon version skew.** Go's JSON decoder
  silently ignores unknown fields, so an older daemon that was still
  running on a host would accept RPCs that include new fields (the
  `become_user` field added in 0.5.5, for instance) and just drop
  them — running the command as root instead of as the requested
  user. Two defenses now make this impossible:

  1. The version is baked into the socket path
     (`/tmp/fastagent-root-{version}.sock` when become is in effect,
     `/tmp/fastagent-{version}.sock` otherwise). A 0.5.6 controller
     cannot reach a 0.5.5 daemon's socket, so `test -S <sock>` is an
     accurate proxy for "a daemon of the right version is running."
     The bootstrap path kills any fastagent daemon (any version) on
     the host before starting a fresh one, so the old daemon doesn't
     hang around consuming resources.

  2. `FastAgentClient.hello()` now compares the daemon's returned
     version against the expected version and raises
     `FastAgentVersionMismatch` on skew. `_try_local_socket` treats
     this like any other probe failure — the local socket is torn
     down and the caller falls through to the bootstrap path. This
     is belt-and-braces for cases where someone's hand-edited the
     socket path or the paths otherwise collide.

## 0.5.5 — April 20, 2026

### Bug fixes

- **Become now runs inside the agent.** 0.5.4 fixed the "user not in
  sudoers" regression by running the daemon as root, but that caused
  a new one: `command`/`shell` tasks with `become_user: X` ran as
  root on the remote side, which tripped git's CVE-2022-24765
  "dubious ownership" check against any repo owned by `X`, and in
  general diverged from ansible's semantics (files created owned by
  root, commands seeing root's environment). The controller now
  flips `play_context.become = False` to suppress ansible's own
  `sudo -u X sh -c …` wrapper and passes `become_user` through the
  `Exec` RPC instead. The agent wraps the command with
  `sudo -H -n -u X --` at dispatch time, so the target command runs
  as `X` with `X`'s HOME and environment — matching what SSH +
  ansible's classic become path would do.

  When `become_user` is `root` (the default), the daemon is already
  root, so the sudo wrap is skipped entirely.

### Security

- **Stat and ReadFile RPCs reject `become_user`.** Running these as
  root on behalf of a non-root `become_user` would be a permission
  leak (root can see files the target user can't). The agent now
  returns `unimplemented` if either RPC carries a `become_user`, and
  the corresponding `stat`/`file`/`copy` action overrides fall back
  to the builtin module (which goes through ansible's normal become
  path and runs as the target user) whenever `become_user` is set.

## 0.5.4 — April 20, 2026

### Bug fixes

- **Connection plugin: run the remote daemon as root in become mode.**
  0.5.2/0.5.3 launched the daemon as the target `become_user` (via
  `sudo -u <user>`). That was fine for sudoers but failed for any
  `become_user` that wasn't itself in `/etc/sudoers` (e.g. dedicated
  app users like `returns`): ansible's become layer still wraps
  every module with `sudo -u <user> /bin/sh -c …` and hands that
  wrapped command to the connection plugin, so the daemon — already
  running as `<user>` — executed `sudo` and hit
  `<user> is not in the sudoers file.` The daemon now runs as root
  (one instance per host), matching the invariant the `runuser`-
  dropping logic in `exec_command` was originally written against,
  and ansible's `sudo -u X` wrapper works because root can re-exec
  as any uid regardless of sudoers policy.

### Other changes

- Removed the 0.5.3 `system_agent_path` option. With the daemon
  running as root it can exec the binary from the connecting user's
  0700 home, so the `/usr/local/libexec/` staging dance is no longer
  needed. The one-path `agent_path` option (unchanged default
  `~/.ansible/fastagent/…`) covers every case.
- Remote socket path is now `/tmp/fastagent-root.sock` for all
  become tasks regardless of target `become_user`, replacing the
  per-user `/tmp/fastagent-<user>.sock` naming. Non-become tasks
  keep `/tmp/fastagent.sock`.

## 0.5.3 — April 20, 2026

### Bug fixes

- **Connection plugin: stage the agent under `/usr/local/libexec` for
  non-root `become_user`.** The default agent path
  (`~/.ansible/fastagent/`) lives inside the connecting user's home
  directory, which is typically mode 0700. That works for
  `become_user: root` (root bypasses DAC) but fails for any other
  `become_user`: sudo drops privileges before execve and the target
  uid cannot traverse `/home/<ssh_user>`, so the daemon never starts
  and the error surfaces as
  `fastagent: failed to start daemon: rc=1 / timeout waiting for
  socket`. The plugin now detects this case and stages the binary via
  `scp` to `/tmp/` followed by `sudo install -D -m 0755` into
  `/usr/local/libexec/fastagent/`, which is root-owned and
  world-traversable (0755), so any `become_user` can exec it. A new
  option `system_agent_path` (ansible var
  `fastagent_system_agent_path`) overrides this destination if a site
  needs something different. `become_user: root` and direct (non-
  become) execution keep the existing `~/.ansible/fastagent/` path.

## 0.5.2 — April 20, 2026

### Bug fixes

- **Connection plugin: kill the right daemon on bootstrap.** The kill
  step before starting a new daemon used `pkill -f 'fastagent --daemon'`,
  a literal pattern that never matched the real cmdline
  (`fastagent-X.Y.Z-OS-ARCH --daemon`, no space after `fastagent`).
  On a version upgrade the old daemon kept the socket bound, the new
  daemon failed to start, and the error surfaced as
  `fastagent: failed to start daemon: rc=1 / timeout waiting for
  socket`. The kill path now uses `pkill -F {socket}.pid` (integer-
  parsed from the daemon's own pid file, so a garbage or adversarial
  pid file can't be used to signal arbitrary PIDs) with a corrected
  backstop regex `fastagent[^ ]* --daemon`.

- **Connection plugin: detect stale SSH -L forwarders.** The fast-path
  `_try_local_socket` only checked that the local socket file existed
  and that `connect()` did not block. A stale forwarder pointing at a
  dead remote socket accepts the local connect, but the remote side's
  connect to the dead daemon returns ECONNREFUSED, so the first RPC
  read saw EOF and ansible reported
  `fastagent: no response (agent process may have exited)`. The plugin
  now sends a `Hello` inside the existing 2s probe timeout and only
  declares the fast path usable after a valid response; otherwise it
  closes the socket and falls through to bootstrap. Regression tests
  added in `plugins/connection/fastagent_test.py`.

## 0.5.1 — April 20, 2026

### Bug fixes

- **`file` action: infer `state=directory` for existing directories.** When
  a task omits `state` and the target path already exists as a directory,
  fastagent now matches `ansible.builtin.file`'s documented default and
  treats it as `state=directory`. Previously, fastagent defaulted to
  `state=file`, causing tasks that only set `mode`, `owner`, or `group` on
  an existing directory to fail. The inference logic was extracted into
  `plugins/module_utils/file_state.py` and covered by a new unit test suite
  in `tests/test_file_action.py`.

### Documentation

- **README: added one-shot install snippet for fastagent setup.**

## 0.5.0 — April 19, 2026

### New features

- **`pipelining` connection option.** The connection plugin now declares
  `has_pipelining = True` and a `pipelining` option matching SSH's
  surfaces (env `ANSIBLE_PIPELINING` / `ANSIBLE_SSH_PIPELINING` /
  `FASTAGENT_PIPELINING`, ini `[ssh_connection] pipelining`, vars
  `ansible_pipelining` / `ansible_ssh_pipelining`). With pipelining on,
  non-overridden modules skip the `put_file` round-trip and have their
  bytes piped via stdin — measured savings of ~10s/run on a converged
  plex deploy at home and ~25s/run from a higher-latency link.

- **Module shims for `copy`, `file`, `stat`, `command`.** Routing-only
  stubs added to `plugins/modules/`. They exist so the
  `collections: [kevinburke.fastagent]` play keyword resolves
  unqualified `copy:` / `file:` / `stat:` / `command:` to our collection
  and selects our action plugin override. Without these, the keyword
  only routed `apt` / `systemd` (the two existing module shims).

- **`FASTAGENT_TRACE=<file>` env var.** When set, every JSON-RPC call
  records `timestamp_ns\tmethod\tduration_ms\thint` to the named file
  (TSV). Useful for finding hot RPCs and overhead between RPCs without
  patching code.

### Bug fixes

- **`command:` action override sent unparsed cmd_string.** Tasks like
  `command: su - user -c 'cmd with spaces'` were forwarded to the
  agent as a single string and then split with `strings.Fields` on the
  Go side, which doesn't respect quotes — `su` received `--user` as a
  flag instead of as part of the quoted command body. The action
  plugin now sends `shlex.split(cmd_string)` as argv. The agent's
  `strings.Fields` cmd_string handling remains a footgun and is tracked
  in TODO.

- **Action plugin fallbacks used `ansible.legacy.X` instead of
  `ansible.builtin.X`.** Once a user wires up `library = .../fastagent/
  modules` in `ansible.cfg` (the documented setup that makes overrides
  fire fleet-wide), the shim modules sit in the `ansible.legacy`
  namespace and silently shadow the real builtins. Any
  `_execute_module(module_name="ansible.legacy.command", ...)` call
  then invoked the shim, which fails loudly. All fallback paths in
  `apt`, `command`, `file`, `stat`, `systemd` now use
  `ansible.builtin.X`.

- **`stdin_add_newline` mutated pipelined module bytes.** The agent's
  default of appending `\n` to stdin would corrupt module wrappers when
  pipelining is on. The connection plugin now passes
  `stdin_add_newline=False` so bytes go through verbatim.

### Documentation

- **README rewritten with measured numbers.** Updated the speedup
  claim to reflect what was actually measured on a converged plex
  deploy: 30s vs 57-69s baseline (~50% faster), not the previous
  "22s / 60% faster" memory. Added an honest framing about when the
  speedup grows (cold deploys, high-latency links, many small tasks)
  and where it bottoms out (Ansible's own per-task Python overhead).

- **Documented the routing-setup requirement.** Replaced the old
  "use unqualified module names" section with a concrete two-option
  setup story: legacy paths in `ansible.cfg` (recommended, one-line,
  fleet-wide) or per-play + per-role `collections:` keywords
  (collection-pure, more invasive). The previous version implicitly
  assumed the legacy resolution path that the collection migration
  had broken.

## 0.4.0 — April 16, 2026

### Bug fixes

- **Socket timeout not cleared after connect probe.** The 2-second timeout
  used to test the local forwarding socket was never cleared, so any module
  whose remote work took longer than 2 seconds (e.g. `ufw` reloading
  iptables) failed with "timed out". The timeout is now cleared to blocking
  after a successful connect, matching SSH behavior.

- **Local socket name collision between become and non-become modes.**
  A stale forwarding socket from a non-become run could be reused by a
  become run, forwarding to the wrong remote daemon. Socket paths now
  include the become user.

- **`runuser` called when become was disabled.** `exec_command` wrapped
  every command in `runuser -u <user>` when become was off, but the daemon
  runs as the connecting user in that case and `runuser` requires root.

- **macOS fork + SSL crash during binary download.** `urllib.urlopen` inside
  Ansible's forked worker process triggered a macOS fork-safety crash.
  Switched to `curl` in a subprocess.

### Other changes

- Packaged as an Ansible Collection (`kevinburke.fastagent`), installable
  via `ansible-galaxy collection install`.
- Published to Ansible Galaxy.
- Added `meta/runtime.yml` (`requires_ansible: ">=2.12.0"`).
- Added `scripts/release.sh` for one-command releases (build, tag, GitHub
  release, Galaxy publish).
- Added `scripts/check-versions.sh` to catch version mismatches across
  `fastagent.go`, `galaxy.yml`, and `plugins/connection/fastagent.py`.
- README rewritten around third-party install and verification.
- Clarified that unqualified module names are required for the speedup;
  the persistent connection alone does not outperform SSH ControlMaster.
- CI: fixed five pre-existing breakages, added version-check and
  collection-layout test steps, added connection plugin regression tests.

## 0.3.0

Initial public release. Persistent Go agent over SSH with Unix socket
forwarding, action plugin overrides for file/copy/template/service/package,
and `--allow-user` for socket access control.
