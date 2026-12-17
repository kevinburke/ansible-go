"""End-to-end probe and forwarder discovery against real loopback sockets.

A forwarder whose remote daemon socket is gone still accepts local
connections; OpenSSH then closes or resets each one. These tests stand in
for that with Unix listeners in this process and never touch a real tunnel.
"""

import json
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/module_utils"))
import ssh_forwarders  # noqa: E402


class _Listener:
    """A Unix listener that treats each connection according to mode."""

    def __init__(self, path, mode):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen()
        self.mode = mode
        self.held = []
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        if self.mode == "close":
            # Read the request first, so the peer sees a clean EOF.
            conn.makefile("rb").readline()
            conn.close()
        elif self.mode == "reset":
            # Wait for the request so it is unread when the connection
            # closes: Linux then reports ECONNRESET to the peer, as with
            # the production "Connection reset by peer".
            conn.recv(1, socket.MSG_PEEK)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()
        elif self.mode == "hello":
            request = json.loads(conn.makefile("rb").readline())
            conn.sendall(json.dumps({"id": request["id"], "result": {"version": "x"}}).encode() + b"\n")
            conn.close()
        else:  # hang
            self.held.append(conn)

    def close(self):
        self.sock.close()
        for conn in self.held:
            conn.close()
        self.thread.join(timeout=5)


class TestProbe(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="fa-probe-")
        self.addCleanup(directory.cleanup)
        self.path = directory.name + "/local.sock"

    def _listen(self, mode):
        listener = _Listener(self.path, mode)
        self.addCleanup(listener.close)
        return listener

    def test_missing_socket_is_absent(self):
        self.assertEqual(ssh_forwarders.probe(self.path, "test", 1)[0], ssh_forwarders.ABSENT)

    def test_socket_file_without_listener_is_refused(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(self.path)
        self.assertEqual(ssh_forwarders.probe(self.path, "test", 1)[0], ssh_forwarders.REFUSED)

    def test_accepted_then_closed_or_reset_is_dead(self):
        for mode, expected in (("close", "closed without a reply"), ("reset", "reset by peer")):
            with self.subTest(mode=mode):
                if os.path.exists(self.path):
                    os.remove(self.path)
                listener = _Listener(self.path, mode)
                try:
                    outcome, detail = ssh_forwarders.probe(self.path, "test", 5)
                finally:
                    listener.close()
                self.assertEqual(outcome, ssh_forwarders.DEAD, detail)
                self.assertIn("accepted", detail)
                self.assertIn(expected, detail)

    def test_daemon_reply_is_alive(self):
        self._listen("hello")
        self.assertEqual(ssh_forwarders.probe(self.path, "test", 5),
                         (ssh_forwarders.ALIVE, "daemon answered"))

    def test_silence_is_unknown_not_dead(self):
        self._listen("hang")
        outcome, detail = ssh_forwarders.probe(self.path, "test", 0.2)
        self.assertEqual(outcome, ssh_forwarders.UNKNOWN)
        self.assertIn("no answer", detail)


@unittest.skipUnless(ssh_forwarders.supported(), "forwarder discovery reads Linux /proc and sock_diag")
class TestScan(unittest.TestCase):
    def test_only_the_listener_at_the_current_pathname_is_current(self):
        with tempfile.TemporaryDirectory(prefix="fa-scan-") as directory:
            path = directory + "/local.sock"
            old = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(old.close)
            old.bind(path)
            old.listen()
            own = Path("/proc/self/cmdline").read_bytes().decode().rstrip("\0").split("\0")
            match = lambda argv: path if argv == own else None  # noqa: E731

            def mine():
                return [row for row in ssh_forwarders.scan(match) if row["pid"] == os.getpid()]

            rows = mine()
            self.assertEqual(len(rows), 1, rows)
            self.assertTrue(rows[0]["current"])
            self.assertTrue(rows[0]["ownership_verified"])
            self.assertEqual(rows[0]["executable"], os.path.realpath(f"/proc/{os.getpid()}/exe"))

            # Unlink and rebind: the old listener is now an unreachable
            # duplicate with the same pathname; the new one is current.
            os.remove(path)
            new = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(new.close)
            new.bind(path)
            new.listen()
            rows = mine()
            self.assertEqual(len(rows), 1, rows)
            self.assertEqual(len(rows[0]["listeners"]), 2)
            self.assertTrue(rows[0]["current"])
            new.close()
            os.remove(path)
            self.assertFalse(mine()[0]["current"])


if __name__ == "__main__":
    unittest.main()
