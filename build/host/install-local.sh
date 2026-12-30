#!/bin/sh
set -eu

bundle_dir=$(CDPATH= cd -- "$(dirname "$0")" && pwd -P)
service_user=

usage() {
	cat <<'EOF'
usage: install-local.sh [--service-user USER]

Installs the self-contained Agent VMM.app and links the bundled vmm CLI on macOS.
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

gui_app="$bundle_dir/Agent VMM.app"
test -d "$gui_app"
test -x "$gui_app/Contents/MacOS/agent-vmm-gui"
test -x "$gui_app/Contents/Helpers/agent-vmm-carrier"
test -x "$gui_app/Contents/Helpers/agent-vmm-updater"
test -x "$gui_app/Contents/Resources/bin/vmm"

echo "==> Installing Agent VMM.app..."
if [ "$(id -u)" -eq 0 ] || [ -w /Applications ]; then
	gui_dest="/Applications/Agent VMM.app"
else
	mkdir -p "$service_home/Applications"
	gui_dest="$service_home/Applications/Agent VMM.app"
fi
rm -rf "$gui_dest"
ditto "$gui_app" "$gui_dest"
if [ "$(id -u)" -eq 0 ] && [ "$gui_dest" = "$service_home/Applications/Agent VMM.app" ]; then
	chown -R "$service_user:$(id -gn "$service_user")" "$gui_dest"
fi
echo "Installed app to $gui_dest"

echo "==> Linking bundled vmm CLI..."
path_hint=0
if [ "$(id -u)" -eq 0 ] || [ -w /usr/local/bin ]; then
	mkdir -p /usr/local/bin
	vmm_dest="/usr/local/bin/vmm"
else
	mkdir -p "$service_home/.local/bin"
	vmm_dest="$service_home/.local/bin/vmm"
	case ":${PATH:-}:" in
		*":$service_home/.local/bin:"*) ;;
		*) path_hint=1 ;;
	esac
fi
ln -sfn "$gui_dest/Contents/Resources/bin/vmm" "$vmm_dest"
echo "Linked CLI $vmm_dest -> $gui_dest/Contents/Resources/bin/vmm"

echo "==> Verifying vmm CLI..."
"$vmm_dest" --help >/dev/null

echo ""
echo "Agent VMM installation complete."
echo ""
echo "Installed:"
echo "  App bundle:   $gui_dest"
echo "  CLI symlink:  $vmm_dest -> $gui_dest/Contents/Resources/bin/vmm"
if [ "$path_hint" -eq 1 ]; then
	echo ""
	echo "Add ~/.local/bin to your PATH to run 'vmm' directly:"
	echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi
echo ""
echo "Quickstart:"
echo "  1. Open the desktop app: open \"$gui_dest\""
echo "  2. List running VMs:     $vmm_dest ps"
echo "  3. Start an interactive container:"
echo "       $vmm_dest run -it alpine:latest -- /bin/sh"
echo "  4. Start the MCP server: $vmm_dest mcp"
