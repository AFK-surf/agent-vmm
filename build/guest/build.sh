#!/bin/sh
set -eu
if [ "$#" -lt 1 ] || [ "$#" -gt 3 ]; then
  echo 'usage: build.sh OUTPUT_DIRECTORY [BUILD_PROFILE] [BUNDLE_FLAVOR]' >&2
  exit 2
fi
output=$1
profile=${2:-development}
flavor=${3:-standalone}
case "$profile" in development|release) ;; *) echo 'build profile must be development or release' >&2; exit 2 ;; esac
case "$flavor" in runtime|standalone) ;; *) echo 'bundle flavor must be runtime or standalone' >&2; exit 2 ;; esac
repository=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
mkdir -p "$output"
output=$(CDPATH= cd -- "$output" && pwd)
set -- docker buildx build --platform linux/arm64 \
  --file "$repository/build/guest/Dockerfile" --build-arg "BUILD_PROFILE=$profile" \
  --output "type=local,dest=$output"
if [ "${AGENT_VMM_REFRESH_DEPENDENCIES:-0}" = 1 ]; then
  set -- "$@" --pull --no-cache-filter tools,buildkit,dependencies
fi
if [ -n "${AGENT_VMM_BUILDX_BUILDER:-}" ]; then
  set -- "$@" --builder "$AGENT_VMM_BUILDX_BUILDER"
fi
if [ -n "${AGENT_VMM_BUILDX_CACHE_FROM:-}" ]; then
  set -- "$@" --cache-from "$AGENT_VMM_BUILDX_CACHE_FROM"
fi
if [ -n "${AGENT_VMM_BUILDX_CACHE_TO:-}" ]; then
  set -- "$@" --cache-to "$AGENT_VMM_BUILDX_CACHE_TO"
fi
"$@" "$repository"
rm -f "$output/mcp-appliance.digest" "$output/mcp-appliance/manifest.pb"
if [ -d "$output/mcp-appliance" ]; then
  rmdir "$output/mcp-appliance" 2>/dev/null || true
fi
