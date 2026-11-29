"""Controller-local RPC relay, preserving one SSH channel across task workers.

The relay is deliberately serial. A failed backend call closes the relay;
neither that request nor queued requests are replayed. A later task may start
a new relay. Losing a frontend does not discard an outstanding backend reply:
we consume it before accepting another request on the shared channel.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import select
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time

if __package__:
    from .fastagent_client import FastAgentClient, FastAgentError
else:
    from fastagent_client import FastAgentClient, FastAgentError

# Same request size bound as the Go server.
MAX_REQUEST = 64 * 1024 * 1024
IDLE_SECONDS = 60
STARTUP_SECONDS = 30
_CHILDREN = []


def private_file(path, *, append=False):
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    if append:
        flags |= os.O_APPEND
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        os.close(fd)
        raise OSError(f"refusing unsafe relay file {path}")
    return fd


def check_socket(path):
    info = os.lstat(path)
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise OSError(f"refusing unsafe relay socket {path}")
    return info


class Relay:
    def __init__(self, backend, hello, *, idle_seconds=IDLE_SECONDS):
        self.backend = backend
        self.hello = hello
        self.idle_seconds = idle_seconds
        self.lock = threading.Lock()
        self.activity_lock = threading.Lock()
        self.dead = threading.Event()
        self.active = 0
        self.last_activity = time.monotonic()

    @contextlib.contextmanager
    def activity(self):
        with self.activity_lock:
            self.active += 1
        try:
            yield
        finally:
            with self.activity_lock:
                self.active -= 1
                self.last_activity = time.monotonic()

    def expired(self):
        with self.activity_lock:
            return self.active == 0 and time.monotonic() - self.last_activity >= self.idle_seconds

    def handle(self, connection):
        connection.settimeout(self.idle_seconds)
        verified = False
        with connection.makefile("rwb") as stream:
            while not self.dead.is_set():
                line = stream.readline(MAX_REQUEST + 1)
                if not line:
                    return
                if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
                    raise ValueError("relay request exceeds the Go server's limit")
                request = json.loads(line)
                if (not isinstance(request, dict) or type(request.get("id")) is not int
                        or not isinstance(request.get("method"), str)
                        or not isinstance(request.get("params"), dict)
                        or set(request) != {"id", "method", "params"}):
                    # In particular, reject the direct client's "once" token
                    # rather than silently dropping its replay protection.
                    # Relay clients verify Hello before sending any operation.
                    raise ValueError("invalid relay request")
                with self.activity():
                    if request["method"] == "Hello":
                        # This is the exact Hello from the channel we still
                        # own. If that channel dies, the next call fails; we
                        # never reconnect underneath this version handshake.
                        result = self.hello
                        verified = request["params"].get("version") == result["version"]
                    elif not verified:
                        raise ValueError("a matching Hello is required before RPCs")
                    else:
                        with self.lock:
                            if self.dead.is_set():
                                return
                            try:
                                result = self.backend.call(request["method"], request["params"])
                            except FastAgentError as exc:
                                # Agent errors have a known response. They
                                # must not poison unrelated later requests.
                                response = {"id": request["id"], "error": {
                                    "code": exc.code, "message": exc.message}}
                                stream.write((json.dumps(response) + "\n").encode())
                                stream.flush()
                                continue
                            except Exception:
                                self.dead.set()
                                # EOF tells the caller its execution outcome
                                # is unknown. Nothing is automatically retried.
                                return
                    stream.write((json.dumps({"id": request["id"], "result": result}) + "\n").encode())
                    stream.flush()
                    if not verified:
                        return


class RelayServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = False
    # Let Ansible's fork setting bound the workers. A smaller hard cap on
    # connected frontends would reject legitimate delegate_to bursts.
    request_queue_size = 128

    def __init__(self, path, relay):
        self.relay = relay
        super().__init__(path, RelayHandler)


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.server.relay.handle(self.request)
        except (OSError, ValueError, UnicodeError):
            # Malformed/disconnected frontend: EOF is a visible error to its
            # caller. Do not log command arguments or file contents.
            return


def serve(path, backend_path, version, ready_fd, *, idle_seconds=IDLE_SECONDS):
    lease = private_file(path + ".serve.lock")
    listener = None
    backend_socket = None
    backend = None
    inode = None
    try:
        deadline = time.monotonic() + STARTUP_SECONDS
        while True:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("previous RPC relay still owns its socket")
                time.sleep(0.05)
        try:
            check_socket(path)
        except FileNotFoundError:
            pass
        else:
            os.unlink(path)
        backend_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        backend_socket.settimeout(2)
        backend_socket.connect(backend_path)
        backend = FastAgentClient(backend_socket.makefile("wb"), backend_socket.makefile("rb"))
        hello = backend.hello(version)
        backend_socket.settimeout(None)
        relay = Relay(backend, hello, idle_seconds=idle_seconds)
        # Ensure the listener is private from the instant it is bound.
        previous_umask = os.umask(0o177)
        try:
            listener = RelayServer(path, relay)
        finally:
            os.umask(previous_umask)
        inode = os.lstat(path).st_ino
        listener.timeout = min(0.1, idle_seconds)
        os.write(ready_fd, b"ready\n")
        os.close(ready_fd)
        ready_fd = -1
        while not relay.dead.is_set() and not relay.expired():
            listener.handle_request()
        if relay.dead.is_set():
            raise OSError("RPC relay backend failed; no request was replayed")
    finally:
        if ready_fd >= 0:
            os.close(ready_fd)
        if listener is not None:
            listener.server_close()
        if backend is not None:
            for stream in backend.streams():
                with contextlib.suppress(OSError):
                    stream.close()
        if backend_socket is not None:
            backend_socket.close()
        if inode is not None:
            try:
                if check_socket(path).st_ino == inode:
                    os.unlink(path)
            except FileNotFoundError:
                pass
        os.close(lease)


def launch(path, backend_path, version):
    """Start one relay under the connection plugin's existing setup lock."""
    log_fd = private_file(path + ".log", append=True)
    ready_read, ready_write = os.pipe()
    process = None
    try:
        # Backend tracing would otherwise double-count the worker's trace.
        env = dict(os.environ, FASTAGENT_TRACE="")
        process = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--socket", path,
             "--backend", backend_path, "--agent-version", version,
             "--ready-fd", str(ready_write)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log_fd,
            pass_fds=(ready_write,), start_new_session=True, env=env,
        )
        os.close(ready_write)
        ready_write = -1
        readable, _, _ = select.select([ready_read], [], [], STARTUP_SECONDS)
        if not readable or os.read(ready_read, 64) != b"ready\n":
            raise OSError(f"RPC relay did not become ready; see {path}.log")
    except BaseException:
        if process is not None:
            process.terminate()
            process.wait(timeout=5)
        raise
    finally:
        os.close(log_fd)
        os.close(ready_read)
        if ready_write >= 0:
            os.close(ready_write)
    # Ansible workers exit via os._exit. Retain our child until then rather
    # than having Popen.__del__ warn about an intentionally detached relay.
    _CHILDREN[:] = [child for child in _CHILDREN if child.poll() is None]
    _CHILDREN.append(process)
    return process


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version="fastagent RPC relay 1")
    parser.add_argument("--socket", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--agent-version", required=True)
    parser.add_argument("--ready-fd", required=True, type=int)
    args = parser.parse_args()
    serve(args.socket, args.backend, args.agent_version, args.ready_fd)


if __name__ == "__main__":
    main()
