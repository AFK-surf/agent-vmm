#!/bin/sh
set -eu

bundle_dir=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
service_type=auto
service_user=
purge=

usage() {
	cat <<'EOF'
usage: uninstall-local.sh [--service-type agent|daemon|auto] [--service-user USER] [--purge]

Uninstalls Agent VMM Host, Agent VMM.app, and the vmm CLI on macOS.
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
		--service-type) service_type=${2:-}; shift 2 ;;
		--service-user) service_user=${2:-}; shift 2 ;;
		--purge) purge=--purge; shift ;;
		-h|--help) usage; exit 0 ;;
		*) usage >&2; exit 1 ;;
	esac
done

case "$service_type" in
	agent|daemon|auto) ;;
	*) echo "invalid --service-type: $service_type (expected agent, daemon, or auto)" >&2; exit 1 ;;
esac

if [ -z "$service_user" ]; then
	if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
		service_user=$SUDO_USER
	else
		service_user=$(id -un)
	fi
fi

service_home=$(dscl . -read "/Users/$service_user" NFSHomeDirectory | awk '{print $2}')
case "$service_home" in
	/*) ;;
	*) echo "cannot resolve home directory for user $service_user" >&2; exit 1 ;;
esac
test "$service_home" != "/"

host_uninstaller="$bundle_dir/host/uninstall.sh"
installed_host_helper="$service_home/Library/Application Support/Agent VMM Host/current/Agent VMM Host.app/Contents/Helpers/agent-vmm-lifecycle"

if [ -f "$host_uninstaller" ] && [ -x "$installed_host_helper" ]; then
	echo "==> Uninstalling Agent VMM Host ($service_type for $service_user)..."
	if [ -n "$purge" ]; then
		OUTPUT_DIRECTORY="$bundle_dir" sh "$host_uninstaller" \
			--service-type "$service_type" \
			--service-user "$service_user" \
			"$purge"
	else
		OUTPUT_DIRECTORY="$bundle_dir" sh "$host_uninstaller" \
			--service-type "$service_type" \
			--service-user "$service_user"
	fi
else
	echo "==> Agent VMM Host is not installed; skipping host uninstall."
fi

remove_path() {
	target=$1
	if [ ! -e "$target" ] && [ ! -L "$target" ]; then
		return 0
	fi
	parent=$(dirname "$target")
	if [ "$(id -u)" -eq 0 ] || [ -w "$parent" ]; then
		rm -rf "$target"
		echo "Removed $target"
	else
		echo "warning: cannot remove $target without administrator access (run with sudo)" >&2
	fi
}

echo "==> Removing Agent VMM.app..."
remove_path "/Applications/Agent VMM.app"
remove_path "$service_home/Applications/Agent VMM.app"

echo "==> Removing vmm CLI..."
remove_path "/usr/local/bin/vmm"
remove_path "$service_home/.local/bin/vmm"

echo "Agent VMM uninstall complete."
