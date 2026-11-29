"""RPC relay ordering, at-most-once dispatch and subprocess lifecycle."""

import contextlib
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest

UTILS = Path(__file__).resolve().parents[1] / "plugins/module_utils"
sys.path.insert(0, str(UTILS))
import fastagent_client
import rpc_relay

VERSION = "0.14.0"


class Backend(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, path):
        self.requests = []
        self.changes = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        super().__init__(path, BackendHandler)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.release.set()
        self.shutdown()
        self.server_close()
        self.thread.join(timeout=5)


class BackendHandler(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            request = json.loads(line)
            self.server.requests.append(request)
            method = request["method"]
            if method == "Hello":
                result = {"version": VERSION, "capabilities": []}
            elif method == "Reject":
                self.wfile.write((json.dumps({"id": request["id"], "error": {
                    "code": -123, "message": "rejected"}}) + "\n").encode())
                self.wfile.flush()
                continue
            else:
                self.server.changes += 1
                if method in ("Slow", "Drop"):
                    self.server.entered.set()
                    if not self.server.release.wait(5):
                        return
                if method == "Drop":
                    return  # mutation happened, reply lost
                result = {"number": self.server.changes, "echo": request["params"]}
            self.wfile.write((json.dumps({"id": request["id"], "result": result}) + "\n").encode())
            self.wfile.flush()


@contextlib.contextmanager
def client_at(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(path)
    client = fastagent_client.FastAgentClient(sock.makefile("wb"), sock.makefile("rb"))
    try:
        yield client
    finally:
        for stream in client.streams():
            stream.close()
        sock.close()


class RelayTest(unittest.TestCase):
    def setUp(self):
        # Honor TMPDIR: CI makes /tmp read-only. Keep socket paths short.
        self.tmp = tempfile.TemporaryDirectory(prefix="fa-r-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = Backend(str(self.root / "backend.sock"))
        self.addCleanup(self.backend.close)
        self.socket = str(self.root / "relay.sock")

    def launch(self):
        process = rpc_relay.launch(self.socket, str(self.root / "backend.sock"), VERSION)

        def stop():
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)

        self.addCleanup(stop)
        return process

    def test_successive_workers_reuse_one_verified_channel_and_remap_ids(self):
        self.launch()
        for i in range(5):
            with client_at(self.socket) as client:
                client.hello(VERSION)
                result = client.call("Change", {"worker": i})
                self.assertEqual(result, {"number": i + 1, "echo": {"worker": i}})
        hellos = [r for r in self.backend.requests if r["method"] == "Hello"]
        self.assertEqual(len(hellos), 1)
        ids = [r["id"] for r in self.backend.requests]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(os.stat(self.socket).st_mode & 0o777, 0o600)

    def test_agent_error_does_not_poison_later_requests(self):
        self.launch()
        with client_at(self.socket) as client:
            client.hello(VERSION)
            with self.assertRaises(fastagent_client.FastAgentError) as error:
                client.call("Reject", {})
            self.assertEqual(error.exception.code, -123)
            self.assertEqual(client.call("Change", {})["number"], 1)

    def test_stale_socket_is_replaced_under_the_lifetime_lock(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(self.socket)
            os.chmod(self.socket, 0o600)
        self.launch()
        with client_at(self.socket) as client:
            client.hello(VERSION)
            self.assertEqual(client.call("Change", {})["number"], 1)

    def test_replay_tokens_are_rejected_before_dispatch(self):
        self.launch()
        with client_at(self.socket) as client:
            client.hello(VERSION)
            writer, reader = client.streams()
            writer.write(b'{"id":2,"method":"Change","params":{},"once":"token"}\n')
            writer.flush()
            self.assertEqual(reader.readline(), b"")
        self.assertEqual(self.backend.changes, 0)

    def test_version_mismatch_and_missing_hello_cannot_dispatch_mutations(self):
        self.launch()
        with client_at(self.socket) as client:
            with self.assertRaises(fastagent_client.FastAgentVersionMismatch):
                client.hello("wrong-version")
        with client_at(self.socket) as client:
            with self.assertRaises(IOError):
                client.call("Change", {})
        self.assertEqual(self.backend.changes, 0)

    def test_lost_backend_reply_is_not_replayed_and_stops_the_relay(self):
        process = self.launch()
        self.backend.release.set()
        with client_at(self.socket) as client:
            client.hello(VERSION)
            with self.assertRaisesRegex(IOError, "outcome unknown"):
                client.call("Drop", {})
            self.assertTrue(client.broken)
        self.assertNotEqual(process.wait(timeout=5), 0)
        self.assertEqual(self.backend.changes, 1)
        self.assertEqual([r["method"] for r in self.backend.requests], ["Hello", "Drop"])
        self.assertFalse(Path(self.socket).exists())

    def test_queued_requests_do_not_run_after_backend_failure(self):
        process = self.launch()
        errors = []
        with client_at(self.socket) as first, client_at(self.socket) as second:
            first.hello(VERSION)
            second.hello(VERSION)

            def call(client, method):
                try:
                    client.call(method, {})
                except IOError as exc:
                    errors.append(exc)

            one = threading.Thread(target=call, args=(first, "Drop"))
            two = threading.Thread(target=call, args=(second, "Change"))
            one.start()
            self.assertTrue(self.backend.entered.wait(3))
            two.start()
            self.backend.release.set()
            for thread in (one, two):
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 2)
        process.wait(timeout=5)
        self.assertEqual(self.backend.changes, 1)

    def test_idle_server_exits_and_unlinks_its_socket(self):
        ready_read, ready_write = os.pipe()
        self.addCleanup(os.close, ready_read)
        errors = []

        def serve():
            try:
                rpc_relay.serve(self.socket, str(self.root / "backend.sock"), VERSION,
                                ready_write, idle_seconds=0.05)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve)
        thread.start()
        readable, _, _ = select.select([ready_read], [], [], 3)
        self.assertTrue(readable)
        self.assertEqual(os.read(ready_read, 64), b"ready\n")
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertFalse(Path(self.socket).exists())

    def test_disconnected_frontend_is_drained_without_corrupting_next_reply(self):
        self.launch()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        sock.connect(self.socket)
        stream = sock.makefile("rwb")
        stream.write((json.dumps({"id": 1, "method": "Hello", "params": {"version": VERSION}}) + "\n").encode())
        stream.flush()
        self.assertEqual(json.loads(stream.readline())["id"], 1)
        stream.write(b'{"id":2,"method":"Slow","params":{}}\n')
        stream.flush()
        self.assertTrue(self.backend.entered.wait(3))
        sock.shutdown(socket.SHUT_RDWR)
        stream.close()
        self.backend.release.set()
        with client_at(self.socket) as client:
            client.hello(VERSION)
            self.assertEqual(client.call("Change", {"next": True}),
                             {"number": 2, "echo": {"next": True}})
        self.assertEqual(self.backend.changes, 2)

    def test_parallel_workers_are_serialized_with_correct_response_ids(self):
        self.launch()
        results = []
        errors = []
        workers = 40
        barrier = threading.Barrier(workers)

        def worker(index):
            try:
                with client_at(self.socket) as client:
                    client.hello(VERSION)
                    barrier.wait(timeout=5)
                    result = client.call("Change", {"worker": index})
                    results.append((index, result))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=6)
            self.assertFalse(thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(len(results), workers)
        self.assertEqual(sorted(r["number"] for _, r in results), list(range(1, workers + 1)))
        self.assertTrue(all(r["echo"] == {"worker": i} for i, r in results))

    def test_startup_probe_timeout_does_not_limit_later_operations(self):
        self.launch()
        release = threading.Timer(2.2, self.backend.release.set)
        release.start()
        self.addCleanup(release.join)
        with client_at(self.socket) as client:
            client.hello(VERSION)
            self.assertEqual(client.call("Slow", {})["number"], 1)

    def test_idle_expiry_does_not_interrupt_active_work(self):
        relay = rpc_relay.Relay(None, {"version": VERSION}, idle_seconds=0.01)
        with relay.activity():
            time.sleep(0.02)
            self.assertFalse(relay.expired())
        self.assertFalse(relay.expired())
        time.sleep(0.02)
        self.assertTrue(relay.expired())

    def test_unsafe_socket_and_lock_paths_are_rejected(self):
        path = self.root / "unsafe"
        path.write_text("do not replace")
        for name in [path, self.root / "symlink"]:
            if name != path:
                name.symlink_to(path)
            with self.assertRaises(OSError):
                rpc_relay.check_socket(str(name))
        self.assertEqual(path.read_text(), "do not replace")
        path.chmod(0o666)
        with self.assertRaises(OSError):
            rpc_relay.private_file(str(path))
        with self.assertRaises(OSError):
            rpc_relay.private_file(str(self.root / "symlink"))

    def test_wrong_backend_version_fails_startup(self):
        with self.assertRaisesRegex(OSError, "did not become ready"):
            rpc_relay.launch(self.socket, str(self.root / "backend.sock"), "wrong-version")
        self.assertEqual(self.backend.changes, 0)
        self.assertFalse(Path(self.socket).exists())


if __name__ == "__main__":
    unittest.main()
