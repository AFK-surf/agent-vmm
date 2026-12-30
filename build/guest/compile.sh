#!/bin/sh
set -eu

export CARGO_INCREMENTAL=0
target=aarch64-unknown-linux-musl
# Native Alpine builds use musl for C dependencies as well as Rust.
# Build xtask with the same target triple so it shares compiled dependencies
# with l4h-dom0d and vmm-guest-init instead of compiling them twice.
cargo build --locked --release --target "$target" -p l4h-dom0d -p vmm-guest-init -p xtask
mkdir -p /binaries
install -m 0755 "target/$target/release/l4h-dom0d" "target/$target/release/vmm-guest-init" /binaries/
strip --strip-all /binaries/l4h-dom0d /binaries/vmm-guest-init
install -m 0755 "target/$target/release/xtask" /usr/local/bin/xtask
/usr/local/bin/xtask notices -o /binaries/THIRD_PARTY_NOTICES -licenses /src/third_party/licenses \
  -cargo-manifest /src/bins/l4h-dom0d/Cargo.toml -cargo-manifest /src/bins/vmm-guest-init/Cargo.toml \
  -cargo-target "$target"
