"""Exercise the compiled Host over private Unix sockets and real SQLite."""

import fcntl
import json
import socketserver
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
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
        self.keep_after_destroy = False
        self.inspections = 0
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
                self.server.inspections += 1
                send_frame(conn, {"Ok": self.server.live})
                return
            boot = request["Destroy"]
            self.server.destroyed.append(boot)
            if not self.server.keep_after_destroy:
                self.server.live = [
                    entry for entry in self.server.live if entry["boot"] != boot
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


def live(boot, vm_id="vm", quiesced=False, state="verified"):
    return {"boot": boot, "l4h_vm_id": vm_id, "quiesced": quiesced, "state": state}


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
        with closing(sqlite3.connect(self.root / "vmm.sqlite")) as db, db:
            return db.execute(statement).fetchall()

    def dom0(self, carrier=False):
        server = Dom0(self.root, carrier)
        self.addCleanup(server.close)
        return server

    def endpoint(self, carrier=False):
        socket = str(self.root / "dom0.sock")
        if carrier:
            return ("carrier", str(self.root / "carrier.lock"), socket)
        return ("linux", socket)

    def seed(self, carrier=False):
        self.assertEqual(self.cli("register", "request", "reg"), "active")
        self.assertIn(
            "reconciliation is pending",
            self.cli("record-boot", "boot", "reg", json.dumps(BOOT), succeeds=False),
        )
        self.assertEqual(
            self.cli("record-boot", "boot", "reg", json.dumps(BOOT), *self.endpoint(carrier)),
            "recorded",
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
        self.sql("PRAGMA user_version=3")
        self.assertIn("Unsupported VMM database", self.cli("phase", "reg", succeeds=False))
        self.assertEqual(self.sql("PRAGMA user_version"), [(3,)])

    def test_retirement_resumes_after_dom0_applied_destroy_and_lost_reply(self):
        dom0 = self.dom0()
        self.seed()
        dom0.live = [live(BOOT)]
        dom0.drop_reply = True
        self.assertEqual(self.cli("retire", "retire", "reg"), "retiring")
        endpoint = ("linux", str(self.root / "dom0.sock"))
        report = self.cli("reconcile", *endpoint)
        self.assertIn("blocked=1", report)
        self.assertIn("unowned=0", report)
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
        carrier = self.dom0(carrier=True)
        self.seed(carrier=True)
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
        dom0 = self.dom0()
        self.seed()
        dom0.live = [live(dict(BOOT, instance_id="other"))]
        self.cli("retire", "retire", "reg")
        endpoint = ("linux", str(self.root / "dom0.sock"))
        self.assertIn("Unverified VM", self.cli("reconcile", *endpoint))
        self.assertEqual(dom0.destroyed, [])
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.assertIn(
            "another dom0 endpoint",
            self.cli("reconcile", "linux", str(self.root / "other.sock"), succeeds=False),
        )

    def test_retiring_vm_stays_visible_and_other_registration_finishes(self):
        dom0 = self.dom0()
        self.seed()
        self.cli("register", "other", "other")
        self.cli("retire", "other-retire", "other")
        self.cli("retire", "retire", "reg")
        dom0.live = [live(BOOT, state="retiring")]
        dom0.keep_after_destroy = True
        report = self.cli("reconcile", *self.endpoint())
        self.assertIn("blocked=1", report)
        self.assertIn("retired=1", report)
        self.assertIn("absent=0", report)
        self.assertEqual(self.cli("phase", "other"), "retired")
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.assertEqual(json.loads(self.cli("observations", "reg"))[0]["phase"], "unverified")
        dom0.live = [live(BOOT, state="unverified")]
        dom0.destroyed.clear()
        self.assertIn("blocked=1", self.cli("reconcile", *self.endpoint()))
        self.assertEqual(dom0.destroyed, [BOOT])

    def test_retirement_destroys_matching_vm_without_guest_health(self):
        dom0 = self.dom0()
        self.seed()
        dom0.live = [live(BOOT, vm_id="known")]
        self.assertIn("adopted=1", self.cli("reconcile", *self.endpoint()))
        self.cli("retire", "retire", "reg")
        for candidate in (live(BOOT, vm_id="different", state="unverified"),
                          live(None, vm_id="known", state="unverified")):
            dom0.live = [candidate]
            self.assertIn("blocked=1", self.cli("reconcile", *self.endpoint()))
            self.assertEqual(dom0.destroyed, [])
        dom0.live = [live(BOOT, vm_id="known", state="unverified")]
        report = self.cli("reconcile", *self.endpoint())
        self.assertIn("retired=1", report)
        self.assertIn("unowned=0", report)
        self.assertEqual(dom0.destroyed, [BOOT])
        self.assertEqual(self.cli("phase", "reg"), "retired")

    def test_absent_releases_id_and_admits_only_one_replacement(self):
        dom0 = self.dom0()
        self.seed()
        dom0.live = [live(BOOT)]
        self.assertIn("adopted=1", self.cli("reconcile", *self.endpoint()))
        next_boot = dict(BOOT, instance_id="next")
        self.cli("record-boot", "next", "reg", json.dumps(next_boot), *self.endpoint(), succeeds=False)
        dom0.live = []
        self.assertIn("absent=1", self.cli("reconcile", *self.endpoint()))
        self.assertEqual(self.sql("SELECT vm_id FROM observations"), [(None,)])
        self.assertEqual(
            self.cli("record-boot", "next", "reg", json.dumps(next_boot), *self.endpoint()),
            "recorded",
        )
        self.assertEqual(self.sql("SELECT count(*) FROM boots"), [(1,)])
        self.assertEqual(json.loads(self.cli("observations", "reg"))[0]["phase"], "pending")
        dom0.live = [live(next_boot)]
        self.assertIn("adopted=1", self.cli("reconcile", *self.endpoint()))

    def test_v1_migration_keeps_tombstone_and_receipts(self):
        self.cli("register", "r", "reg")
        self.cli("retire", "t", "reg")
        self.sql("ALTER TABLE pool ADD COLUMN reconcile_epoch INTEGER NOT NULL DEFAULT 0")
        self.sql("PRAGMA user_version=1")
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.assertEqual(self.cli("retire", "t", "reg"), "retiring")
        self.assertEqual(self.sql("PRAGMA user_version"), [(2,)])
        columns = self.sql("PRAGMA table_info(pool)")
        self.assertNotIn("reconcile_epoch", [col[1] for col in columns])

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
                self.assertEqual(self.cli("call", "observations", "reg"), "[]")
                self.assertEqual(dom0.inspections, 1)
                time.sleep(5.2)
                self.assertEqual(dom0.inspections, 1)
                self.assertEqual(self.cli("call", "reconcile"), "scheduled")
                self.assertEqual(self.cli("call", "phase", "reg"), "active")
                self.assertEqual(dom0.inspections, 2)
                self.assertEqual(self.cli("call", "retire", "t", "reg"), "retiring")
                self.assertEqual(self.cli("call", "phase", "reg"), "retired")
            finally:
                if service.poll() is None:
                    service.terminate()
                output, _ = service.communicate(timeout=5)
            self.assertEqual(service.returncode, 0, output)
        self.assertEqual(self.cli("phase", "reg"), "retired")
        self.assertEqual(dom0.destroyed, [])


if __name__ == "__main__":
    CLI = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
