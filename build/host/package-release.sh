#!/bin/sh
set -eu

repo=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
version=${AGENT_VMM_VERSION:-0.1.0-dev}
release_id=${AGENT_VMM_RELEASE_ID:-$version}
output=${OUTPUT_DIRECTORY:-"$repo/dist"}
guest=${AGENT_VMM_GUEST_BUNDLE:?set AGENT_VMM_GUEST_BUNDLE to the Guest bundle directory}
identity=${CODE_SIGN_IDENTITY:-}
profile=${AGENT_VMM_PROVISIONING_PROFILE:-}
notary_profile=${NOTARYTOOL_PROFILE:-}
asc_key_path=${ASC_KEY_PATH:-}
asc_key_id=${ASC_KEY_ID:-}
asc_issuer_id=${ASC_ISSUER_ID:-}

case "$version" in
	''|latest|*[!A-Za-z0-9._+-]*)
		echo "AGENT_VMM_VERSION must be a stable non-latest version string" >&2
		exit 1
		;;
esac
case "$release_id" in
	''|latest|*[!A-Za-z0-9._+-]*)
		echo "AGENT_VMM_RELEASE_ID must be a stable non-latest release id" >&2
		exit 1
		;;
esac

if [ -n "${PION_TOOLCHAIN:-}" ]; then
	PION_TOOLCHAIN=$(CDPATH= cd -- "$PION_TOOLCHAIN" && pwd)
	export PIONC="${PIONC:-$PION_TOOLCHAIN/bin/pionc}"
	export PION_QBE="${PION_QBE:-$PION_TOOLCHAIN/bin/qbe}"
	export PION_RT_LIB="${PION_RT_LIB:-$PION_TOOLCHAIN/lib/libpionrt.a}"
fi

: "${PIONC:?set PION_TOOLCHAIN or PIONC}"
: "${PION_QBE:?set PION_TOOLCHAIN or PION_QBE}"
: "${PION_RT_LIB:?set PION_TOOLCHAIN or PION_RT_LIB}"
test -x "$PIONC"
test -x "$PION_QBE"
test -f "$PION_RT_LIB"

mkdir -p "$output"
output=$(CDPATH= cd -- "$output" && pwd)
guest=$(CDPATH= cd -- "$guest" && pwd)

pkg_name="agent-vmm-${version}-darwin-arm64"
work=$(mktemp -d "$output/.release-stage.XXXXXX")
work=$(CDPATH= cd -- "$work" && pwd)
trap 'rm -rf "$work"' EXIT

stage="$work/$pkg_name"
mkdir -p "$stage/bin" "$stage/host"

echo "==> Assembling Agent VMM Host.app ($release_id)..."
AGENT_VMM_PACKAGE_PHASE=assemble \
AGENT_VMM_RELEASE_ID="$release_id" \
AGENT_VMM_GUEST_BUNDLE="$guest" \
OUTPUT_DIRECTORY="$stage" \
	sh "$repo/build/host/package.sh"

host_app="$stage/Agent VMM Host.app"
host_bin="$host_app/Contents/MacOS/agent-vmm-host"
host_helpers="$host_app/Contents/Helpers"

echo "==> Building vmm CLI..."
(
	cd "$repo"
	"$PIONC" build --package vmm -o "$stage/bin/vmm" pion
)
chmod 0755 "$stage/bin/vmm"
"$stage/bin/vmm" --help >/dev/null

echo "==> Building Agent VMM.app (Pion + Invar GUI)..."
gui_app="$stage/Agent VMM.app"
gui_bin="$gui_app/Contents/MacOS/agent-vmm-gui"
mkdir -p "$gui_app/Contents/MacOS" "$gui_app/Contents/Resources"
cp "$repo/build/host/GuiInfo.plist" "$gui_app/Contents/Info.plist"

bundle_version=${version#v}
bundle_short_version=$bundle_version
bundle_build_version=${bundle_version%%[-+]*}
case "$bundle_build_version" in
	[0-9]*)
		/usr/bin/plutil -replace CFBundleShortVersionString -string "$bundle_short_version" "$gui_app/Contents/Info.plist"
		/usr/bin/plutil -replace CFBundleVersion -string "$bundle_build_version" "$gui_app/Contents/Info.plist"
		;;
esac
/usr/bin/plutil -lint "$gui_app/Contents/Info.plist"
test "$(/usr/bin/plutil -extract CFBundleIdentifier raw -o - "$gui_app/Contents/Info.plist")" = "surf.afk.agent-vmm.gui"
test "$(/usr/bin/plutil -extract CFBundleName raw -o - "$gui_app/Contents/Info.plist")" = "Agent VMM"
test "$(/usr/bin/plutil -extract LSMinimumSystemVersion raw -o - "$gui_app/Contents/Info.plist")" = "15.0"
test "$(/usr/bin/plutil -extract NSHighResolutionCapable raw -o - "$gui_app/Contents/Info.plist")" = "true"

(
	cd "$repo"
	"$PIONC" build -o "$gui_bin" pion/apps/vmm_gui_app
)
chmod 0755 "$gui_bin"
cp "$repo/LICENSE" "$repo/NOTICE" "$gui_app/Contents/Resources/"

echo "==> Bundling local installer scripts..."
install -m 0755 "$repo/build/host/install.sh" "$stage/host/install.sh"
install -m 0755 "$repo/build/host/uninstall.sh" "$stage/host/uninstall.sh"
install -m 0755 "$repo/build/host/install-local.sh" "$stage/install-local.sh"
install -m 0755 "$repo/build/host/uninstall-local.sh" "$stage/uninstall-local.sh"

sign_mode=adhoc
if [ -n "$identity" ] && [ "$identity" != "-" ]; then
	sign_mode=developer-id
else
	identity="-"
	echo "warning: CODE_SIGN_IDENTITY is not set; signing release artifacts with ad-hoc (-) signature" >&2
fi

sign_binary() {
	if [ "$sign_mode" = developer-id ]; then
		codesign --force --sign "$identity" --options runtime --timestamp "$@"
	else
		codesign --force --sign "$identity" --options runtime "$@"
	fi
}

echo "==> Signing Agent VMM Host.app ($sign_mode)..."
rm -f "$host_app/Contents/embedded.provisionprofile"
host_entitlements_arg=
if [ "$sign_mode" = developer-id ] && [ -n "$profile" ]; then
	test -s "$profile"
	cp "$profile" "$host_app/Contents/embedded.provisionprofile"
	host_entitlements_arg="$repo/build/host/keychain.entitlements.plist"
fi

sign_binary --entitlements "$repo/build/host/vz.entitlements.plist" "$host_helpers/agent-vmm-carrier"
for helper in agent-vmm-lifecycle agent-vmm agent-vmm-service-executor; do
	sign_binary "$host_helpers/$helper"
done
if [ -n "$host_entitlements_arg" ]; then
	sign_binary --entitlements "$host_entitlements_arg" "$host_app"
else
	sign_binary "$host_app"
fi
codesign --verify --deep --strict --verbose=2 "$host_app"

carrier_entitlements="$work/agent-vmm-carrier-entitlements.plist"
codesign -d --xml --entitlements "$carrier_entitlements" "$host_helpers/agent-vmm-carrier"
plutil -convert json -o - "$carrier_entitlements" |
	jq -e '.["com.apple.security.virtualization"] == true and (has("keychain-access-groups") | not)' >/dev/null

echo "==> Signing Agent VMM.app ($sign_mode)..."
sign_binary "$gui_bin"
sign_binary "$gui_app"
codesign --verify --deep --strict --verbose=2 "$gui_app"

echo "==> Signing bin/vmm ($sign_mode)..."
sign_binary "$stage/bin/vmm"
codesign --verify --strict --verbose=2 "$stage/bin/vmm"

if [ "$sign_mode" = developer-id ]; then
	for check_target in "$host_bin" "$gui_bin" "$stage/bin/vmm"; do
		codesign -dv --verbose=4 "$check_target" 2>&1 | grep -q 'Authority=Developer ID Application'
	done
else
	for check_target in "$host_bin" "$gui_bin" "$stage/bin/vmm"; do
		codesign -dv --verbose=4 "$check_target" 2>&1 | grep -q 'Signature=adhoc'
	done
fi

notarized=false
if [ "$sign_mode" = developer-id ]; then
	notarize_zip="$work/notarize-payload.zip"
	if [ -n "$notary_profile" ]; then
		echo "==> Submitting macOS bundles for Apple notarization (keychain profile)..."
		ditto -c -k --norsrc --noextattr --keepParent "$stage" "$notarize_zip"
		xcrun notarytool submit "$notarize_zip" --keychain-profile "$notary_profile" --wait
		xcrun stapler staple "$host_app"
		xcrun stapler staple "$gui_app"
		notarized=true
	elif [ -n "$asc_key_path" ] && [ -n "$asc_key_id" ] && [ -n "$asc_issuer_id" ]; then
		test -s "$asc_key_path"
		echo "==> Submitting macOS bundles for Apple notarization (ASC API key)..."
		ditto -c -k --norsrc --noextattr --keepParent "$stage" "$notarize_zip"
		xcrun notarytool submit "$notarize_zip" \
			--key "$asc_key_path" \
			--key-id "$asc_key_id" \
			--issuer "$asc_issuer_id" \
			--wait
		xcrun stapler staple "$host_app"
		xcrun stapler staple "$gui_app"
		notarized=true
	else
		echo "warning: Developer ID signed without notarization credentials; skipping notarytool" >&2
	fi
fi

archive="$output/${pkg_name}.tar.gz"
checksums="$output/SHA256SUMS.txt"
metadata="$output/release-metadata.json"

echo "==> Creating release archive $archive..."
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$work" -czf "$archive" "$pkg_name"

(
	cd "$output"
	shasum -a 256 "$(basename "$archive")" > "$checksums"
)

archive_sha256=$(awk '{print $1}' "$checksums")
archive_size=$(wc -c < "$archive" | tr -d ' ')
jq -n \
	--arg version "$version" \
	--arg release_id "$release_id" \
	--arg sign_mode "$sign_mode" \
	--argjson notarized "$notarized" \
	--arg artifact "$(basename "$archive")" \
	--arg artifact_sha256 "$archive_sha256" \
	--argjson artifact_size "$archive_size" \
	'{schema_version: 1, platform: "darwin/arm64", version: $version, release_id: $release_id,
	  sign_mode: $sign_mode, notarized: $notarized,
	  artifact: $artifact, artifact_sha256: $artifact_sha256, artifact_size: $artifact_size}' \
	> "$metadata"

cat "$checksums"
cat "$metadata"
