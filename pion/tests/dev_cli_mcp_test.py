"""End-to-end mock dom0, carrier, OCI registry, CLI, and 6-tool MCP tests for vmm."""

import fcntl
import hashlib
import http.server
import json
import os
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from io import BytesIO
from pathlib import Path


def encode_varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v == 0:
            out.append(b)
            return bytes(out)
        out.append(b | 0x80)


def encode_zigzag(v: int) -> int:
    return (v << 1) ^ (v >> 63) if v < 0 else (v << 1)


def decode_varint(buf: bytes, pos: int):
    res = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        res |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return res, pos
        shift += 7


def read_exact(conn, n: int) -> bytes:
    data = bytearray()
    while len(data) < n:
        chunk = conn.recv(n - len(data))
        if not chunk:
            raise EOFError("unexpected EOF")
        data.extend(chunk)
    return bytes(data)


def read_len_bytes(conn) -> bytes:
    size = struct.unpack(">I", read_exact(conn, 4))[0]
    return read_exact(conn, size)


def send_len_bytes(conn, body: bytes) -> None:
    conn.sendall(struct.pack(">I", len(body)) + body)


def read_json_frame(conn):
    return json.loads(read_len_bytes(conn).decode("utf-8"))


def send_json_frame(conn, obj) -> None:
    send_len_bytes(conn, json.dumps(obj).encode("utf-8"))


def pc_stdout(data: bytes) -> bytes:
    return encode_varint(0) + encode_varint(len(data)) + data


def pc_stderr(data: bytes) -> bytes:
    return encode_varint(1) + encode_varint(len(data)) + data


def pc_log(cursor: int, ts_ns: int, is_stderr: bool, data: bytes, dropped: int = 0) -> bytes:
    return (
        encode_varint(3)
        + encode_varint(cursor)
        + encode_varint(encode_zigzag(ts_ns))
        + encode_varint(1 if is_stderr else 0)
        + encode_varint(len(data))
        + data
        + encode_varint(dropped)
    )


def pc_keepalive() -> bytes:
    return encode_varint(4)


def pc_done_exec(code: int, signal_num=None, timed_out=False, stdout_trunc=False, stderr_trunc=False) -> bytes:
    out = bytearray()
    out += encode_varint(5)
    out.append(0)
    out += encode_varint(2)
    out += encode_varint(encode_zigzag(code))
    if signal_num is None:
        out.append(0)
    else:
        out.append(1)
        out += encode_varint(encode_zigzag(signal_num))
    out.append(1 if timed_out else 0)
    out.append(1 if stdout_trunc else 0)
    out.append(1 if stderr_trunc else 0)
    out.append(0)
    out.append(0)
    return bytes(out)


def pc_done_logs(next_cursor: int, ended: bool) -> bytes:
    return encode_varint(5) + b"\x00" + encode_varint(14) + encode_varint(next_cursor) + (b"\x01" if ended else b"\x00")


def make_real_tar_layer() -> bytes:
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        payload = b"hello from real oci tar layer\n"
        info = tarfile.TarInfo(name="etc/vmm-test.txt")
        info.size = len(payload)
        info.mode = 0o644
        tf.addfile(info, BytesIO(payload))
    return buf.getvalue()


class MockOciRegistry:
    def __init__(self, tamper_layer: bool = False, tamper_dcd: bool = False):
        self.tamper_layer = tamper_layer
        self.tamper_dcd = tamper_dcd
        self.requests = []
        self.layer_bytes = make_real_tar_layer()
        self.layer_digest = "sha256:" + hashlib.sha256(self.layer_bytes).hexdigest()
        self.config_bytes = json.dumps(
            {
                "architecture": "arm64",
                "os": "linux",
                "rootfs": {"type": "layers", "diff_ids": [self.layer_digest]},
                "config": {
                    "Entrypoint": ["docker-entrypoint.sh"],
                    "Cmd": ["postgres"],
                    "Env": ["PATH=/usr/local/bin:/usr/bin:/bin"],
                    "WorkingDir": "/",
                    "User": "postgres",
                },
            }
        ).encode("utf-8")
        self.config_digest = "sha256:" + hashlib.sha256(self.config_bytes).hexdigest()
        self.arm64_manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": self.config_digest,
                    "size": len(self.config_bytes),
                },
                "layers": [
                    {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar",
                        "digest": self.layer_digest,
                        "size": len(self.layer_bytes),
                    }
                ],
            }
        ).encode("utf-8")
        self.arm64_digest = "sha256:" + hashlib.sha256(self.arm64_manifest).hexdigest()
        self.index_manifest = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": "sha256:" + "0" * 64,
                        "size": 100,
                        "platform": {"os": "linux", "architecture": "amd64"},
                    },
                    {
                        "mediaType": "application/vnd.oci.image.manifest.v1+json",
                        "digest": self.arm64_digest,
                        "size": len(self.arm64_manifest),
                        "platform": {"os": "linux", "architecture": "arm64"},
                    },
                ],
            }
        ).encode("utf-8")
        self.index_digest = "sha256:" + hashlib.sha256(self.index_manifest).hexdigest()

        registry = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                registry.requests.append(self.path)
                if self.path.startswith("/token"):
                    body = json.dumps({"token": "anon-test-token"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                auth = self.headers.get("Authorization")
                if auth != "Bearer anon-test-token":
                    self.send_response(401)
                    self.send_header(
                        "WWW-Authenticate",
                        f'Bearer realm="{registry.url}/token",service="mock-reg",scope="repository:library/postgres:pull"',
                    )
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if (
                    self.path.endswith("/manifests/17")
                    or self.path.endswith("/manifests/trixie-arm64")
                    or self.path.endswith("/manifests/" + registry.index_digest)
                ):
                    dcd = ("sha256:" + "f" * 64) if registry.tamper_dcd else registry.index_digest
                    self._send(200, registry.index_manifest, "application/vnd.oci.image.index.v1+json", dcd=dcd)
                elif self.path.endswith("/manifests/" + registry.arm64_digest):
                    self._send(200, registry.arm64_manifest, "application/vnd.oci.image.manifest.v1+json")
                elif self.path.endswith("/blobs/" + registry.config_digest):
                    self._send(200, registry.config_bytes, "application/octet-stream")
                elif self.path.endswith("/blobs/" + registry.layer_digest):
                    payload = b"corrupted!" if registry.tamper_layer else registry.layer_bytes
                    self._send(200, payload, "application/octet-stream")
                else:
                    self._send(404, b"not found", "text/plain")

            def _send(self, status, body, ctype, dcd=None):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                if dcd:
                    self.send_header("Docker-Content-Digest", dcd)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


class MockDom0(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, root: Path, carrier: bool = False, list_only: bool = False):
        self.sock_path = root / ("carrier.sock" if carrier else "dom0.sock")
        super().__init__(str(self.sock_path), MockDom0Handler)
        self.carrier = carrier
        self.list_only = list_only
        self.inspect_fault = None
        self.inspect_truncate_header = False
        self.list_calls = 0
        self.live = []
        self.known_boots = set()
        self.stopped_fences = set()
        self.exits = {}
        self.fail_inspect_exit = False
        self.fail_port_forwards = False
        self.fail_destroy = False
        self.fail_shutdown = False
        self.fail_start_before_register = False
        self.drop_start_reply = False
        self.drop_start_before_register = False
        self.delayed_starts = []
        self.starts = []
        self.destroys = []
        self.shutdowns = []
        self.port_forwards = []
        self.host_shares = []
        self.installed_images = {}
        self.staged_extents = {}
        self.staged_tars = []
        self.volumes = set()
        self.overlays = set()
        self.exec_client_frames = []
        self.exec_requests = []
        self.log_requests = []
        self.exec_wait_for_kill = False
        self.exec_stall_peer = False
        self.exec_stall_handshake = 0
        self.exec_accept_never_read = 0
        self.exec_flood_stdout = False
        self.exec_flood_stderr = False
        self.exec_slow_chunks = None
        self.fail_start_after_create_io = False
        self.exec_echo_concurrent = False
        self.exec_exit_code = 0
        self.exec_truncated = False
        self.log_dropped = 0
        self.cp_files = {}
        self.project_routes = {}
        self.project_route_updates = []
        self.project_route_removals = []
        self.build_acquires = []
        self.build_closes = []
        self.build_settles = []
        self.drop_build_acquire_reply = False
        self.drop_build_close_reply = False
        self.check_build_project_lock = None
        self.build_contexts = []
        self.build_archive = None
        self.health_attempts = []
        self.events = []
        self.error = None
        self.lock = None
        if carrier:
            self.lock = (root / "carrier.lock").open("wb")
            fcntl.flock(self.lock, fcntl.LOCK_EX)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.thread.join(timeout=5)
        self.server_close()
        if self.lock:
            self.lock.close()
        if self.error:
            raise self.error


class MockDom0Handler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(5)
        srv: MockDom0 = self.server
        try:
            if srv.exec_accept_never_read > 0:
                srv.exec_accept_never_read -= 1
                if srv.exec_accept_never_read == 0:
                    time.sleep(2.0)
                    return
            first = read_json_frame(conn)
            if srv.carrier:
                assert isinstance(first, list) and len(first) == 2 and first[0] == 1, f"bad carrier envelope: {first}"
                creq = first[1]
                if isinstance(creq, dict) and "SetPortForwards" in creq:
                    if srv.fail_port_forwards:
                        send_json_frame(conn, {"Error": "address already in use"})
                        return
                    actual = []
                    for i, f in enumerate(creq["SetPortForwards"]["forwards"]):
                        listen = f["listen"]
                        if listen.endswith(":0"):
                            listen = listen[:-2] + f":{42000 + i}"
                        actual.append({"listen": listen, "guest_port": f["guest_port"]})
                    srv.port_forwards.append(actual)
                    send_json_frame(conn, {"PortForwards": actual})
                    return
                if isinstance(creq, dict) and "SetHostShares" in creq:
                    srv.host_shares.append(creq["SetHostShares"]["shares"])
                    send_json_frame(conn, {"Status": {"state": "Running"}})
                    return
                assert creq == {"OpenVsock": {"port": 8180}}, f"unexpected carrier request: {creq}"
                send_json_frame(conn, "Stream")
                if srv.exec_stall_handshake > 0:
                    srv.exec_stall_handshake -= 1
                    if srv.exec_stall_handshake == 0:
                        # Replies Stream, then stalls without reading StreamExec frame or sending ACK.
                        time.sleep(2.0)
                        return
                first = read_json_frame(conn)

            version, req = first
            assert version == 1

            if req == "Inspect":
                if srv.inspect_fault is not None:
                    send_json_frame(conn, {"Err": srv.inspect_fault})
                    return
                if srv.inspect_truncate_header:
                    conn.sendall(b"\x00\x00")
                    return
                if srv.list_only:
                    # Real remote/mod.rs:109-112 closes the connection on unknown Request variant.
                    return
                send_json_frame(conn, {"Ok": srv.live})
                return

            if req == "List":
                srv.list_calls += 1
                out = []
                for e in srv.live:
                    inc = {
                        "boot": e["boot"],
                        "l4h_vm_id": e["l4h_vm_id"],
                        "slot_ip": "100.127.0.2",
                        "started_at": 1700000000,
                    }
                    out.append([inc, e["quiesced"]])
                send_json_frame(conn, {"Ok": out})
                return

            if isinstance(req, dict):
                if "SetProjectService" in req:
                    service = req["SetProjectService"]
                    assert set(service) == {
                        "project_scope", "scope_generation", "service_name", "sandbox_id", "guest_port"
                    }
                    assert any(
                        e["boot"]["sandbox"]["scope_id"] == service["project_scope"]
                        and e["boot"]["sandbox"]["sandbox_id"] == service["sandbox_id"]
                        for e in srv.live
                    )
                    route = (service["project_scope"], service["service_name"])
                    vip = srv.project_routes.get(route)
                    if vip is None:
                        vip = f"100.127.253.{len(srv.project_routes) + 1}"
                        srv.project_routes[route] = vip
                    srv.project_route_updates.append((service, vip))
                    send_json_frame(conn, {"Ok": vip})
                    return

                if "RemoveProjectService" in req:
                    service = req["RemoveProjectService"]
                    assert set(service) == {"project_scope", "scope_generation", "service_name"}
                    srv.project_route_removals.append(service)
                    srv.project_routes.pop((service["project_scope"], service["service_name"]), None)
                    send_json_frame(conn, {"Ok": None})
                    return

                if "AcquireBuild" in req:
                    scope, network, quota, lease = req["AcquireBuild"]
                    assert network == "PublicInternet" and quota == scope["limits"]["disk_quota_bytes"]
                    assert len(lease) == 32
                    srv.build_acquires.append((scope, lease))
                    if srv.check_build_project_lock is not None:
                        for path in srv.check_build_project_lock.glob("*/dev-state.lock"):
                            with path.open("rb") as lock:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if srv.drop_build_acquire_reply:
                        return
                    boot = {
                        "sandbox": {
                            "scope_id": scope["id"], "sandbox_id": "builder", "generation_id": "gen-1"
                        },
                        "instance_id": lease,
                        "boot_token_hash": [0] * 32,
                    }
                    send_json_frame(conn, {"Ok": boot})
                    assert read_exact(conn, 1) == b"\x01"
                    srv.build_closes.append(lease)
                    if not srv.drop_build_close_reply:
                        send_json_frame(conn, {"Ok": None})
                    return

                if "SettleBuild" in req:
                    lease = req["SettleBuild"]
                    assert lease in {item[1] for item in srv.build_acquires}
                    srv.build_settles.append(lease)
                    send_json_frame(conn, {"Ok": None})
                    return

                if "InspectExit" in req:
                    if srv.fail_inspect_exit:
                        send_json_frame(conn, {"Err": "Interrupted"})
                        return
                    key = req["InspectExit"]["instance_id"]
                    if key not in srv.known_boots:
                        send_json_frame(conn, {"Err": "Missing"})
                        return
                    send_json_frame(conn, {"Ok": srv.exits.get(key)})
                    return

                if "ImageInstalled" in req:
                    key = bytes(req["ImageInstalled"]).hex()
                    send_json_frame(conn, {"Ok": key in srv.installed_images})
                    return

                if "StageImage" in req:
                    digest_ints, size = req["StageImage"]
                    key = bytes(digest_ints).hex()
                    send_json_frame(conn, {"Ok": None})
                    tar_bytes = read_exact(conn, size)
                    srv.staged_tars.append(tar_bytes)
                    with tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as tf:
                        names = tf.getnames()
                        assert "oci-layout" in names and "index.json" in names
                        assert f"blobs/sha256/{key}" in names
                        manifest_blob = json.loads(tf.extractfile(f"blobs/sha256/{key}").read())
                        cfg_hex = manifest_blob["config"]["digest"].split(":", 1)[1]
                        layer_hex = manifest_blob["layers"][0]["digest"].split(":", 1)[1]
                        assert f"blobs/sha256/{cfg_hex}" in names
                        assert f"blobs/sha256/{layer_hex}" in names
                        # Verify inner layer blob is a real tar containing etc/vmm-test.txt
                        layer_raw = tf.extractfile(f"blobs/sha256/{layer_hex}").read()
                        with tarfile.open(fileobj=BytesIO(layer_raw), mode="r:*") as ltf:
                            assert "etc/vmm-test.txt" in ltf.getnames()
                    extent_id = f"stage-ext-{len(srv.staged_tars)}"
                    srv.staged_extents[extent_id] = key
                    send_json_frame(conn, {"Ok": [extent_id, len(tar_bytes)]})
                    try:
                        conn.recv(1)
                    except Exception:
                        pass
                    return

                if "Install" in req:
                    digest_ints, extent, phys = req["Install"]
                    key = bytes(digest_ints).hex()
                    if extent == "" and key in srv.installed_images:
                        send_json_frame(conn, {"Ok": srv.installed_images[key]})
                        return
                    assert srv.staged_extents.get(extent) == key, f"Install extent mismatch: {extent}"
                    art = {"manifest_digest": digest_ints, "extent_id": "image/" + key, "physical_bytes": phys}
                    srv.installed_images[key] = art
                    send_json_frame(conn, {"Ok": art})
                    return

                if "Volume" in req:
                    srv.volumes.add(req["Volume"]["volume_id"])
                    send_json_frame(conn, {"Ok": None})
                    return

                if "DiscardVolume" in req:
                    _, vol_id = req["DiscardVolume"]
                    srv.volumes.discard(vol_id)
                    send_json_frame(conn, {"Ok": None})
                    return

                if "Overlay" in req:
                    _, ovl = req["Overlay"]
                    srv.overlays.add(ovl["extent_id"])
                    send_json_frame(conn, {"Ok": None})
                    return

                if "DiscardOverlay" in req:
                    _, ovl = req["DiscardOverlay"]
                    srv.overlays.discard(ovl["extent_id"])
                    send_json_frame(conn, {"Ok": None})
                    return

                if "SetHostShares" in req:
                    srv.host_shares.append(req["SetHostShares"]["shares"])
                    send_json_frame(conn, {"Ok": None})
                    return

                if "SetPortForwards" in req:
                    if srv.fail_port_forwards:
                        send_json_frame(conn, {"Err": {"Io": "address already in use"}})
                        return
                    actual = []
                    for i, f in enumerate(req["SetPortForwards"]["forwards"]):
                        listen = f["listen"]
                        if listen.endswith(":0"):
                            listen = listen[:-2] + f":{41000 + i}"
                        actual.append({"listen": listen, "guest_port": f["guest_port"]})
                    srv.port_forwards.append(actual)
                    send_json_frame(conn, {"Ok": actual})
                    return

                if "Start" in req:
                    start = req["Start"]
                    expected_hash = list(hashlib.sha256(bytes(start["token"])).digest())
                    assert start["boot"]["boot_token_hash"] == expected_hash, "boot_token_hash mismatch!"
                    img_hex = bytes(start["image"]["manifest_digest"]).hex()
                    assert start["image"]["extent_id"] == "image/" + img_hex, f"bad artifact extent_id: {start['image']['extent_id']}"
                    if start["boot"]["instance_id"] in srv.stopped_fences:
                        send_json_frame(conn, {"Err": "Fenced"})
                        return
                    if srv.fail_start_before_register:
                        srv.fail_start_before_register = False
                        send_json_frame(conn, {"Err": "Conflict"})
                        return
                    if srv.fail_start_after_create_io:
                        srv.fail_start_after_create_io = False
                        srv.known_boots.add(start["boot"]["instance_id"])
                        send_json_frame(conn, {"Err": {"Io": "health check timeout"}})
                        return
                    if srv.drop_start_before_register:
                        srv.drop_start_before_register = False
                        # Simulate queued Start waiting on lock: not yet in live or known_boots, reply dropped!
                        srv.delayed_starts.append(start)
                        return
                    srv.starts.append(start)
                    srv.known_boots.add(start["boot"]["instance_id"])
                    srv.events.append(("start", start["definition"]["key"]["sandbox_id"]))
                    vm_id = f"l4h-{len(srv.starts)}"
                    srv.live.append(
                        {"boot": start["boot"], "l4h_vm_id": vm_id, "quiesced": False, "state": "verified"}
                    )
                    if srv.drop_start_reply:
                        srv.drop_start_reply = False
                        return
                    send_json_frame(
                        conn,
                        {
                            "Ok": {
                                "boot": start["boot"],
                                "l4h_vm_id": vm_id,
                                "slot_ip": "100.127.0.2",
                                "started_at": 1700000000,
                            }
                        },
                    )
                    return

                if "Shutdown" in req or "Destroy" in req:
                    boot = req.get("Shutdown") or req.get("Destroy")
                    if "Shutdown" in req:
                        srv.shutdowns.append(boot)
                        if srv.fail_shutdown:
                            send_json_frame(conn, {"Err": "Interrupted"})
                            return
                    if "Destroy" in req:
                        if srv.fail_destroy:
                            send_json_frame(conn, {"Err": "Interrupted"})
                            return
                        srv.destroys.append(boot)
                        srv.stopped_fences.add(boot["instance_id"])
                    srv.live = [e for e in srv.live if e["boot"] != boot]
                    send_json_frame(conn, {"Ok": None})
                    return

                if "StreamLogs" in req:
                    srv.log_requests.append(req["StreamLogs"])
                    send_json_frame(conn, {"Ok": None})
                    send_len_bytes(conn, pc_keepalive())
                    send_len_bytes(conn, pc_log(1, 1700000001000000000, False, b"db ready\n", dropped=srv.log_dropped))
                    send_len_bytes(conn, pc_log(2, 1700000002000000000, True, b"warn: cold start\n"))
                    send_len_bytes(conn, pc_done_logs(3, True))
                    return

                if "StreamExec" in req:
                    exec_req = req["StreamExec"]["request"]
                    srv.exec_requests.append(exec_req)
                    send_json_frame(conn, {"Ok": None})
                    argv = exec_req["command"]["argv"]
                    is_tty = exec_req.get("tty") is not None
                    stdin_buf = bytearray()
                    if is_tty:
                        raw = read_len_bytes(conn)
                        tag, pos = decode_varint(raw, 0)
                        assert tag == 4, f"expected Resize frame (4), got {tag}"
                        rows, pos = decode_varint(raw, pos)
                        cols, pos = decode_varint(raw, pos)
                        srv.exec_client_frames.append(("Resize", rows, cols))

                    if srv.exec_flood_stdout:
                        try:
                            for _ in range(40):
                                send_len_bytes(conn, pc_stdout(b"X" * 65536))
                            send_len_bytes(conn, pc_done_exec(0))
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        return

                    if srv.exec_flood_stderr:
                        try:
                            for _ in range(40):
                                send_len_bytes(conn, pc_stderr(b"E" * 65536))
                            send_len_bytes(conn, pc_done_exec(0))
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        return

                    if srv.exec_slow_chunks is not None:
                        try:
                            for ch in srv.exec_slow_chunks:
                                send_len_bytes(conn, pc_stdout(ch))
                            send_len_bytes(conn, pc_done_exec(0))
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        return

                    if srv.exec_stall_peer:
                        time.sleep(3.5)
                        return

                    if srv.exec_wait_for_kill:
                        send_len_bytes(conn, pc_keepalive())
                        raw = read_len_bytes(conn)
                        tag, pos = decode_varint(raw, 0)
                        sig, _ = decode_varint(raw, pos)
                        srv.exec_client_frames.append(("Signal", tag, sig))
                        send_len_bytes(conn, pc_done_exec(137, signal_num=9))
                        return

                    if exec_req.get("stdin"):
                        eot_count = 0
                        while True:
                            raw = read_len_bytes(conn)
                            tag, pos = decode_varint(raw, 0)
                            if tag == 1:
                                n, pos = decode_varint(raw, pos)
                                chunk = raw[pos : pos + n]
                                stdin_buf.extend(chunk)
                                srv.exec_client_frames.append(("Data", bytes(chunk)))
                                if srv.exec_echo_concurrent:
                                    # Echo back immediately to test large concurrent bidirectional streaming.
                                    send_len_bytes(conn, pc_stdout(bytes(chunk)))
                                if is_tty:
                                    eot_count += chunk.count(b"\x04")
                                    # Non-newline final line requires 2 EOT bytes in canonical PTY mode.
                                    if eot_count >= 2:
                                        break
                            elif tag == 2:
                                # Real vmm-guest-init ignores ClientFrame::End on PTY!
                                if not is_tty:
                                    srv.exec_client_frames.append(("End",))
                                    break
                            elif tag == 3:
                                sig, _ = decode_varint(raw, pos)
                                srv.exec_client_frames.append(("Signal", sig))
                                break

                    if srv.exec_echo_concurrent:
                        send_len_bytes(conn, pc_done_exec(0))
                        return

                    if argv[0] == "check-db":
                        srv.events.append(("health", req["StreamExec"]["boot"]["sandbox"]["sandbox_id"]))
                        srv.health_attempts.append(argv)
                        send_len_bytes(conn, pc_done_exec(1 if len(srv.health_attempts) == 1 else 0))
                        return

                    if req["StreamExec"]["boot"]["sandbox"]["sandbox_id"] == "builder":
                        if argv[:2] == ["/bin/sh", "-ec"]:
                            srv.build_contexts.append(bytes(stdin_buf))
                        elif argv == ["/bin/cat", "/workspace/image.tar"]:
                            assert srv.build_archive is not None
                            send_len_bytes(conn, pc_stdout(srv.build_archive))
                        else:
                            assert argv[:2] == ["/usr/bin/buildctl-daemonless.sh", "build"]
                            assert "context=/workspace/context" in argv
                        send_len_bytes(conn, pc_done_exec(0))
                        return

                    if argv[:3] == ["/bin/sh", "-c", 'cat > "$1"']:
                        srv.cp_files[argv[4]] = bytes(stdin_buf)
                        send_len_bytes(conn, pc_done_exec(0))
                        return
                    if argv[:1] == ["/bin/cat"] and len(argv) == 2 and argv[1] in srv.cp_files:
                        send_len_bytes(conn, pc_stdout(srv.cp_files[argv[1]]))
                        send_len_bytes(conn, pc_done_exec(0))
                        return

                    send_len_bytes(conn, pc_keepalive())
                    out_text = ("exec:" + " ".join(argv) + ":" + stdin_buf.decode("utf-8", "replace") + "\n").encode()
                    send_len_bytes(conn, pc_stdout(out_text))
                    send_len_bytes(conn, pc_stderr(b"err-line\n"))
                    send_len_bytes(
                        conn,
                        pc_done_exec(
                            srv.exec_exit_code,
                            stdout_trunc=srv.exec_truncated,
                            stderr_trunc=srv.exec_truncated,
                        ),
                    )
                    return

            send_json_frame(conn, {"Err": "Invalid"})
        except Exception as err:
            srv.error = err


class DevCliMcpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vmm-dev-", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()

    def run_vmm(self, *args, dom0: MockDom0, registry: MockOciRegistry = None, env_extra=None, stdin_text=None, succeeds=True, cwd=None):
        cmd = [VMM_BIN, "--state-dir", str(self.state_dir)]
        if dom0.carrier:
            cmd += ["--carrier-sock", str(dom0.sock_path), "--carrier-lock", str(self.root / "carrier.lock")]
        else:
            cmd += ["--dom0-sock", str(dom0.sock_path)]
        if registry is not None:
            cmd += ["--registry", registry.url]
        cmd += list(args)
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        res = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            timeout=15,
        )
        if succeeds is not None:
            self.assertEqual(res.returncode == 0, succeeds, f"stdout={res.stdout}\nstderr={res.stderr}")
        return res

    def test_compose_validation_hard_errors_and_cycle(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        file = self.root / "compose.yaml"
        for spec, reason in [
            ("privileged: true", "privileged containers"),
            ("network_mode: host", "host networking"),
            ("volumes: [/var/run/docker.sock:/run/docker.sock]", "mounting docker.sock"),
        ]:
            with self.subTest(spec=spec):
                file.write_text(f"services:\n  app:\n    image: alpine\n    {spec}\n")
                result = self.run_vmm("up", "-f", str(file), "--allow-external-paths", "-d", dom0=dom0, succeeds=False)
                self.assertIn(f"{file}:4:", result.stderr)
                self.assertIn(reason, result.stderr)
        file.write_text(
            "services:\n  app: {image: alpine, depends_on: [db]}\n"
            "  db: {image: alpine, depends_on: [app]}\n"
        )
        self.assertIn("depends_on cycle", self.run_vmm("up", "-f", str(file), "-d", dom0=dom0, succeeds=False).stderr)
        self.assertEqual(dom0.starts, [])

    def test_compose_mounts_health_idempotence_and_down(self):
        dom0 = MockDom0(self.root, carrier=True)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        directory = self.root / "project"
        directory.mkdir()
        (directory / "src").mkdir()
        (self.root / "shared").mkdir()
        (directory / "external").symlink_to(self.root / "shared")
        file = directory / "compose.yaml"
        config = """services:
  app:
    image: postgres:17
    command: [serve]
    depends_on:
      db:
        condition: service_healthy
    volumes:
      - ./src:/src
  db:
    image: postgres:17
    expose: [5432]
    volumes:
      - db-data:/data
      - ./external:/shared:ro
    healthcheck:
      test: [CMD, check-db]
      interval: 1ms
volumes:
  db-data:
"""
        file.write_text(config)
        opts = ("-f", str(file), "-p", "test")
        run = lambda *args, **kw: self.run_vmm(*args, dom0=dom0, registry=registry, **kw)
        denied = run("up", *opts, "-d", succeeds=False)
        self.assertIn(f"{file}:15:", denied.stderr)
        self.assertIn(str(self.root / "shared"), denied.stderr)
        self.assertIn("read-only", denied.stderr)
        self.assertIn("--allow-external-paths", denied.stderr)
        self.assertEqual(dom0.starts, [])
        self.assertEqual(dom0.host_shares, [])

        allowed = ("up", *opts, "--allow-external-paths", "-d")
        run(*allowed)
        db, app = dom0.starts
        self.assertEqual(db["scope"], app["scope"])
        self.assertEqual([e[0] for e in dom0.events], ["start", "health", "health", "start"])
        self.assertEqual(db["definition"]["host_shares"][0]["read_only"], True)
        self.assertEqual(app["definition"]["host_shares"][0]["guest_path"], "/src")
        self.assertCountEqual(dom0.host_shares[-1].values(), [str(directory / "src"), str(self.root / "shared")])
        self.assertEqual(dom0.project_route_updates[-1][0]["guest_port"], 5432)
        self.assertEqual(dom0.project_route_updates[-1][1], "100.127.253.1")
        run(*allowed)
        self.assertEqual(len(dom0.starts), 2)

        file.write_text(config.replace("    expose: [5432]", "    expose: [5432]\n    command: [postgres]"))
        run(*allowed)
        self.assertEqual(len(dom0.starts), 3)
        self.assertEqual(len(dom0.live), 2)
        self.assertEqual(dom0.project_route_updates[-1][1], "100.127.253.1")
        self.assertNotEqual(dom0.project_route_updates[-1][0]["sandbox_id"], db["boot"]["sandbox"]["sandbox_id"])

        run("down", *opts)
        self.assertEqual(dom0.live, [])
        self.assertEqual(dom0.project_routes, {})
        self.assertEqual(dom0.host_shares[-1], {})
        self.assertEqual(len(dom0.volumes), 1)
        run("down", *opts, "--volumes")
        self.assertEqual(dom0.volumes, set())
        self.assertEqual(dom0.overlays, set())

    def test_compose_project_relative_mount_needs_no_confirmation(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        internal = self.root / "src"
        internal.mkdir()
        file = self.root / "compose.yaml"
        file.write_text(
            "services:\n  app:\n    image: postgres:17\n"
            "    volumes: [./src:/src:ro]\n"
        )
        opts = ("-f", str(file), "-p", "project-relative")
        result = self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        self.assertNotIn("external paths", result.stderr)
        self.assertEqual(list(dom0.host_shares[-1].values()), [str(internal)])
        self.assertTrue(dom0.starts[0]["definition"]["host_shares"][0]["read_only"])
        self.run_vmm("down", *opts, dom0=dom0)

    def test_compose_external_build_context_approval_and_context_symlinks(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        self.run_vmm("run", "postgres:17", dom0=dom0, registry=registry)
        dom0.build_archive = dom0.staged_tars[0]
        dom0.check_build_project_lock = self.state_dir / "projects"
        project = self.root / "project"
        project.mkdir()
        context = self.root / "context"
        context.mkdir()
        (context / "Dockerfile").write_text("FROM scratch\n")
        (project / "linked").symlink_to(context)
        file = project / "compose.yaml"
        opts = ("-f", str(file), "-p", "build-context")
        cli = lambda *args, **kwargs: self.run_vmm(
            *args, dom0=dom0, env_extra={"HOME": str(self.root)}, **kwargs
        )

        variants = [
            (f"    build: {context}\n", 3),
            ("    build: ~/context\n", 3),
            ("    build:\n      context: ./linked\n", 4),
        ]
        for setting, line in variants:
            with self.subTest(setting=setting):
                file.write_text("services:\n  app:\n" + setting)
                denied = cli("up", *opts, "-d", succeeds=False)
                self.assertIn(f"{file}:{line}:", denied.stderr)
                self.assertIn(str(context), denied.stderr)
                self.assertIn("read-only", denied.stderr)
                self.assertIn("--allow-external-paths", denied.stderr)
        self.assertEqual(dom0.build_acquires, [])
        cli("up", *opts, "--allow-external-paths", "-d")
        self.assertEqual(len(dom0.build_acquires), 1)
        cli("down", *opts)

        outside = self.root / "outside"
        outside.write_text("FROM scratch\n")
        file.write_text("services:\n  app:\n    build:\n      context: ../context\n"
                        "      dockerfile: ../outside\n")
        rejected = cli("up", *opts, "--allow-external-paths", "-d", succeeds=False)
        self.assertIn(f"{file}:5: Dockerfile must be inside", rejected.stderr)
        for target in [outside, Path("../outside")]:
            with self.subTest(target=target):
                file.write_text("services:\n  app:\n    build: ../context\n")
                link = context / "bad-link"
                link.symlink_to(target)
                result = cli("up", *opts, "--allow-external-paths", "-d", succeeds=False)
                self.assertIn("symlink 'bad-link' points outside the context", result.stderr)
                link.unlink()
        self.assertEqual(len(dom0.build_acquires), 1)

    def test_build_settles_unconfirmed_acquire_and_close(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        self.run_vmm("run", "postgres:17", dom0=dom0, registry=registry)
        dom0.build_archive = dom0.staged_tars[0]
        context = self.root / "context"
        context.mkdir()
        (context / "Dockerfile").write_text("FROM scratch\n")
        for flag in ("drop_build_acquire_reply", "drop_build_close_reply"):
            with self.subTest(flag=flag):
                setattr(dom0, flag, True)
                self.run_vmm("build", "context", "-f", "context/Dockerfile", dom0=dom0,
                             cwd=self.root, succeeds=False)
                setattr(dom0, flag, False)
                self.assertEqual(dom0.build_settles[-1], dom0.build_acquires[-1][1])
        self.assertEqual(len(dom0.build_settles), 2)
        self.assertEqual(len(dom0.build_closes), 1)
        self.assertEqual(len(dom0.staged_tars), 1)

    def test_compose_failed_replacement_and_down_remove_routes(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        file = self.root / "compose.yaml"
        content = "services:\n  db:\n    image: postgres:17\n    expose: [5432]\n"
        file.write_text(content)
        opts = ("-f", str(file), "-p", "replace-db")
        self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        key, vip = next(iter(dom0.project_routes.items()))
        file.write_text(content + "    command: [postgres, -c, log_connections=on]\n")
        dom0.fail_start_before_register = True
        failed = self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry, succeeds=False)
        self.assertIn("Conflict", failed.stderr)
        self.assertEqual(dom0.project_routes, {})
        self.run_vmm("down", *opts, dom0=dom0)
        dom0.project_routes[key] = vip
        self.run_vmm("down", *opts, dom0=dom0)
        self.assertEqual(dom0.project_routes, {})

    def test_compose_port_defaults_loopback_and_rejects_wildcard(self):
        dom0 = MockDom0(self.root, carrier=True)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        file = self.root / "compose.yaml"
        file.write_text("services:\n  db:\n    image: postgres:17\n"
                        "    ports: ['5432:5432', '127.0.0.1:6543:5432']\n")
        opts = ("-f", str(file), "-p", "bind-address")
        result = self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        self.assertEqual(result.stderr, "")
        self.assertEqual(dom0.port_forwards[-1], [
            {"listen": "127.0.0.1:5432", "guest_port": 5432},
            {"listen": "127.0.0.1:6543", "guest_port": 5432},
        ])
        self.run_vmm("down", *opts, dom0=dom0)

        file.write_text("services:\n  db:\n    image: postgres:17\n"
                        "    ports: ['0.0.0.0:6543:5432']\n")
        rejected = self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry, succeeds=False)
        self.assertIn(f"{file}:4:", rejected.stderr)
        self.assertIn("127.0.0.1", rejected.stderr)

    def test_compose_scope_generation_persists_and_increments_across_down_up(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        file = self.root / "compose.yaml"
        base = "services:\n  db:\n    image: postgres:17\n    expose: [5432]\n"
        file.write_text(base)
        opts = ("-f", str(file), "-p", "gen-project")

        # Initial up -> generation 1
        self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        self.assertEqual(dom0.starts[-1]["scope"]["generation"], 1)
        self.assertEqual(dom0.project_route_updates[-1][0]["scope_generation"], 1)

        # Normal reconfigure -> stays on generation 1
        file.write_text(base + "    environment:\n      MODE: reconfigured\n")
        self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        self.assertEqual(dom0.starts[-1]["scope"]["generation"], 1)
        self.assertEqual(dom0.project_route_updates[-1][0]["scope_generation"], 1)

        # Down -> removes generation 1 routes
        self.run_vmm("down", *opts, dom0=dom0)
        self.assertEqual(dom0.project_route_removals[-1]["scope_generation"], 1)

        # Fresh up after full down -> increments to generation 2
        self.run_vmm("up", *opts, "-d", dom0=dom0, registry=registry)
        self.assertEqual(dom0.starts[-1]["scope"]["generation"], 2)
        self.assertEqual(dom0.project_route_updates[-1][0]["scope_generation"], 2)

        # Down -> removes generation 2 routes
        self.run_vmm("down", *opts, dom0=dom0)
        self.assertEqual(dom0.project_route_removals[-1]["scope_generation"], 2)

    def test_build_scope_isolation_and_offline_rejection(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        self.run_vmm("run", "postgres:17", dom0=dom0, registry=registry)
        dom0.build_archive = dom0.staged_tars[0]

        ctx_a = self.root / "ctx-a"
        ctx_b = self.root / "ctx-b"
        ctx_a.mkdir()
        ctx_b.mkdir()
        (ctx_a / "Dockerfile").write_text("FROM scratch\n")
        (ctx_b / "Dockerfile").write_text("FROM scratch\n")

        # Offline standalone build is explicitly rejected with 0 AcquireBuild calls
        offline_build = self.run_vmm("build", str(ctx_a), "--offline", dom0=dom0, succeeds=False)
        self.assertIn("offline", offline_build.stderr.lower())
        self.assertEqual(dom0.build_acquires, [])

        # Standalone builds use real context-scoped IDs (never dev-local) and isolate different contexts
        self.run_vmm("build", str(ctx_a), "-t", "local/a:1", dom0=dom0)
        self.run_vmm("build", str(ctx_b), "-t", "local/b:1", dom0=dom0)
        scope_a = dom0.build_acquires[0][0]["id"]
        scope_b = dom0.build_acquires[1][0]["id"]
        self.assertTrue(scope_a.startswith("build-"))
        self.assertTrue(scope_b.startswith("build-"))
        self.assertNotEqual(scope_a, "dev-local")
        self.assertNotEqual(scope_a, scope_b)

        # Compose offline up rejects unbuilt build service without calling AcquireBuild
        compose_dir = self.root / "proj"
        compose_dir.mkdir()
        (compose_dir / "Dockerfile").write_text("FROM scratch\n")
        compose_file = compose_dir / "compose.yaml"
        compose_file.write_text("services:\n  app:\n    build: .\n    expose: [8080]\n")
        opts = ("-f", str(compose_file), "-p", "build-scope-proj")
        acquires_before = len(dom0.build_acquires)
        offline_up = self.run_vmm("up", *opts, "--offline", "-d", dom0=dom0, succeeds=False)
        self.assertIn("offline", offline_up.stderr.lower())
        self.assertEqual(len(dom0.build_acquires), acquires_before)

        # Online Compose build uses the real compose project scope_id (not dev-local) and matching generation
        self.run_vmm("up", *opts, "-d", dom0=dom0)
        build_scope = dom0.build_acquires[-1][0]
        start_scope = dom0.starts[-1]["scope"]
        self.assertTrue(build_scope["id"].startswith("compose-"))
        self.assertNotEqual(build_scope["id"], "dev-local")
        self.assertEqual(build_scope["id"], start_scope["id"])
        self.assertEqual(build_scope["generation"], start_scope["generation"])
        self.run_vmm("down", *opts, dom0=dom0)

        # Offline Compose up with pre-cached image succeeds with DenyAll egress and 0 registry calls
        cached_file = self.root / "offline-compose.yaml"
        cached_file.write_text("services:\n  db:\n    image: postgres:17\n    expose: [5432]\n")
        reg_before = len(registry.requests)
        self.run_vmm("up", "-f", str(cached_file), "-p", "offline-img", "--offline", "-d", dom0=dom0, registry=registry)
        self.assertEqual(len(registry.requests), reg_before)
        self.assertEqual(dom0.starts[-1]["scope"]["egress_mode"], "DenyAll")
        self.run_vmm("down", "-f", str(cached_file), "-p", "offline-img", dom0=dom0)

    def test_compose_rejects_multiple_internal_ports(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        file = self.root / "compose.yaml"
        prefix = "services:\n  app:\n    image: postgres:17\n"
        for body, line in [
            ("    expose: [8080, 9090]\n", 4),
            ("    ports: ['8080:8080', '9090:9090']\n", 4),
            ("    expose: [8080]\n    ports: ['9090:9090']\n", 5),
        ]:
            with self.subTest(body=body):
                file.write_text(prefix + body)
                rejected = self.run_vmm("up", "-f", str(file), "-p", "multi-port", "-d", dom0=dom0, registry=registry, succeeds=False)
                self.assertIn(f"{file}:{line}:", rejected.stderr)
                self.assertIn("multiple internal ports", rejected.stderr)
        self.assertEqual(dom0.starts, [])

        # Single unique internal port with multiple host forwards still succeeds
        file.write_text(prefix + "    expose: [8080]\n    ports: ['8080:8080', '127.0.0.1:8081:8080']\n")
        self.run_vmm("up", "-f", str(file), "-p", "single-port", "-d", dom0=dom0, registry=registry)
        self.assertEqual(dom0.project_route_updates[-1][0]["guest_port"], 8080)
        self.run_vmm("down", "-f", str(file), "-p", "single-port", dom0=dom0)

    def test_compose_rejects_invalid_volume_names_and_mount_targets(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        file = self.root / "compose.yaml"
        prefix = "services:\n  db:\n    image: postgres:17\n"
        for text, line, reason in [
            ("volumes:\n  bad/name:\n", 5, "invalid named volume"),
            (f"volumes:\n  {'v' * 96}:\n", 5, "invalid named volume"),
            ("    volumes:\n      - ./foo:/sys/../proc/child\n", 5, "reserved mount point"),
            ("    volumes:\n      - db:/var/lib/db\n      - db:/var/lib/db\nvolumes:\n  db:\n",
             6, "duplicate mount point"),
        ]:
            with self.subTest(text=text):
                file.write_text(prefix + text)
                result = self.run_vmm("up", "-f", str(file), "-d", dom0=dom0, succeeds=False)
                self.assertIn(f"{file}:{line}: {reason}", result.stderr)
        self.assertEqual(dom0.starts, [])

    def test_build_lease_ignore_install_cached_tag_and_no_cache(self):
        dom0 = MockDom0(self.root)
        registry = MockOciRegistry()
        self.addCleanup(dom0.close)
        self.addCleanup(registry.close)
        self.run_vmm("run", "postgres:17", dom0=dom0, registry=registry)
        dom0.build_archive = dom0.staged_tars[0]
        dom0.installed_images.clear()
        directory = self.root / "context"
        directory.mkdir()
        (directory / "Dockerfile").write_text("FROM scratch\n")
        (directory / "public.txt").write_text("copied")
        (directory / "secret.txt").write_text("ignored")
        (directory / "nested").mkdir()
        (directory / "nested" / "ignored.log").write_text("ignored")
        (directory / "nested" / "keep.log").write_text("copied")
        (directory / ".dockerignore").write_text("secret.txt\n**/*.log\n!nested/keep.log\n")

        for flags in [(), ("--no-cache",)]:
            result = self.run_vmm("build", str(directory), "-t", "local/build:test", *flags, dom0=dom0)
            self.assertIn("local/build:test sha256:", result.stdout)
            with tarfile.open(fileobj=BytesIO(dom0.build_contexts[-1]), mode="r:*") as archive:
                names = {n.removeprefix("./") for n in archive.getnames()}
            self.assertTrue({"Dockerfile", "public.txt", "nested/keep.log"}.issubset(names))
            self.assertTrue({"secret.txt", "nested/ignored.log"}.isdisjoint(names))

        self.assertEqual(dom0.build_acquires[0][0], dom0.build_acquires[1][0])
        self.assertEqual(dom0.build_closes, [lease for _, lease in dom0.build_acquires])
        builds = [r["command"] for r in dom0.exec_requests if r["command"]["argv"][0] == "/usr/bin/buildctl-daemonless.sh"]
        self.assertNotIn("--no-cache", builds[0]["argv"])
        self.assertIn("--root=/workspace/state ", " ".join(builds[0]["env"]))
        self.assertIn("--no-cache", builds[1]["argv"])
        self.assertIn("--root=/workspace/state-no-cache ", " ".join(builds[1]["env"]))

        self.run_vmm("run", "local/build:test", dom0=dom0)
        self.assertEqual(len(dom0.staged_tars), 2)
        self.assertEqual(dom0.starts[-1]["image"]["manifest_digest"], dom0.starts[0]["image"]["manifest_digest"])

    def test_oci_pull_run_params_reconcile_and_real_restart(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        reg = MockOciRegistry()
        self.addCleanup(reg.close)

        host_dir = self.root / "host-share"
        host_dir.mkdir()

        res = self.run_vmm(
            "run",
            "-n", "mypg",
            "-e", "POSTGRES_PASSWORD=pw123",
            "-e", "HOST_SECRET",
            "-e", "UNSET_VAR_SHOULD_OMIT",
            "-v", f"{host_dir}:/mnt/host:ro",
            "-v", "pgdata:/var/lib/postgresql/data",
            "-p", "5432:5432",
            "-p", "127.0.0.1:8080:80",
            "postgres:17",
            dom0=dom0,
            registry=reg,
            env_extra={"HOST_SECRET": "from-host-env"},
        )
        self.assertIn("binding port 5432 on 127.0.0.1", res.stderr)
        self.assertEqual(len(dom0.staged_tars), 1)
        self.assertEqual(len(dom0.starts), 1)
        start = dom0.starts[0]
        self.assertEqual(start["kind"], "container")
        self.assertEqual(start["scope"]["egress_mode"], "PublicInternet")
        self.assertEqual(start["definition"]["env"]["POSTGRES_PASSWORD"], "pw123")
        self.assertEqual(start["definition"]["env"]["HOST_SECRET"], "from-host-env")
        self.assertNotIn("UNSET_VAR_SHOULD_OMIT", start["definition"]["env"])
        self.assertEqual(start["definition"]["mounts"][0]["volume_id"], "pgdata")
        self.assertEqual(start["definition"]["host_shares"][0]["guest_path"], "/mnt/host")
        self.assertTrue(start["definition"]["host_shares"][0]["read_only"])

        # Normal exit code reconciliation (running -> absent + InspectExit=42 -> exited 42)
        first_boot = start["boot"]
        dom0.live.clear()
        dom0.exits[first_boot["instance_id"]] = 42
        self.assertIn("exited\t42", self.run_vmm("ps", dom0=dom0).stdout)

        # Real restart with fresh instance_id and boot_token_hash
        self.run_vmm("start", "mypg", dom0=dom0)
        self.assertEqual(len(dom0.starts), 2)
        second_boot = dom0.starts[1]["boot"]
        self.assertNotEqual(first_boot["instance_id"], second_boot["instance_id"])
        self.assertNotEqual(first_boot["boot_token_hash"], second_boot["boot_token_hash"])

        # Reconcile retiring -> not running; InspectExit error -> unknown -> rm rejected -> stop sends Destroy
        dom0.live[0]["state"] = "retiring"
        self.assertIn("retiring\t-", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("start", "mypg", dom0=dom0, succeeds=False)

        dom0.live.clear()
        dom0.fail_inspect_exit = True
        self.assertIn("unknown\t-", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("rm", "mypg", dom0=dom0, succeeds=False)
        destroys_before = len(dom0.destroys)
        self.run_vmm("stop", "mypg", dom0=dom0)
        self.assertEqual(len(dom0.destroys), destroys_before + 1)
        dom0.fail_inspect_exit = False
        self.assertIn("stopped\t-", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("start", "mypg", dom0=dom0)

        # StreamLogs with dropped_records + StreamExec with non-zero exit & truncation
        dom0.log_dropped = 3
        logs_res = self.run_vmm("logs", "--tail", "5", "mypg", dom0=dom0)
        self.assertIn("db ready", logs_res.stdout)
        self.assertIn("3 log records dropped", logs_res.stderr)

        dom0.exec_exit_code = 7
        dom0.exec_truncated = True
        exec_res = self.run_vmm("exec", "-i", "mypg", "--", "/bin/echo", "hello", dom0=dom0, stdin_text="pipe-in", succeeds=None)
        self.assertEqual(exec_res.returncode, 7)
        self.assertIn("exec:/bin/echo hello:pipe-in", exec_res.stdout)
        self.assertIn("truncated", exec_res.stderr)
        dom0.exec_exit_code = 0
        dom0.exec_truncated = False

        # vmm sh alias with non-newline final line (mock PTY ignores ClientFrame::End, requires 2 EOT bytes)
        sh_res = self.run_vmm("sh", "mypg", dom0=dom0, stdin_text="echo hi")
        self.assertIn("/bin/sh", sh_res.stdout)
        self.assertTrue(any(f[0] == "Resize" for f in dom0.exec_client_frames))

        # Large bidirectional StreamExec (256 KiB stdin + concurrent 256 KiB stdout, no deadlock)
        dom0.exec_echo_concurrent = True
        big_payload = "A" * (256 * 1024)
        big_res = self.run_vmm("exec", "-i", "mypg", "--", "/bin/cat", dom0=dom0, stdin_text=big_payload)
        self.assertEqual(len(big_res.stdout), len(big_payload))
        dom0.exec_echo_concurrent = False

        # vmm cp round-trip
        src_file = self.root / "upload.txt"
        dst_file = self.root / "download.txt"
        src_file.write_text("copied-via-stream-exec")
        self.run_vmm("cp", str(src_file), "mypg:/tmp/a.txt", dom0=dom0)
        self.run_vmm("cp", "mypg:/tmp/a.txt", str(dst_file), dom0=dom0)
        self.assertEqual(dst_file.read_text(), "copied-via-stream-exec")

        # Offline run --kind machine uses cached image without touching registry; uncached fails with 0 HTTP requests
        req_count = len(reg.requests)
        self.run_vmm("run", "--offline", "--kind", "machine", "-n", "devbox", "postgres:17", dom0=dom0, registry=reg)
        self.assertEqual(len(reg.requests), req_count)
        self.assertEqual(dom0.starts[-1]["kind"], "machine")
        self.assertEqual(dom0.starts[-1]["scope"]["egress_mode"], "DenyAll")
        self.assertEqual(dom0.starts[-1]["definition"]["entrypoint"], [])
        self.assertEqual(dom0.starts[-1]["definition"]["command"], [])
        self.run_vmm("stop", "devbox", dom0=dom0)
        self.run_vmm("rm", "devbox", dom0=dom0)

        fail_off = self.run_vmm("run", "--offline", "debian:trixie-arm64", dom0=dom0, registry=reg, succeeds=False)
        self.assertIn("offline", fail_off.stderr.lower())
        self.assertEqual(len(reg.requests), req_count)

        # Stop, rm, volume rm enforcement
        self.run_vmm("rm", "mypg", dom0=dom0, succeeds=False)
        self.run_vmm("volumes", "rm", "pgdata", dom0=dom0, succeeds=False)
        self.run_vmm("stop", "mypg", dom0=dom0)
        self.run_vmm("rm", "mypg", dom0=dom0)
        self.run_vmm("volumes", "rm", "pgdata", dom0=dom0)
        self.assertNotIn("pgdata", dom0.volumes)

    def test_uncertain_start_and_rollback_cleanup_errors(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        reg = MockOciRegistry()
        self.addCleanup(reg.close)

        # 1. Start succeeds on dom0 with -p 0:8080 then reply is dropped ->
        #    ps adopts as running (read-only, no port bound); explicit start repairs SetPortForwards!
        dom0.drop_start_reply = True
        self.run_vmm("run", "-n", "drop-box", "-p", "0:8080", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        ps_drop = self.run_vmm("ps", dom0=dom0).stdout
        self.assertIn("drop-box\tcontainer\trunning\t-\t-", ps_drop)
        repair_out = self.run_vmm("start", "drop-box", dom0=dom0).stdout
        self.assertIn("127.0.0.1:41000->8080", repair_out)
        self.run_vmm("stop", "drop-box", dom0=dom0)
        self.run_vmm("rm", "drop-box", dom0=dom0)
        self.assertEqual(dom0.overlays, set())
        self.assertEqual(dom0.live, [])

        # 1b. Explicit dom0 JSON rejection (Conflict) -> confirmed stopped & overlay cleaned up (no orphan record)
        dom0.fail_start_before_register = True
        self.run_vmm("run", "--offline", "-n", "rejected-box", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertNotIn("rejected-box", self.run_vmm("ps", dom0=dom0).stdout)
        self.assertEqual(dom0.overlays, set())

        # 1c. In-flight Start drops reply BEFORE registering (InspectExit == Missing!):
        #     MUST stay unknown (never stopped!), normal start refuses to overwrite old_boot,
        #     stop sends Destroy(old_boot) writing stopped_fence -> transitions to stopped,
        #     replaying delayed old Start is rejected with Fenced, then new start succeeds!
        dom0.drop_start_before_register = True
        self.run_vmm("run", "--offline", "-n", "inflight-box", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertEqual(len(dom0.delayed_starts), 1)
        old_start = dom0.delayed_starts[0]
        old_boot = old_start["boot"]
        self.assertIn("inflight-box\tcontainer\tunknown\t-", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("start", "inflight-box", dom0=dom0, succeeds=False)
        self.run_vmm("stop", "inflight-box", dom0=dom0)
        self.assertIn(old_boot["instance_id"], dom0.stopped_fences)
        # Replay the delayed old Start request directly against dom0 and verify Fenced!
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(str(dom0.sock_path))
            send_json_frame(s, [1, {"Start": old_start}])
            replay_reply = read_json_frame(s)
        self.assertEqual(replay_reply, {"Err": "Fenced"})
        self.assertIn("inflight-box\tcontainer\tstopped\t-", self.run_vmm("ps", dom0=dom0).stdout)
        # New start succeeds with a fresh boot!
        self.run_vmm("start", "inflight-box", dom0=dom0)
        self.assertIn("inflight-box\tcontainer\trunning", self.run_vmm("ps", dom0=dom0).stdout)

        # 1d. Inspect transient failure (Fenced) & normal Shutdown failure:
        #     normal stop tries Shutdown and MUST NOT downgrade to Destroy;
        #     MCP vmm_power(stop) on CLI-owned instance is rejected without touching dom0;
        #     MCP vmm_power(stop) on MCP-owned instance under Inspect failure tries Shutdown and does NOT call Destroy!
        dom0.inspect_fault = "Fenced"
        dom0.fail_shutdown = True
        destroys_before = len(dom0.destroys)
        shutdowns_before = len(dom0.shutdowns)
        self.run_vmm("stop", "inflight-box", dom0=dom0, succeeds=False)
        self.assertEqual(len(dom0.shutdowns), shutdowns_before + 1)
        self.assertEqual(len(dom0.destroys), destroys_before, "normal stop must NOT downgrade to Destroy")
        # MCP cannot stop a CLI-owned instance at all (0 dom0 calls).
        mcp_stop_cli = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vmm_power", "arguments": {"instance": "inflight-box", "action": "stop"}}}) + "\n"
        mcp_stop_cli_res = self.run_vmm("mcp", dom0=dom0, registry=reg, stdin_text=mcp_stop_cli)
        self.assertTrue(json.loads(mcp_stop_cli_res.stdout.strip().splitlines()[0])["result"]["isError"])
        self.assertEqual(len(dom0.shutdowns), shutdowns_before + 1)
        self.assertEqual(len(dom0.destroys), destroys_before)
        # Even when Inspect succeeds, Shutdown error on normal stop MUST NOT silently upgrade to Destroy!
        dom0.inspect_fault = None
        self.run_vmm("stop", "inflight-box", dom0=dom0, succeeds=False)
        self.assertEqual(len(dom0.shutdowns), shutdowns_before + 2)
        self.assertEqual(len(dom0.destroys), destroys_before, "normal stop on Shutdown error must NOT call Destroy")
        dom0.inspect_fault = "Fenced"
        dom0.fail_shutdown = False
        self.run_vmm("stop", "-f", "inflight-box", dom0=dom0)
        self.assertEqual(len(dom0.destroys), destroys_before + 1)
        dom0.inspect_fault = None
        self.assertIn("inflight-box\tcontainer\tstopped", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("rm", "inflight-box", dom0=dom0)
        self.assertEqual(dom0.overlays, set())
        self.assertEqual(dom0.live, [])

        # MCP-owned instance: vmm_power(stop) under Inspect failure tries Shutdown and NEVER downgrades to Destroy!
        mcp_create_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "name": "mcp-stop-box"}}}) + "\n"
        mcp_create_res = self.run_vmm("mcp", dom0=dom0, registry=reg, stdin_text=mcp_create_req)
        self.assertFalse(json.loads(mcp_create_res.stdout.strip().splitlines()[0])["result"]["isError"])
        dom0.inspect_fault = "Fenced"
        dom0.fail_shutdown = True
        destroys_m = len(dom0.destroys)
        shutdowns_m = len(dom0.shutdowns)
        mcp_stop_own = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vmm_power", "arguments": {"instance": "mcp-stop-box", "action": "stop"}}}) + "\n"
        mcp_stop_own_res = self.run_vmm("mcp", dom0=dom0, registry=reg, stdin_text=mcp_stop_own)
        self.assertTrue(json.loads(mcp_stop_own_res.stdout.strip().splitlines()[0])["result"]["isError"])
        self.assertEqual(len(dom0.shutdowns), shutdowns_m + 1)
        self.assertEqual(len(dom0.destroys), destroys_m, "MCP stop must NOT downgrade to Destroy")
        dom0.inspect_fault = None
        dom0.fail_shutdown = False
        self.run_vmm("stop", "mcp-stop-box", dom0=dom0)
        self.run_vmm("rm", "mcp-stop-box", dom0=dom0)

        # 1e. Start returns Err(Io) after VM creation -> MUST keep new boot & overlay as unknown!
        dom0.fail_start_after_create_io = True
        self.run_vmm("run", "--offline", "-n", "io-err-box", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertEqual(len(dom0.overlays), 1)
        self.assertIn("io-err-box\tcontainer\tunknown\t-", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("start", "io-err-box", dom0=dom0, succeeds=False)
        self.run_vmm("stop", "io-err-box", dom0=dom0)
        self.run_vmm("rm", "io-err-box", dom0=dom0)
        self.assertEqual(dom0.overlays, set())

        # 1f. Stop with -p 0:8080 when SetPortForwards([]) succeeds but Shutdown fails ->
        #     bound_ports is cleared and persisted immediately (ps shows '-'), and next start rebinds!
        self.run_vmm("run", "--offline", "-n", "port-stop-box", "-p", "0:8080", "postgres:17", dom0=dom0, registry=reg)
        self.assertIn("port-stop-box\tcontainer\trunning\t-\t127.0.0.1:41000->8080", self.run_vmm("ps", dom0=dom0).stdout)
        dom0.fail_shutdown = True
        self.run_vmm("stop", "port-stop-box", dom0=dom0, succeeds=False)
        dom0.fail_shutdown = False
        self.assertEqual(dom0.port_forwards[-1], [])
        self.assertIn("port-stop-box\tcontainer\trunning\t-\t-", self.run_vmm("ps", dom0=dom0).stdout)
        rebound = self.run_vmm("start", "port-stop-box", dom0=dom0).stdout
        self.assertIn("127.0.0.1:41000->8080", rebound)
        self.assertIn("port-stop-box\tcontainer\trunning\t-\t127.0.0.1:41000->8080", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("stop", "port-stop-box", dom0=dom0)
        self.run_vmm("rm", "port-stop-box", dom0=dom0)

        # 2. Port-forward fails AND Destroy succeeds -> clean rollback (overlay & live both empty)
        dom0.fail_port_forwards = True
        self.run_vmm("run", "--offline", "-n", "rb-ok", "-p", "9999:80", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertNotIn("rb-ok", self.run_vmm("ps", dom0=dom0).stdout)
        self.assertEqual(dom0.overlays, set())
        self.assertEqual(dom0.live, [])

        # 3. Port-forward fails AND Destroy fails -> NEVER swallow error or DiscardOverlay or delete record!
        dom0.fail_destroy = True
        rb_fail = self.run_vmm("run", "--offline", "-n", "rb-keep", "-p", "9999:80", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertIn("rollback Destroy failed", rb_fail.stderr)
        self.assertEqual(len(dom0.overlays), 1)
        self.assertEqual(len(dom0.live), 1)
        dom0.fail_port_forwards = False
        dom0.fail_destroy = False
        # Still tracked in state so ps sees it and stop+rm can clean it up!
        self.assertIn("rb-keep\tcontainer\trunning", self.run_vmm("ps", dom0=dom0).stdout)
        self.run_vmm("stop", "rb-keep", dom0=dom0)
        self.run_vmm("rm", "rb-keep", dom0=dom0)

    def test_list_fallback_only_on_disconnect_and_pinned_digest(self):
        dom0 = MockDom0(self.root, list_only=True)
        self.addCleanup(dom0.close)
        reg = MockOciRegistry()
        self.addCleanup(reg.close)

        pinned_ref = f"postgres:17@{reg.index_digest}"
        self.run_vmm("run", "-n", "listbox", pinned_ref, dom0=dom0, registry=reg)
        # Real disconnect on Inspect triggers fallback to List
        self.assertIn("listbox\tcontainer\trunning", self.run_vmm("ps", dom0=dom0).stdout)
        self.assertGreaterEqual(dom0.list_calls, 1)

        # Fenced fault AND partial header truncation on Inspect MUST NOT fall back to List!
        calls_before = dom0.list_calls
        dom0.inspect_fault = "Fenced"
        res = self.run_vmm("ps", dom0=dom0, succeeds=False)
        self.assertIn("Fenced", res.stderr)
        self.assertEqual(dom0.list_calls, calls_before)
        dom0.inspect_fault = None

        dom0.inspect_truncate_header = True
        res_trunc = self.run_vmm("ps", dom0=dom0, succeeds=False)
        self.assertIn("Truncated", res_trunc.stderr)
        self.assertEqual(dom0.list_calls, calls_before)
        dom0.inspect_truncate_header = False

        # Tampered Docker-Content-Digest rejected
        reg.tamper_dcd = True
        bad = self.run_vmm("run", "-n", "bad-dcd", "debian:trixie-arm64", dom0=dom0, registry=reg, succeeds=False)
        self.assertIn("SHA-256 mismatch", bad.stderr)

    def test_oci_rejects_tampered_layer_digest(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        reg = MockOciRegistry(tamper_layer=True)
        self.addCleanup(reg.close)
        res = self.run_vmm("run", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertIn("SHA-256 mismatch", res.stderr)

    def test_carrier_envelope_exec_cancel_and_stalled_peer(self):
        carrier = MockDom0(self.root, carrier=True)
        self.addCleanup(carrier.close)
        reg = MockOciRegistry()
        self.addCleanup(reg.close)

        host_dir = self.root / "cshare"
        host_dir.mkdir()
        self.run_vmm("run", "-n", "c1", "-v", f"{host_dir}:/mnt/c:ro", "-p", "0:8080", "postgres:17", dom0=carrier, registry=reg)
        self.assertEqual(carrier.port_forwards[-1], [{"listen": "127.0.0.1:42000", "guest_port": 8080}])
        self.assertEqual(len(carrier.host_shares), 1)

        # 1. Normal SIGTERM cancel delivers Signal::Kill and exits cleanly with 137
        carrier.exec_wait_for_kill = True
        proc = subprocess.Popen(
            [
                VMM_BIN,
                "--state-dir", str(self.state_dir),
                "--carrier-sock", str(carrier.sock_path),
                "--carrier-lock", str(self.root / "carrier.lock"),
                "exec", "-t", "c1", "--", "/bin/sleep", "60",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 137)
        self.assertTrue(any(f[0] == "Resize" for f in carrier.exec_client_frames))
        self.assertTrue(any(f[0] == "Signal" and f[-1] == 1 for f in carrier.exec_client_frames))
        carrier.exec_wait_for_kill = False

        # 2. Stalled peer with piped stdin -> SIGTERM cancels within bounded ~2s deadline!
        carrier.exec_stall_peer = True
        t0 = time.monotonic()
        proc2 = subprocess.Popen(
            [
                VMM_BIN,
                "--state-dir", str(self.state_dir),
                "--carrier-sock", str(carrier.sock_path),
                "--carrier-lock", str(self.root / "carrier.lock"),
                "exec", "-i", "c1", "--", "/bin/sleep", "60",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc2.stdin.write("pending-input\n")
        proc2.stdin.flush()
        time.sleep(0.2)
        proc2.send_signal(signal.SIGTERM)
        proc2.communicate(timeout=5)
        self.assertLess(time.monotonic() - t0, 3.5)
        self.assertNotEqual(proc2.returncode, 0)
        carrier.exec_stall_peer = False

        # 3. Handshake timeout: both OpenVsock stall AND post-Stream StreamExec write/ACK stall
        carrier.exec_accept_never_read = 2
        t1 = time.monotonic()
        hs_res = self.run_vmm("exec", "--timeout-ms", "400", "c1", "--", "/bin/true", dom0=carrier, succeeds=False)
        self.assertLess(time.monotonic() - t1, 2.0)
        self.assertIn("deadline", hs_res.stderr.lower())
        carrier.exec_accept_never_read = 0

        # Post-Stream stall: carrier replies "Stream" on OpenVsock then stops reading StreamExec/ACK.
        carrier.exec_stall_handshake = 2
        t1b = time.monotonic()
        hs_res2 = self.run_vmm("exec", "--timeout-ms", "400", "c1", "--", "/bin/true", dom0=carrier, succeeds=False)
        elapsed_hs2 = time.monotonic() - t1b
        self.assertGreaterEqual(elapsed_hs2, 0.35)
        self.assertLess(elapsed_hs2, 2.0)
        self.assertIn("deadline", hs_res2.stderr.lower())
        carrier.exec_stall_handshake = 0

        # 4. Downstream stdout pipe stays OPEN and NEVER reads while server floods 40x64KiB ->
        #    actually fills pipe, hits deadline, and exits cleanly with code 1 without hanging!
        carrier.exec_flood_stdout = True
        t2 = time.monotonic()
        proc3 = subprocess.Popen(
            [
                VMM_BIN,
                "--state-dir", str(self.state_dir),
                "--carrier-sock", str(carrier.sock_path),
                "--carrier-lock", str(self.root / "carrier.lock"),
                "exec", "--timeout-ms", "400", "c1", "--", "/bin/yes",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # Deliberately keep proc3.stdout OPEN and do NOT read from it until proc3 exits!
        proc3.wait(timeout=5)
        elapsed_bp = time.monotonic() - t2
        buffered_out = proc3.stdout.read()
        buffered_err = proc3.stderr.read()
        proc3.stdout.close()
        proc3.stderr.close()
        self.assertGreater(len(buffered_out), 0)
        self.assertGreaterEqual(elapsed_bp, 0.35)
        self.assertLess(elapsed_bp, 4.0)
        self.assertEqual(proc3.returncode, 1, f"stderr={buffered_err!r}")
        carrier.exec_flood_stdout = False

        # 5. Downstream stderr pipe stays OPEN and NEVER reads while server floods 40x64KiB ->
        #    actually fills pipe, hits deadline, and exits cleanly with code 1 without hanging!
        carrier.exec_flood_stderr = True
        t3 = time.monotonic()
        proc4 = subprocess.Popen(
            [
                VMM_BIN,
                "--state-dir", str(self.state_dir),
                "--carrier-sock", str(carrier.sock_path),
                "--carrier-lock", str(self.root / "carrier.lock"),
                "exec", "--timeout-ms", "400", "c1", "--", "/bin/yes",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        proc4.wait(timeout=5)
        elapsed_err_bp = time.monotonic() - t3
        buffered_err2 = proc4.stderr.read()
        proc4.stdout.close()
        proc4.stderr.close()
        self.assertGreater(len(buffered_err2), 0)
        self.assertGreaterEqual(elapsed_err_bp, 0.35)
        self.assertLess(elapsed_err_bp, 4.0)
        self.assertEqual(proc4.returncode, 1)
        carrier.exec_flood_stderr = False

        # 6. Slow consumer pauses 0.35s then drains 40 chunks (> 16+16 channel capacity) -> byte-for-byte intact!
        chunks = [f"chunk-{i:02d}:".encode() + (bytes([65 + (i % 26)]) * 32758) + b"\n" for i in range(40)]
        expected_bytes = b"".join(chunks)
        carrier.exec_slow_chunks = chunks
        proc_slow = subprocess.Popen(
            [
                VMM_BIN,
                "--state-dir", str(self.state_dir),
                "--carrier-sock", str(carrier.sock_path),
                "--carrier-lock", str(self.root / "carrier.lock"),
                "exec", "--timeout-ms", "5000", "c1", "--", "/bin/cat",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.35)
        got_out, got_err = proc_slow.communicate(timeout=5)
        carrier.exec_slow_chunks = None
        self.assertEqual(proc_slow.returncode, 0, f"stderr={got_err!r}")
        self.assertEqual(got_out, expected_bytes)

    def test_mcp_six_tools_policy_gates_and_allow_internet(self):
        dom0 = MockDom0(self.root)
        self.addCleanup(dom0.close)
        reg = MockOciRegistry()
        self.addCleanup(reg.close)

        host_dir = self.root / "mcp-host-share"
        host_dir.mkdir()

        # CLI rejects non-loopback 0.0.0.0 bind (aligned with dom0 loopback-only enforcement).
        bad_bind = self.run_vmm("run", "--offline", "-n", "bad-bind", "-p", "0.0.0.0:8082:80", "postgres:17", dom0=dom0, registry=reg, succeeds=False)
        self.assertIn("127.0.0.1", bad_bind.stderr)

        # Create CLI-owned instances + CLI-owned volume + legacy (no-owner) instance & volume:
        self.run_vmm("run", "-n", "cli-net", "postgres:17", dom0=dom0, registry=reg)
        self.run_vmm("run", "--offline", "-n", "cli-share", "-v", f"{host_dir}:/mnt/x:ro", "postgres:17", dom0=dom0, registry=reg)
        self.run_vmm("run", "--offline", "-n", "cli-plain", "-v", "cli-vol:/data", "postgres:17", dom0=dom0, registry=reg)
        self.run_vmm("stop", "cli-plain", dom0=dom0)

        # Inject a legacy instance and legacy volume WITHOUT 'owner' field into dev-state.json:
        state_path = self.state_dir / "dev-state.json"
        st = json.loads(state_path.read_text())
        legacy_inst = dict(st["instances"][-1])
        legacy_inst["id"] = "vmm-legacy001"
        legacy_inst["name"] = "legacy-box"
        legacy_inst["mounts"] = []
        legacy_inst.pop("owner", None)
        st["instances"].append(legacy_inst)
        st["volumes"].append({
            "name": "legacy-vol",
            "scope_id": "dev-local",
            "quota_bytes": 2147483648,
            "owner_uid": 0,
            "owner_gid": 0,
            "mode": 493,
        })
        state_path.write_text(json.dumps(st))
        live_before = [e["boot"] for e in dom0.live]

        def call_mcp(messages, allow_internet=False):
            args = ["mcp"] + (["--allow-internet"] if allow_internet else [])
            payload = "\n".join(json.dumps(m) for m in messages) + "\n"
            res = self.run_vmm(*args, dom0=dom0, registry=reg, stdin_text=payload)
            return [json.loads(line) for line in res.stdout.strip().splitlines() if line.strip()]

        dom0.exec_truncated = True
        dom0.log_dropped = 4
        replies = call_mcp(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vmm_list", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "internet": True}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "vmm_power", "arguments": {"instance": "cli-net", "action": "restart"}}},
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "vmm_exec", "arguments": {"instance": "cli-net", "argv": ["/bin/id"]}}},
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "vmm_logs", "arguments": {"instance": "cli-net", "tail_records": 10}}},
                {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "vmm_logs", "arguments": {"instance": "legacy-box", "tail_records": 10}}},
                {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "instance", "name": "cli-plain"}}},
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "instance", "name": "legacy-box"}}},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "volume", "name": "cli-vol"}}},
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "volume", "name": "legacy-vol"}}},
                {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "name": "steal-vol", "volumes": [{"name": "cli-vol", "guest_path": "/mnt"}]}}},
                {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "name": "mcpbox", "volumes": [{"name": "mcp-vol", "guest_path": "/data"}], "ports": [{"guest_port": 5432}]}}},
                {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "vmm_list", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "vmm_exec", "arguments": {"instance": "mcpbox", "argv": ["/bin/echo", "ok"]}}},
                {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "vmm_logs", "arguments": {"instance": "mcpbox", "tail_records": 10}}},
                {"jsonrpc": "2.0", "id": 18, "method": "tools/call", "params": {"name": "vmm_power", "arguments": {"instance": "mcpbox", "action": "stop"}}},
                {"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "instance", "name": "mcpbox"}}},
                {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "vmm_rm", "arguments": {"target": "volume", "name": "mcp-vol"}}},
            ],
            allow_internet=False,
        )
        tools = replies[1]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["vmm_list", "vmm_run", "vmm_power", "vmm_exec", "vmm_logs", "vmm_rm"])
        schema_str = json.dumps(tools)
        self.assertNotIn('"internet"', schema_str)
        self.assertNotIn("host_path", schema_str)
        self.assertNotIn("bind_host", schema_str)
        ann = {t["name"]: t["annotations"] for t in tools}
        self.assertEqual(ann["vmm_list"], {"readOnlyHint": True, "destructiveHint": False})
        self.assertEqual(ann["vmm_run"], {"readOnlyHint": False, "destructiveHint": False})
        self.assertEqual(ann["vmm_power"], {"readOnlyHint": False, "destructiveHint": False})
        self.assertEqual(ann["vmm_exec"], {"readOnlyHint": False, "destructiveHint": True})
        self.assertEqual(ann["vmm_logs"], {"readOnlyHint": True, "destructiveHint": False})
        self.assertEqual(ann["vmm_rm"], {"readOnlyHint": False, "destructiveHint": True})

        # vmm_list before MCP creates anything sees ZERO CLI or legacy instances/volumes!
        list_empty = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(list_empty["instances"], [])
        self.assertEqual(list_empty["volumes"], [])

        # All unauthorized cross-owner / legacy / internet requests are rejected!
        for idx in range(3, 13):
            self.assertTrue(replies[idx]["result"]["isError"], f"expected error for reply[{idx}]: {replies[idx]}")
        self.assertTrue(all(b in [e["boot"] for e in dom0.live] for b in live_before))

        # MCP self-owned instance + volume lifecycle succeeds and vmm_list shows ONLY MCP-owned resources!
        self.assertFalse(replies[13]["result"]["isError"])
        run_payload = json.loads(replies[13]["result"]["content"][0]["text"])
        self.assertTrue(run_payload["ports"][0]["listen"].startswith("127.0.0.1:"))
        list_mcp = json.loads(replies[14]["result"]["content"][0]["text"])
        self.assertEqual([i["name"] for i in list_mcp["instances"]], ["mcpbox"])
        self.assertEqual([v["name"] for v in list_mcp["volumes"]], ["mcp-vol"])
        exec_payload = json.loads(replies[15]["result"]["content"][0]["text"])
        self.assertTrue(exec_payload["stdout_truncated"])
        self.assertTrue(exec_payload["stderr_truncated"])
        logs_payload = json.loads(replies[16]["result"]["content"][0]["text"])
        self.assertEqual(logs_payload["dropped_records"], 4)
        self.assertEqual(logs_payload["records"][0]["dropped_records"], 4)
        self.assertFalse(replies[17]["result"]["isError"])
        self.assertFalse(replies[18]["result"]["isError"])
        self.assertFalse(replies[19]["result"]["isError"])

        # With --allow-internet: CLI/legacy instances STILL rejected; default internet=false, explicit internet=true!
        replies_on = call_mcp(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vmm_power", "arguments": {"instance": "cli-share", "action": "restart"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vmm_logs", "arguments": {"instance": "cli-share"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "name": "default-off"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "vmm_run", "arguments": {"image": "postgres:17", "name": "explicit-on", "internet": True}}},
            ],
            allow_internet=True,
        )
        run_tool = [t for t in replies_on[0]["result"]["tools"] if t["name"] == "vmm_run"][0]
        self.assertIn("internet", run_tool["inputSchema"]["properties"])
        self.assertTrue(replies_on[1]["result"]["isError"])
        self.assertTrue(replies_on[2]["result"]["isError"])
        self.assertFalse(replies_on[3]["result"]["isError"])
        self.assertEqual(dom0.starts[-2]["scope"]["egress_mode"], "DenyAll")
        self.assertFalse(replies_on[4]["result"]["isError"])
        self.assertEqual(dom0.starts[-1]["scope"]["egress_mode"], "PublicInternet")

        # When restarted WITHOUT --allow-internet, even MCP-owned internet instance 'explicit-on' is hidden & blocked!
        replies_drop_net = call_mcp(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "vmm_list", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "vmm_logs", "arguments": {"instance": "explicit-on"}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "vmm_exec", "arguments": {"instance": "explicit-on", "argv": ["/bin/id"]}}},
            ],
            allow_internet=False,
        )
        list_no_net = json.loads(replies_drop_net[0]["result"]["content"][0]["text"])
        self.assertEqual([i["name"] for i in list_no_net["instances"]], ["default-off"])
        self.assertTrue(replies_drop_net[1]["result"]["isError"])
        self.assertTrue(replies_drop_net[2]["result"]["isError"])


if __name__ == "__main__":
    VMM_BIN = str(Path(sys.argv.pop(1)).resolve())
    unittest.main()
