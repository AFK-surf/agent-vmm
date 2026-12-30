#!/bin/sh
set -eu

service_user=

usage() {
	cat <<'EOF'
usage: uninstall-local.sh [--service-user USER]

Uninstalls Agent VMM.app and the vmm CLI symlink on macOS.
EOF
}

while [ "$#" -gt 0 ]; do
	case "$1" in
		--service-user) service_user=${2:-}; shift 2 ;;
		-h|--help) usage; exit 0 ;;
		*) usage >&2; exit 1 ;;
	esac
done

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
