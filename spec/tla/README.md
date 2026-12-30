# Canonical lifecycle models

- `ControllerAllocationLifecycle.tla` owns one controller's ready
  acknowledgement, inventory watermark, epoch, command fence, allocation,
  runtime session, revoke, and atomic admission decision. A disconnect closes
  the command session and preserves the durable allocation. Opening a session
  replaces any prior capability so at most one runtime session is active.
  Revoke is terminal and blocks further allocation after cleanup and Host
  restart.

Run the normal configuration and each single-mechanism negative configuration
with `make tla`. `make tla` downloads its pinned TLC release.

## Implementation anchors

| Model action or invariant | Production owner | Fault or conformance test |
| --- | --- | --- |
| `ControllerReady`, `Allocate`, `InventoryMutation`, `DeleteAllocation`, `OpenSession`, `Disconnect`, `Revoke` | `crates/vmm-core`, `crates/vmm-remote-salix`, and the Host session manager | ready fences, admission, reconnect, single-active session replacement, inventory mutation, revoke, and allocation release tests |

Consumer repositories may refine these actions, but they must not redefine host inventory, epoch, or lifecycle ownership.
