# Pion VMM Host prototype

The `vmm_host` package owns a pool's registrations, boot identities, and request receipts. An embedded process or the standalone `vmm_cli` can own the pool.

## Embed the package

Add `pion/packages/vmm_host` as a Pion dependency. Link against one SQLite implementation with WAL and `SQLITE_OPEN_NOFOLLOW` support. An embedded process can supply SQLite from its static archive.

Create a pool directory with mode `0700`. Call `open(world, pool_dir)` before accepting requests. Serialize calls on the returned `Host` on one thread. Call `close(world, host)` at shutdown. The Host resolves parent directory aliases. It refuses a symbolic link at the database path. Keep the directory and its lock file under the pool owner's control.

The Host holds `vmm.lock` until close or process exit. The six SQLite tables store pool state, registrations, scopes, boot identities, observations, and request receipts. The database uses WAL, full synchronization, and foreign keys. An unknown schema version or application ID fails at open. Create a new pool for the prototype. Migration from Rust Host databases requires a separate cutover.

| Call | Result |
| --- | --- |
| `register(host, request_id, registration_id)` | Creates an active registration. |
| `registration_phase(host, registration_id)` | Returns `active`, `retiring`, or `retired`. |
| `record_boot(host, request_id, registration_id, boot_json)` | Records a dom0 `BootIdentity` before an external launch. Binds the scope to the registration. |
| `begin_retirement(host, request_id, registration_id)` | Commits the admission fence and returns the accepted phase. |
| `reconcile_after_restart(world, host, endpoint)` | Resumes retirement and reports adopted, absent, unverified, unowned, and retired counts. |
| `observations(host, registration_id)` | Returns observed phases and boot identities. Only adopted entries return an l4h VM ID. |
| `convert_oci(world, helper, archive, manifest_hex, output)` | Runs the Rust OCI converter and returns artifact metadata as JSON. |

Use a unique request ID per authorized mutation. The mutation and result commit together. After a lost response, retry with the same ID and payload. A replay returns the original result even if the registration changes phase. The caller authorizes requests and controls VM launch.

Retirement commits the `retiring` state before sending a dom0 request. The Host retries cleanup of the recorded boots and verifies their absence before it commits a `retired` tombstone. The tombstone rejects registration ID reuse. An unexpected boot in an owned scope blocks retirement.

## Connect to dom0

Use `Endpoint::Linux(socket)` for the private Linux dom0 Unix socket. Use `Endpoint::Carrier(lock, socket)` for macOS. In carrier mode the Host checks `carrier.lock` and opens dom0 port 8180 through `carrier.sock`.

Use the dom0 build from this revision. The version 1 `Inspect` request authenticates running VMs, with no implicit VM destruction. The Host compares the scope, sandbox, generation, instance, boot token hash, and any known l4h VM ID before adoption. Missing or mismatched observations preserve the saved identity. Carrier lifetime is independent of the Host connection.

The Host records the canonical endpoint path after its first successful inventory. Keep that endpoint wired to the same dom0 pool across restarts. The path binds configuration, so operators must preserve the endpoint's backing pool.

## Run the CLI and managed service

Use the Pion compiler, QBE, and runtime from one toolchain.

```sh
"$PIONC" build --package vmm_cli -o vmm-cli pion
./vmm-cli POOL register REQUEST REGISTRATION
./vmm-cli POOL reconcile linux DOM0_SOCKET
./vmm-cli POOL serve linux DOM0_SOCKET
./vmm-cli POOL call phase REGISTRATION
```

On macOS pass `carrier CARRIER_LOCK CARRIER_SOCKET` after `serve` or `reconcile`. A process supervisor can run `serve` in the foreground under the pool owner. The service holds the writer lock and accepts commands over the private `vmm.sock` socket. It retries dom0 failures and fences new boot records while reconciliation is pending. Use `call` for registration, phase, boot, and retirement commands while the service owns the pool. Send SIGTERM to close the service.

Build the OCI adapter on the Host system.

```sh
cargo build --locked -p vmm-dom0 --example oci-to-erofs
./vmm-cli POOL convert-oci HELPER ARCHIVE MANIFEST_HEX OUTPUT
```

Supply the trusted helper's absolute path. Pass an absolute OCI archive path, a manifest digest as 64 hex digits, and an absolute output path in private staging. The helper uses the existing Rust virtual tree and writes EROFS on the Host. Its JSON result contains `physical_bytes`, `sha256`, and `defaults`. The caller manages artifact import and cleanup.

## Verify

```sh
"$PIONC" test --package vmm_host pion
"$PIONC" build --package vmm_cli -o vmm-cli pion
python3 pion/tests/host_test.py ./vmm-cli -v
```

The integration tests use SQLite and Unix sockets with framed carrier and dom0 fixtures. Live hypervisor validation requires an independent VM test environment.
