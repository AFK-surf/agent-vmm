# Pion VMM Host prototype

The `vmm_host` package owns a pool's registrations, boot identities, and request receipts. An embedded process or the standalone `vmm_cli` can own the pool.

## Embed the package

Add `pion/packages/vmm_host` as a Pion dependency. Link against one SQLite implementation with WAL and `SQLITE_OPEN_NOFOLLOW` support. The library leaves SQLite linking to the caller. An embedded process can link its own static archive.

Create a pool directory with mode `0700`. Call `open(world, pool_dir)` and then `reconcile_after_restart` before recording new boots. Serialize calls on the returned `Host` on one thread. Call `close(world, host)` at shutdown. The Host resolves parent directory aliases. It refuses a symbolic link at the database path. Keep the directory and its lock file under the pool owner's control.

The Host holds `vmm.lock` until close or process exit. SQLite stores pool state, registrations, scopes, boot identities, observations, and request receipts. The database also stores developer configuration and event revisions. The database uses WAL, full synchronization, and foreign keys. An unknown schema version or application ID fails at open. Migration from Rust Host databases requires a separate cutover.

| Call | Result |
| --- | --- |
| `register(host, request_id, registration_id)` | Creates an active registration. |
| `registration_phase(host, registration_id)` | Returns `active`, `retiring`, or `retired`. |
| `record_boot(host, request_id, registration_id, boot_json)` | Records a dom0 `BootIdentity` before an external launch. Binds the scope to the registration. Replace its current boot identity only after reconciliation marks that boot absent. |
| `begin_retirement(host, request_id, registration_id)` | Commits the admission fence and returns the accepted phase. |
| `reconcile_after_restart(world, host, endpoint)` | Resumes retirement and reports adopted, absent, unverified, unowned, and retired counts plus blocked registration IDs and errors. |
| `observations(host, registration_id)` | Returns observed phases and boot identities. Only adopted entries return an l4h VM ID. |
| `convert_oci(world, helper, archive, manifest_hex, output)` | Runs the Rust OCI converter and returns artifact metadata as JSON. |

Use a unique request ID per authorized mutation. The mutation and result commit together. After a lost response, retry with the same ID and payload. A replay returns the original result even if the registration changes phase. The caller authorizes requests and controls VM launch.

Retirement commits the `retiring` state before sending a dom0 request. The Host retries cleanup of the recorded boots and verifies their absence before it commits a `retired` tombstone. The tombstone rejects registration ID reuse. A boot identity or VM ID conflict blocks retirement of that registration. A matching dom0 catalog entry permits explicit retirement when Guest health fails. Other registrations continue. The caller serializes boot recording, external launches, and reconciliation.

## Connect to dom0

Use `Endpoint::Linux(socket)` for the private Linux dom0 Unix socket. Use `Endpoint::Carrier(lock, socket)` for macOS. In carrier mode the Host checks `carrier.lock` and opens dom0 port 8180 through `carrier.sock`.

Use the dom0 build from this revision. The version 1 `Inspect` response reports each VM as `verified`, `retiring`, or `unverified`. Only verified VMs can be adopted. A health failure affects only that entry. The Host compares the scope, sandbox, generation, instance, boot token hash, and any known l4h VM ID before adoption. An absent observation clears the numeric VM ID. The boot identity stays in the database until replacement or retirement. Carrier lifetime is independent of the Host connection.

The Host records the canonical endpoint path after its first successful inventory. Keep that endpoint wired to the same dom0 pool across restarts. The path binds configuration, so operators must preserve the endpoint's backing pool.

For developer commands on Linux, start `l4h-dom0d` with `--trusted-unix SOCKET`. Put the socket in a private directory. Run the Host with the effective UID of `l4h-dom0d` and give `serve` this socket path. The separate listener uses mode `0600` and checks the peer UID before it opens a trusted dom0 call. The default Linux control listener retains its existing admission rules. On macOS, use the Carrier endpoint.

## Run the CLI and managed service

Use the Pion compiler, QBE, and runtime from one toolchain.

```sh
"$PIONC" build --package vmm_cli -o vmm-cli pion
./vmm-cli POOL register REQUEST REGISTRATION
./vmm-cli POOL reconcile linux DOM0_SOCKET
./vmm-cli POOL serve linux DOM0_SOCKET
./vmm-cli POOL call phase REGISTRATION
./vmm-cli POOL call observations REGISTRATION
./vmm-cli POOL call reconcile
```

On macOS pass `carrier CARRIER_LOCK CARRIER_SOCKET` after `serve` or `reconcile`. A process supervisor can run `serve` in the foreground under the pool owner. The service holds the writer lock and accepts commands over the private `vmm.sock` socket. The service reconciles at startup, after retirement requests, and on explicit requests. It retries failed reconciliation and unfinished retirements. It fences new boot records until it obtains a valid inventory. Use `call` while the service owns the pool. For a one-shot boot record, append `linux DOM0_SOCKET` or `carrier CARRIER_LOCK CARRIER_SOCKET` to the command. Send SIGTERM to close the service.

## Developer CLI

Build the host worker with `cargo build --locked -p vmm-host-io`. Set `VMM_HOST_IO` to its absolute path in the `serve` environment. The Host uses `/usr/bin/openssl` to hash each new boot token. Configure the Carrier or host supervisor to write the serial log to `POOL/serial.log`.

| Command after `vmm POOL` | Operation |
| --- | --- |
| `build ABS_CONTEXT_TAR DOCKERFILE [--internet]` | Run BuildKit in a disposable build VM and install its OCI output. |
| `build --oci ABS_ARCHIVE MANIFEST` | Install a local OCI archive by its manifest digest. |
| `run ID MANIFEST [--preset app\|machine] [--cpus N] [--memory MIB] [-- ARG ...]` | Start an installed image. Use a lowercase SHA-256 manifest digest. |
| `exec [-it] ID COMMAND [ARG ...]` | Run a guest command, with an optional terminal and stdin. |
| `logs [-f]` | Read the Host serial log. Follow appends with `-f`. |
| `ps`, `stop ID`, `rm ID` | List sandboxes, stop a sandbox, or delete its configuration and root disk. |
| `cp SOURCE DESTINATION` | Transfer one file. Use `ID:PATH` for the guest endpoint. |
| `config clone SOURCE TARGET` | Copy settings and loopback mappings. The copy starts with zero ShareGrants and zero public mappings. |
| `port add ID HOST_PORT GUEST_PORT [--public]` | Save a mapping. Use `--public` to bind every IPv4 interface. The default address is `127.0.0.1`. |
| `port rm ID HOST_PORT`, `port list ID` | Remove or list saved mappings. |
| `share grant ID NAME ABS_DIR`, `share revoke ID NAME` | Authorize or revoke use of a host directory for file copy. |
| `volume export ID VOLUME ARCHIVE`, `volume import ID VOLUME GUEST_PATH ARCHIVE` | Transfer a tar archive through a volume lease. The import path must be new. |
| `watch [AFTER_REVISION]` | Stream configuration, sandbox state, and port events in revision order. |

The `machine` preset clears the image entrypoint and command. Its VM stays idle until it receives a guest command. `stop` keeps the encrypted root disk. `run` with the same ID and configuration starts it again.

Set `VMM_POOL` to run developer commands without an explicit pool argument. The default is `agent-vmm` under `XDG_STATE_HOME` or `~/.local/state`.

`vmm mcp` starts a JSON-RPC server on stdin and stdout. The server advertises sixteen tools. To copy a host file, supply an existing ShareGrant name and a path relative to its root. The server verifies the root identity and opens each path component without following links.

The socket starts each operation with a JSON frame. Every frame uses a four-byte big-endian body length. Binary output starts with byte `0` for data or byte `1` for stderr. A client sends byte `0` followed by input data, then byte `2` alone to end input. The operation ends with a JSON status frame. The service gives long streams their own workers and keeps SQLite writes in the control loop.

Build the OCI adapter on the Host system.

```sh
cargo build --locked -p vmm-dom0 --bin oci-to-erofs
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

The Linux CI job uses a pinned public Pion toolchain and installs the SQLite development library. A runner can select an existing Pion installation with `AGENT_VMM_PION_TOOLCHAIN`.
