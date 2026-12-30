"""Exercise the compiled Host over private Unix sockets and real SQLite."""

import fcntl
import json
import socket
import socketserver
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


def read_frame(conn):
    def take(size):
        data = bytearray()
        while len(data) < size:
            more = conn.recv(size - len(data))
            if not more:
                raise EOFError()
            data.extend(more)
        return data

    return json.loads(take(struct.unpack(">I", take(4))[0]))


def send_frame(conn, message):
    data = json.dumps(message).encode()
    conn.sendall(struct.pack(">I", len(data)) + data)


class Dom0(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, root, carrier=False):
        super().__init__(str(root / "dom0.sock"), Dom0Handler)
        self.carrier = carrier
        self.live = []
        self.destroyed = []
        self.drop_reply = False
        self.error = None
        self.lock = (root / "carrier.lock").open("wb")
        if carrier:
            fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.thread = threading.Thread(target=self.serve_forever)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.thread.join(timeout=5)
        self.server_close()
        self.lock.close()
        if self.error:
            raise self.error


class Dom0Handler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(3)
        try:
            if self.server.carrier:
                assert read_frame(conn) == [1, {"OpenVsock": {"port": 8180}}]
                send_frame(conn, "Stream")
            version, request = read_frame(conn)
            assert version == 1
            if request == "Inspect":
                send_frame(conn, {"Ok": self.server.live})
                return
            boot = request["Destroy"]
            self.server.destroyed.append(boot)
            self.server.live = [
                entry for entry in self.server.live if entry[0]["boot"] != boot
            ]
            if self.server.drop_reply:
                self.server.drop_reply = False
                return
            send_frame(conn, {"Ok": None})
        except Exception as error:
            self.server.error = error


BOOT = {
    "sandbox": {"scope_id": "scope", "sandbox_id": "box", "generation_id": "gen"},
    "instance_id": "instance",
    "boot_token_hash": [72] * 32,
}


def live(boot, vm_id="vm", quiesced=False):
    return [{"boot": boot, "l4h_vm_id": vm_id}, quiesced]


class HostTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vmm-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def cli(self, *args, succeeds=True):
        result = subprocess.run(
            [CLI, str(self.root), *args],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        self.assertEqual(result.returncode == 0, succeeds, result.stdout)
        return result.stdout.strip()

    def sql(self, statement):
        with sqlite3.connect(self.root / "vmm.sqlite") as db:
            return db.execute(statement).fetchall()

    def dom0(self, carrier=False):
        server = Dom0(self.root, carrier)
        self.addCleanup(server.close)
        return server

    def seed(self):
        self.assertEqual(self.cli("register", "request", "reg"), "active")
        self.assertEqual(
            self.cli("record-boot", "boot", "reg", json.dumps(BOOT)), "recorded"
        )

    def wait_for_socket(self, service):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and service.poll() is None:
            if (self.root / "vmm.sock").is_socket():
                return
            time.sleep(0.02)
        self.fail("Managed service did not bind its socket")

    def test_wal_receipt_and_transaction_rollback(self):
        name = "registración-'"
        self.assertEqual(self.cli("register", "request", name), "active")
        self.assertEqual(self.cli("register", "request", name), "active")
        self.cli("register", "request", "new", succeeds=False)
        self.cli("register", "duplicate", name, succeeds=False)
        self.assertEqual(self.sql("PRAGMA journal_mode"), [("wal",)])
        self.assertEqual(self.sql("SELECT id FROM requests"), [("request",)])
        self.assertEqual(self.sql("SELECT id FROM registrations"), [(name,)])

    def test_reject_future_schema_without_mutating_it(self):
        self.cli("register", "request", "reg")
        self.sql("PRAGMA user_version=2")
        self.assertIn("Unsupported VMM database", self.cli("phase", "reg", succeeds=False))
        self.assertEqual(self.sql("PRAGMA user_version"), [(2,)])

    def test_retirement_resumes_after_dom0_applied_destroy_and_lost_reply(self):
        self.seed()
        dom0 = self.dom0()
        dom0.live = [live(BOOT)]
        dom0.drop_reply = True
        self.assertEqual(self.cli("retire", "retire", "reg"), "retiring")
        endpoint = ("linux", str(self.root / "dom0.sock"))
        self.cli("reconcile", *endpoint, succeeds=False)
        self.assertEqual(dom0.live, [])
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.cli("register", "new", "reg", succeeds=False)
        self.assertIn("retired=1", self.cli("reconcile", *endpoint))
        self.assertEqual(dom0.destroyed, [BOOT, BOOT])
        self.assertEqual(self.cli("phase", "reg"), "retired")
        self.assertEqual(self.cli("retire", "retire", "reg"), "retiring")
        self.cli("register", "new", "reg", succeeds=False)
        self.assertEqual(self.sql("SELECT * FROM boots"), [])

    def test_carrier_reconnect_checks_full_boot_identity(self):
        self.seed()
        carrier = self.dom0(carrier=True)
        carrier.live = [live(BOOT, quiesced=True)]
        endpoint = ("carrier", str(self.root / "carrier.lock"), str(self.root / "dom0.sock"))
        self.assertIn("adopted=1", self.cli("reconcile", *endpoint))
        self.assertEqual(self.sql("SELECT phase FROM observations"), [("quiesced",)])
        self.assertIn("adopted=1", self.cli("reconcile", *endpoint))
        carrier.live = [live(dict(BOOT, boot_token_hash=[0] * 32))]
        self.assertIn("unverified=1", self.cli("reconcile", *endpoint))
        self.assertEqual(carrier.destroyed, [])
        self.assertEqual(self.sql("SELECT phase FROM observations"), [("unverified",)])
        fcntl.flock(carrier.lock, fcntl.LOCK_UN)
        self.assertIn("does not hold its lock", self.cli("reconcile", *endpoint, succeeds=False))
        self.assertEqual(self.sql("SELECT phase FROM observations"), [("unverified",)])

    def test_pool_resolves_parent_alias_and_rejects_symlink_database(self):
        with tempfile.TemporaryDirectory(prefix="vmm-alias-", dir="/tmp") as tmp:
            alias = Path(tmp) / "real"
            alias.symlink_to(self.root, target_is_directory=True)
            pool = self.root / "pool with spaces"
            pool.mkdir(mode=0o700)
            self.root = alias / pool.name
            self.assertEqual(self.cli("register", "request", "reg"), "active")
            db = pool / "vmm.sqlite"
            db.rename(pool / "original.sqlite")
            db.symlink_to(pool / "original.sqlite")
            self.assertIn("SQLite open", self.cli("phase", "reg", succeeds=False))

    def test_retirement_preserves_vm_with_different_incarnation(self):
        self.seed()
        dom0 = self.dom0()
        dom0.live = [live(dict(BOOT, instance_id="other"))]
        self.cli("retire", "retire", "reg")
        endpoint = ("linux", str(self.root / "dom0.sock"))
        self.assertIn("Unverified VM", self.cli("reconcile", *endpoint, succeeds=False))
        self.assertEqual(dom0.destroyed, [])
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.assertIn(
            "another dom0 endpoint",
            self.cli("reconcile", "linux", str(self.root / "other.sock"), succeeds=False),
        )

    def test_managed_service_replays_results_and_holds_writer_lock(self):
        dom0 = self.dom0()
        endpoint = ("linux", str(self.root / "dom0.sock"))
        with subprocess.Popen(
            [CLI, str(self.root), "serve", *endpoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as service:
            try:
                self.wait_for_socket(service)
                self.assertIn("Pool writer", self.cli("register", "r", "reg", succeeds=False))
                self.assertEqual(self.cli("call", "register", "r", "reg"), "active")
                self.assertEqual(self.cli("call", "register", "r", "reg"), "active")
                self.assertEqual(self.cli("call", "phase", "reg"), "active")
            finally:
                if service.poll() is None:
                    service.terminate()
                output, _ = service.communicate(timeout=5)
            self.assertEqual(service.returncode, 0, output)
        self.assertEqual(self.cli("phase", "reg"), "active")
        self.assertEqual(dom0.destroyed, [])


if __name__ == "__main__":
    CLI = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
