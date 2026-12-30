#!/bin/sh
set -eu

# Pre-compile third-party dependencies for Guest binaries and xtask into the
# Docker image layer so BuildKit remote caches (e.g. type=gha,mode=max) reuse
# compiled crates across CI runs whenever Cargo.lock is unchanged.

create_member_stubs() {
  dir=$1
  manifest="$dir/Cargo.toml"
  [ -f "$manifest" ] || return 0
  mkdir -p "$dir/src"
  case "$dir" in
    xtask|bins/*)
      printf 'fn main() {}\n' > "$dir/src/main.rs"
      ;;
  esac
  case "$dir" in
    crates/*|bins/agent-vmm-host|bins/vmm-guest-init)
      : > "$dir/src/lib.rs"
      ;;
  esac

  # Create stub files for any explicit [[bin]] or [[test]] targets in Cargo.toml
  # so `cargo build --locked` parses the full workspace manifest without errors.
  awk '
    /^\[\[bin\]\]/  { section="bin";  name=""; path=""; next }
    /^\[\[test\]\]/ { section="test"; name=""; path=""; next }
    /^\[/           {
      if (section != "") {
        if (path != "") print section ":" path
        else if (name != "") print section ":" (section == "test" ? "tests/" name ".rs" : "src/bin/" name ".rs")
      }
      section=""; name=""; path=""; next
    }
    section != "" && /^name[[:space:]]*=/ {
      val=$0; sub(/^[^"]*"/, "", val); sub(/".*$/, "", val); name=val
    }
    section != "" && /^path[[:space:]]*=/ {
      val=$0; sub(/^[^"]*"/, "", val); sub(/".*$/, "", val); path=val
    }
    END {
      if (section != "") {
        if (path != "") print section ":" path
        else if (name != "") print section ":" (section == "test" ? "tests/" name ".rs" : "src/bin/" name ".rs")
      }
    }
  ' "$manifest" | while IFS=: read -r kind relpath; do
    [ -n "$relpath" ] || continue
    target_path="$dir/$relpath"
    mkdir -p "$(dirname "$target_path")"
    if [ "$kind" = "bin" ]; then
      printf 'fn main() {}\n' > "$target_path"
    else
      : > "$target_path"
    fi
  done
}

create_member_stubs xtask
for dir in bins/* crates/*; do
  [ -d "$dir" ] && create_member_stubs "$dir"
done

export CARGO_INCREMENTAL=0
target=aarch64-unknown-linux-musl
cargo build --locked --release --target "$target" -p l4h-dom0d -p vmm-guest-init -p xtask

# Remove dummy workspace crate artifacts and fingerprints so the real compile
# stage rebuilds the 7 Guest crates from their actual sources while reusing all
# compiled third-party crates in target/.
for pkg in l4h-dom0d l4h_dom0d vmm-guest-init vmm_guest_init vmm-core vmm_core \
           vmm-dom0 vmm_dom0 vmm-guest-proto vmm_guest_proto vmm-l4hctl vmm_l4hctl xtask; do
  rm -rf "target/$target/release/.fingerprint/${pkg}-"* \
         "target/$target/release/deps/lib${pkg}-"* \
         "target/$target/release/deps/${pkg}-"* \
         "target/$target/release/${pkg}"
done
rm -rf xtask/src bins/l4h-dom0d/src bins/vmm-guest-init/src \
       crates/vmm-core/src crates/vmm-dom0/src crates/vmm-guest-proto/src crates/vmm-l4hctl/src
