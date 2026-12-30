"""Exercise the compiled Host over private Unix sockets and real SQLite."""

import concurrent.futures
import fcntl
import hashlib
import json
import os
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
from contextlib import closing
from pathlib import Path


def read_payload(conn):
    def take(size):
        data = bytearray()
        while len(data) < size:
            more = conn.recv(size - len(data))
            if not more:
                raise EOFError()
            data.extend(more)
        return data

    return take(struct.unpack(">I", take(4))[0])


def send_payload(conn, payload):
    conn.sendall(struct.pack(">I", len(payload)) + payload)


def read_frame(conn):
    return json.loads(read_payload(conn))


def send_frame(conn, message):
    data = json.dumps(message).encode()
    send_payload(conn, data)


class Dom0(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, root, carrier=False):
        super().__init__(str(root / "dom0.sock"), Dom0Handler)
        self.carrier = carrier
        self.live = []
        self.destroyed = []
        self.launches = []
        self.overlays = []
        self.discarded_volumes = []
        self.fail_shutdown = False
        self.guest_address = None
        self.guest_rpc = None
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
            if "ImageInstalled" in request:
                send_frame(conn, {"Ok": True})
                return
            if "GuestAddress" in request and self.server.guest_address:
                send_frame(conn, {"Ok": self.server.guest_address})
                return
            if "OpenGuestRuntime" in request and self.server.guest_rpc:
                send_frame(conn, {"Ok": {"address": self.server.guest_rpc, "token": "fixture"}})
                return
            if "Overlay" in request:
                self.server.overlays.append(request["Overlay"])
                send_frame(conn, {"Ok": None})
                return
            if "Start" in request:
                launch = request["Start"]
                self.server.launches.append(launch)
                assert launch["boot"]["boot_token_hash"] == list(hashlib.sha256(bytes(launch["token"])).digest())
                entry = live(launch["boot"])
                self.server.live.append(entry)
                send_frame(conn, {"Ok": entry})
                return
            if "DiscardOverlay" in request:
                send_frame(conn, {"Ok": None})
                return
            if "DiscardVolume" in request:
                self.server.discarded_volumes.append(request["DiscardVolume"])
                send_frame(conn, {"Ok": None})
                return
            if "Shutdown" in request:
                if self.server.fail_shutdown:
                    send_frame(conn, {"Err": "Guest is unresponsive"})
                    return
                self.server.live = [
                    entry for entry in self.server.live if entry["boot"] != request["Shutdown"]
                ]
                send_frame(conn, {"Ok": None})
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


# Postcard ServerFrame::Done(Ok(Reply::Exec)), exit 0 with no signal or flags.
EXEC_OK = bytes((5, 0, 2)) + bytes(7)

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
        self.sql("PRAGMA user_version=4")
        self.assertIn("Unsupported VMM database", self.cli("phase", "reg", succeeds=False))
        self.assertEqual(self.sql("PRAGMA user_version"), [(4,)])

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
        self.sql("DROP TRIGGER event_status_add")
        self.sql("DROP TRIGGER event_status_change")
        for table in ("developer_events", "developer_shares", "developer_ports", "developer_volumes", "developer_images", "developer_configs"):
            self.sql(f"DROP TABLE {table}")
        self.sql("PRAGMA user_version=1")
        self.assertEqual(self.cli("phase", "reg"), "retiring")
        self.assertEqual(self.cli("retire", "t", "reg"), "retiring")
        self.assertEqual(self.sql("PRAGMA user_version"), [(3,)])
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

    def test_machine_configuration_clone_and_persistent_ports(self):
        self.assertEqual(
            self.cli("config-define", "define", "original", "machine", "image", "3", "6144", "[]"),
            "original",
        )
        self.cli("config-define", "invalid", "bad", "machine", "image", "3", "6144", '["sh"]', succeeds=False)
        self.assertEqual(self.cli("port-add", "loopback", "original", "18080", "80"), "127.0.0.1:18080")
        self.assertEqual(self.cli("port-add", "public", "original", "18081", "81", "--public"), "0.0.0.0:18081")
        self.sql("INSERT INTO developer_shares VALUES ('original','workspace','/fixture',1,1)")
        self.assertEqual(self.cli("config-clone", "clone", "original", "clone"), "clone")
        self.assertEqual(self.sql("SELECT preset,vcpus,memory_mib,command FROM developer_configs WHERE id='clone'"),
                         [("machine", 3, 6144, "[]")])
        self.assertEqual(json.loads(self.cli("port-list", "clone")),
                         [{"address": "127.0.0.1", "host_port": 18080, "guest_port": 80}])
        self.assertEqual(self.sql("SELECT config FROM developer_shares"), [("original",)])
        self.assertEqual(len(json.loads(self.cli("port-list", "original"))), 2)
        self.cli("port-rm", "remove", "clone", "18080")
        self.assertEqual(self.cli("port-list", "clone"), "[]")

    def test_machine_launch_uses_existing_workload_and_persists_overlay(self):
        dom0 = self.dom0()
        with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
            try:
                self.wait_for_socket(service)
                self.assertEqual(self.cli("run", "dev", "0" * 64, "--preset", "machine", "--cpus", "3", "--memory", "6144"), "dev")
                self.assertEqual(self.cli("stop", "dev"), "dev")
                self.assertEqual(self.cli("call", "start", "dev"), "dev")
                first, second = dom0.launches
                self.assertEqual(first["definition"]["entrypoint"], [])
                self.assertEqual(first["definition"]["command"], [])
                self.assertEqual(first["scope"]["limits"]["vcpus"], 3)
                self.assertEqual(first["scope"]["limits"]["max_ram_mb"], 6144)
                self.assertEqual(dom0.overlays[0], dom0.overlays[1])
                self.assertNotEqual(first["boot"]["instance_id"], second["boot"]["instance_id"])
            finally:
                if service.poll() is None:
                    service.terminate()
                service.wait(timeout=5)

    def test_stdio_mcp_tools_and_share_fences(self):
        self.dom0()
        self.cli("config-define", "def", "box", "machine", "0" * 64, "1", "512", "[]")
        shared = self.root / "approved"
        shared.mkdir()
        path = self.root / "outside"
        path.write_text("outside ShareGrant")
        (shared / "link").symlink_to(path)
        with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
            try:
                self.wait_for_socket(service)
                self.cli("share", "grant", "box", "files", str(shared))
                requests = [
                    {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"method": "tools/list"},
                    {"method": "resources/list"},
                    {"method": "prompts/list"},
                    {"method": "tools/call", "params": {"name": "share_grant", "arguments": {}}},
                    {"method": "tools/call", "params": {"name": "port_list", "arguments": {"id": "box", "bind": "0.0.0.0"}}},
                    {"method": "tools/call", "params": {"name": "network_tighten", "arguments": {"id": "box", "egress": "PublicInternet"}}},
                ]
                for source in ("../outside", str(path), "link"):
                    requests.append({"method": "tools/call", "params": {
                        "name": "file_copy", "arguments": {"id": "box", "share": "files", "source": source, "target": "x"},
                    }})
                requests.append({"method": "tools/call", "params": {"name": "sandbox_status", "arguments": {"id": "box"}}})
                lines = "".join(json.dumps({"jsonrpc": "2.0", "id": i, **request}) + "\n"
                                for i, request in enumerate(requests))
                mcp = subprocess.run([CLI, "mcp"], input=lines, text=True,
                                     env={**os.environ, "VMM_POOL": str(self.root)},
                                     capture_output=True, timeout=10, check=True)
                response = [json.loads(line) for line in mcp.stdout.splitlines()]
                self.assertEqual([reply["id"] for reply in response], list(range(len(requests))))
                self.assertEqual(response[0]["result"]["capabilities"], {"tools": {}})
                tools = {tool["name"]: tool for tool in response[1]["result"]["tools"]}
                self.assertEqual(len(tools), 16)
                self.assertTrue(tools["file_read"]["annotations"]["readOnlyHint"])
                self.assertTrue(tools["file_write"]["annotations"]["destructiveHint"])
                self.assertTrue({"sandbox_run", "sandbox_stop", "sandbox_delete", "proc_list", "proc_kill"} <= tools.keys())
                self.assertFalse({"share_grant", "share_revoke", "port_add", "pool_clear", "network_relax"} & tools.keys())
                self.assertEqual([reply["error"]["code"] for reply in response[2:5]], [-32601, -32601, -32602])
                self.assertTrue(all(reply["result"]["isError"] for reply in response[5:-1]))
                self.assertIn("ShareGrant", response[7]["result"]["content"][0]["text"])
                self.assertIn("ShareGrant", response[8]["result"]["content"][0]["text"])
                self.assertFalse(response[-1]["result"]["isError"])
            finally:
                if service.poll() is None:
                    service.terminate()
                    service.wait(timeout=5)

    def test_binary_log_reader_does_not_delay_retire_or_reconcile(self):
        dom0 = self.dom0()
        self.seed()
        dom0.live = [live(BOOT)]
        serial = self.root / "serial.log"
        sample = b"serial\x00\xff\n"
        serial.write_bytes(sample)
        with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
            try:
                self.wait_for_socket(service)
                result = subprocess.check_output([CLI, str(self.root), "logs"], timeout=5)
                self.assertEqual(result, sample)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                    stream.settimeout(5)
                    stream.connect(str(self.root / "vmm.sock"))
                    send_frame(stream, ["logs", "follow"])
                    self.assertEqual(read_payload(stream), b"\x00" + sample)
                    with serial.open("ab") as log:
                        log.write(sample * 200_000)
                    self.assertEqual(self.cli("call", "reconcile"), "scheduled")
                    self.assertEqual(self.cli("call", "retire", "retire", "reg"), "retiring")
                    self.assertEqual(self.cli("call", "phase", "reg"), "retired")
                    self.assertEqual(dom0.destroyed, [BOOT])
            finally:
                if service.poll() is None:
                    service.terminate()
                service.wait(timeout=5)

    def test_watch_replays_after_revision(self):
        self.dom0()
        self.cli("config-define", "define-watch", "box", "machine", "0" * 64, "1", "512", "[]")
        self.cli("port-add", "bind-watch", "box", "15555", "5555")
        with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
            try:
                self.wait_for_socket(service)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as watch:
                    watch.settimeout(5)
                    watch.connect(str(self.root / "vmm.sock"))
                    send_frame(watch, ["watch", "1"])
                    frame = read_payload(watch)
                    self.assertEqual(frame[0], 0)
                    self.assertEqual(json.loads(frame[1:]), {"revision": 2, "kind": "port_added", "sandbox": "box"})
                    self.assertEqual(self.cli("port", "rm", "box", "15555"), "15555")
                    self.assertEqual(json.loads(read_payload(watch)[1:]), {"revision": 3, "kind": "port_removed", "sandbox": "box"})
            finally:
                if service.poll() is None:
                    service.terminate()
                service.wait(timeout=5)

    def test_force_remove_keeps_named_volume_until_cli_volume_rm(self):
        dom0 = self.dom0()
        dom0.fail_shutdown = True
        with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
            try:
                self.wait_for_socket(service)
                self.cli("run", "box", "0" * 64, "--preset", "machine")
                with sqlite3.connect(self.root / "vmm.sqlite") as db:
                    db.execute("INSERT INTO developer_volumes(config,name) VALUES('box','data')")
                self.cli("stop", "box", succeeds=False)
                dom0.keep_after_destroy = True
                self.cli("rm", "box", succeeds=False)
                dom0.keep_after_destroy = False
                self.assertEqual(self.cli("rm", "box"), "box")
                self.assertEqual(dom0.destroyed, [dom0.launches[0]["boot"]] * 2)
                self.assertEqual(dom0.discarded_volumes, [])
                with sqlite3.connect(self.root / "vmm.sqlite") as db:
                    self.assertEqual(db.execute("SELECT name FROM developer_volumes").fetchall(), [("data",)])
                self.assertEqual(self.cli("volume", "rm", "box", "data"), "data")
                self.assertEqual(dom0.discarded_volumes, [["developer:box", "data"]])
                with sqlite3.connect(self.root / "vmm.sqlite") as db:
                    self.assertEqual(db.execute("SELECT name FROM developer_volumes").fetchall(), [])
            finally:
                if service.poll() is None:
                    service.terminate()
                service.wait(timeout=5)

    def start_exec_stream(self, *, interactive):
        stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        stream.settimeout(5)
        try:
            stream.connect(str(self.root / "vmm.sock"))
            send_frame(stream, ["guest-stream", json.dumps({
                "method": "exec", "sandbox": "box", "argv": ["cat"],
                "tty": {"rows": 24, "columns": 80} if interactive else None,
                "interactive": interactive,
            })])
        except BaseException:
            stream.close()
            raise
        return stream

    @unittest.skipUnless(os.environ.get("VMM_HOST_IO"), "set VMM_HOST_IO to the built Rust worker")
    def test_cli_pty_echo_of_large_input(self):
        dom0 = self.dom0()
        with socket.socket() as guest:
            guest.bind(("127.0.0.1", 0))
            guest.listen()
            guest.settimeout(8)
            dom0.guest_rpc = f"127.0.0.1:{guest.getsockname()[1]}"
            sample = bytes(range(256)) * 6144  # 1.5 MiB, including NUL and non-UTF-8
            greeting = b"g" * 8192
            with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
                try:
                    self.wait_for_socket(service)
                    self.cli("run", "box", "0" * 64, "--preset", "machine")

                    def echo():
                        with closing(guest.accept()[0]) as peer:
                            peer.settimeout(8)
                            self.assertEqual(read_payload(peer)[0], 0)
                            # Fill the downlink while the CLI is also sending input.
                            for _ in range(64):
                                send_payload(peer, b"\x00\x80\x40" + greeting)
                            while True:
                                data = read_payload(peer)
                                if data == b"\x02":
                                    break
                                self.assertEqual(data[0], 1)
                                send_payload(peer, b"\x00" + data[1:])
                            send_payload(peer, EXEC_OK)

                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        echoed = pool.submit(echo)
                        with subprocess.Popen(
                            [CLI, str(self.root), "exec", "-it", "box", "cat"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        ) as client:
                            try:
                                output, error = client.communicate(sample, timeout=12)
                            finally:
                                if client.poll() is None:
                                    client.terminate()
                                    client.wait(timeout=3)
                            echoed.result(timeout=10)
                            self.assertEqual(client.returncode, 0, error)
                            self.assertEqual(output, greeting * 64 + sample)
                finally:
                    if service.poll() is None:
                        service.terminate()
                    service.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("VMM_HOST_IO"), "set VMM_HOST_IO to the built Rust worker")
    def test_guest_retains_output_after_client_write_half_close(self):
        dom0 = self.dom0()
        with socket.socket() as guest:
            guest.bind(("127.0.0.1", 0))
            guest.listen()
            guest.settimeout(5)
            dom0.guest_rpc = f"127.0.0.1:{guest.getsockname()[1]}"
            with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
                try:
                    self.wait_for_socket(service)
                    self.cli("run", "box", "0" * 64, "--preset", "machine")
                    for interactive in (False, True):
                        with self.subTest(interactive=interactive), closing(self.start_exec_stream(interactive=interactive)) as stream:
                            stream.shutdown(socket.SHUT_WR)
                            with closing(guest.accept()[0]) as peer:
                                peer.settimeout(5)
                                self.assertEqual(read_payload(peer)[0], 0)
                                if interactive:
                                    self.assertEqual(read_payload(peer), b"\x02")
                                time.sleep(0.15)
                                send_payload(peer, b"\x00\x03out")
                                send_payload(peer, EXEC_OK)
                                self.assertEqual(read_payload(stream), b"\x00out")
                                self.assertEqual(read_frame(stream)["ok"]["exit"]["code"], 0)
                finally:
                    if service.poll() is None:
                        service.terminate()
                    service.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("VMM_HOST_IO"), "set VMM_HOST_IO to the built Rust worker")
    def test_abandoned_guest_streams_reap_workers_and_free_slots(self):
        dom0 = self.dom0()
        with socket.socket() as guest:
            guest.bind(("127.0.0.1", 0))
            guest.listen()
            guest.settimeout(5)
            dom0.guest_rpc = f"127.0.0.1:{guest.getsockname()[1]}"
            with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
                try:
                    self.wait_for_socket(service)
                    self.cli("run", "box", "0" * 64, "--preset", "machine")
                    for i in range(34):
                        with closing(self.start_exec_stream(interactive=i % 2 == 0)) as stream:
                            with closing(guest.accept()[0]) as peer:
                                peer.settimeout(5)
                                self.assertEqual(read_payload(peer)[0], 0)
                                stream.close()
                                while peer.recv(4096):
                                    pass

                    def children():
                        result = set()
                        for path in Path(f"/proc/{service.pid}/task").glob("*/children"):
                            try:
                                result.update(path.read_text().split())
                            except (FileNotFoundError, ProcessLookupError):
                                pass
                        return result

                    if sys.platform.startswith("linux"):
                        deadline = time.monotonic() + 5
                        while children() and time.monotonic() < deadline:
                            time.sleep(0.02)
                        self.assertEqual(children(), set(), "leaked or unreaped worker")

                    # The worker remains blocked on the Guest when the host is stopped.
                    with closing(self.start_exec_stream(interactive=True)), closing(guest.accept()[0]) as peer:
                        peer.settimeout(5)
                        self.assertEqual(read_payload(peer)[0], 0)
                        if sys.platform.startswith("linux"):
                            active = children()
                            self.assertEqual(len(active), 1)
                        service.terminate()
                        service.wait(timeout=5)
                        self.assertEqual(service.returncode, 0)
                        if sys.platform.startswith("linux"):
                            for pid in active:
                                self.assertFalse(Path(f"/proc/{pid}").exists(), "worker survived host shutdown")
                finally:
                    if service.poll() is None:
                        service.terminate()
                    service.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("VMM_HOST_IO"), "set VMM_HOST_IO to the built Rust worker")
    def test_real_worker_transfers_guest_pty_data_outside_control_loop(self):
        dom0 = self.dom0()
        with socket.socket() as guest:
            guest.bind(("127.0.0.1", 0))
            guest.listen()
            guest.settimeout(5)
            dom0.guest_rpc = f"127.0.0.1:{guest.getsockname()[1]}"
            with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
                try:
                    self.wait_for_socket(service)
                    self.cli("run", "box", "0" * 64, "--preset", "machine")
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                        stream.settimeout(5)
                        stream.connect(str(self.root / "vmm.sock"))
                        send_frame(stream, ["guest-stream", json.dumps({
                            "method": "exec", "sandbox": "box", "argv": ["cat"],
                            "tty": {"rows": 24, "columns": 80}, "interactive": True,
                        })])
                        with closing(guest.accept()[0]) as peer:
                            peer.settimeout(5)
                            self.assertEqual(read_payload(peer)[0], 0)  # ClientFrame::Hello
                            sample = b"pty\x00\xff"
                            send_payload(peer, bytes((0, len(sample))) + sample)  # ServerFrame::Stdout
                            self.assertEqual(read_payload(stream), b"\x00" + sample)
                            send_payload(stream, b"\x00" + sample)
                            self.assertEqual(read_payload(peer), bytes((1, len(sample))) + sample)
                            self.assertEqual(self.cli("call", "reconcile"), "scheduled")
                            self.assertEqual(self.cli("call", "retire", "t", "developer:box"), "retiring")
                            self.assertEqual(self.cli("call", "phase", "developer:box"), "retired")
                finally:
                    if service.poll() is None:
                        service.terminate()
                    service.wait(timeout=5)

    @unittest.skipUnless(os.environ.get("VMM_HOST_IO"), "set VMM_HOST_IO to the built Rust worker")
    def test_loopback_port_restores_after_host_restart(self):
        dom0 = self.dom0()
        with socket.socket() as guest:
            guest.bind(("127.0.0.1", 0))
            guest.listen()
            guest.settimeout(5)
            guest_port = guest.getsockname()[1]
            rpc_port = 2 if guest_port == 1 else 1
            dom0.guest_address = f"127.0.0.1:{rpc_port}"
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                host_port = reservation.getsockname()[1]

            def check_forwarding():
                deadline = time.monotonic() + 5
                while True:
                    try:
                        client = socket.create_connection(("127.0.0.1", host_port), timeout=2)
                        break
                    except ConnectionRefusedError:
                        if time.monotonic() > deadline:
                            self.fail("The loopback port did not bind")
                        time.sleep(0.02)
                with closing(client), closing(guest.accept()[0]) as remote:
                    client.settimeout(5)
                    remote.settimeout(5)
                    send_payload(client, b"request\x00")
                    self.assertEqual(read_payload(remote), b"request\x00")
                    send_payload(remote, b"reply\xff")
                    self.assertEqual(read_payload(client), b"reply\xff")

            for restarting in (False, True):
                with subprocess.Popen([CLI, str(self.root), "serve", *self.endpoint()]) as service:
                    try:
                        self.wait_for_socket(service)
                        if not restarting:
                            self.cli("run", "box", "0" * 64, "--preset", "machine")
                            self.assertEqual(self.cli("port", "add", "box", str(host_port), str(guest_port)),
                                             f"127.0.0.1:{host_port}")
                        check_forwarding()
                    finally:
                        if service.poll() is None:
                            service.terminate()
                        service.wait(timeout=5)


if __name__ == "__main__":
    CLI = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
