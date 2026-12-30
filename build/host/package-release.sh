#!/bin/sh
set -eu

repo=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
version=${AGENT_VMM_VERSION:-0.1.0-dev}
build_number=${AGENT_VMM_BUILD_NUMBER:-1}
release_id=${AGENT_VMM_RELEASE_ID:-$version}
output=${OUTPUT_DIRECTORY:-"$repo/dist"}
guest=${AGENT_VMM_GUEST_BUNDLE:?set AGENT_VMM_GUEST_BUNDLE to the Guest bundle directory}
updater_helper=${AGENT_VMM_UPDATER_HELPER:-}
skip_dmg=${AGENT_VMM_SKIP_DMG:-0}
identity=${CODE_SIGN_IDENTITY:-}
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
case "$build_number" in
	''|*[!0-9]*|0)
		echo "AGENT_VMM_BUILD_NUMBER must be a positive integer" >&2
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
for artifact in Image initramfs.xz rootfs.squashfs manifest.json THIRD_PARTY_NOTICES; do
	test -s "$guest/$artifact"
done

pkg_name="agent-vmm-${version}-darwin-arm64"
work=$(mktemp -d "$output/.release-stage.XXXXXX")
work=$(CDPATH= cd -- "$work" && pwd)
trap 'rm -rf "$work"' EXIT

stage="$work/$pkg_name"
gui_app="$stage/Agent VMM.app"
gui_macos="$gui_app/Contents/MacOS"
gui_helpers="$gui_app/Contents/Helpers"
gui_resources="$gui_app/Contents/Resources"
gui_bin="$gui_macos/agent-vmm-gui"
carrier_bin="$gui_helpers/agent-vmm-carrier"
updater_bin="$gui_helpers/agent-vmm-updater"
vmm_bin="$gui_resources/bin/vmm"

mkdir -p "$gui_macos" "$gui_helpers" "$gui_resources/bin" "$gui_resources/Guest"

echo "==> Building agent-vmm-carrier (aarch64-apple-darwin)..."
rust_target=${CARGO_TARGET_DIR:-"$repo/target/host-rust"}
mkdir -p "$rust_target"
CARGO_TARGET_DIR=$(CDPATH= cd -- "$rust_target" && pwd)
export CARGO_TARGET_DIR
target=aarch64-apple-darwin
(
	cd "$repo"
	cargo build --locked --release --target "$target" -p agent-vmm-carrier
)
cp "$CARGO_TARGET_DIR/$target/release/agent-vmm-carrier" "$carrier_bin"
chmod 0755 "$carrier_bin"

echo "==> Bundling Linux arm64 Guest artifacts..."
for artifact in Image initramfs.xz rootfs.squashfs manifest.json THIRD_PARTY_NOTICES; do
	cp "$guest/$artifact" "$gui_resources/Guest/$artifact"
done

echo "==> Building vmm CLI..."
(
	cd "$repo"
	"$PIONC" build --package vmm -o "$vmm_bin" pion
)
chmod 0755 "$vmm_bin"
"$vmm_bin" --help >/dev/null

echo "==> Building Agent VMM.app (Pion + Invar GUI)..."
cp "$repo/build/host/GuiInfo.plist" "$gui_app/Contents/Info.plist"
printf 'APPL????' > "$gui_app/Contents/PkgInfo"

bundle_short_version=${version#v}
/usr/bin/plutil -replace CFBundleShortVersionString -string "$bundle_short_version" "$gui_app/Contents/Info.plist"
/usr/bin/plutil -replace CFBundleVersion -string "$build_number" "$gui_app/Contents/Info.plist"
/usr/bin/plutil -lint "$gui_app/Contents/Info.plist"
test "$(/usr/bin/plutil -extract CFBundleIdentifier raw -o - "$gui_app/Contents/Info.plist")" = "surf.afk.agent-vmm.gui"
test "$(/usr/bin/plutil -extract CFBundleName raw -o - "$gui_app/Contents/Info.plist")" = "Agent VMM"
test "$(/usr/bin/plutil -extract LSMinimumSystemVersion raw -o - "$gui_app/Contents/Info.plist")" = "15.0"
test "$(/usr/bin/plutil -extract NSHighResolutionCapable raw -o - "$gui_app/Contents/Info.plist")" = "true"
test "$(/usr/bin/plutil -extract InvarUpdaterHelper raw -o - "$gui_app/Contents/Info.plist")" = "Contents/Helpers/agent-vmm-updater"

(
	cd "$repo"
	"$PIONC" build -o "$gui_bin" pion/apps/vmm_gui_app
)
chmod 0755 "$gui_bin"

if [ -n "$updater_helper" ]; then
	test -x "$updater_helper"
	cp "$updater_helper" "$updater_bin"
	chmod 0755 "$updater_bin"
else
	echo "==> Building bundled agent-vmm-updater helper..."
	python3 -B "$repo/scripts/publish-pion-release.py" build-updater-helper --out "$updater_bin"
	chmod 0755 "$updater_bin"
fi

cp "$repo/LICENSE" "$repo/NOTICE" "$gui_resources/"

echo "==> Bundling local installer scripts..."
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
		codesign --force --sign "$identity" "$@"
	fi
}

echo "==> Signing single Agent VMM.app ($sign_mode)..."
sign_binary --entitlements "$repo/build/host/vz.entitlements.plist" "$carrier_bin"
sign_binary "$updater_bin"
sign_binary "$vmm_bin"
sign_binary "$gui_bin"
if [ "$sign_mode" = developer-id ]; then
	codesign --force --sign "$identity" --options runtime --timestamp "$gui_app"
else
	codesign --force --sign - --identifier surf.afk.agent-vmm.gui "$gui_app"
fi
codesign --verify --deep --strict --verbose=2 "$gui_app"

carrier_entitlements="$work/agent-vmm-carrier-entitlements.plist"
codesign -d --xml --entitlements "$carrier_entitlements" "$carrier_bin"
plutil -convert json -o - "$carrier_entitlements" |
	jq -e '.["com.apple.security.virtualization"] == true and (has("keychain-access-groups") | not)' >/dev/null

if [ "$sign_mode" = developer-id ]; then
	for check_target in "$carrier_bin" "$updater_bin" "$vmm_bin" "$gui_bin"; do
		codesign -dv --verbose=4 "$check_target" 2>&1 | grep -q 'Authority=Developer ID Application'
	done
else
	for check_target in "$carrier_bin" "$updater_bin" "$vmm_bin" "$gui_bin"; do
		codesign -dv --verbose=4 "$check_target" 2>&1 | grep -q 'Signature=adhoc'
	done
fi

notarized=false
if [ "$sign_mode" = developer-id ]; then
	notarize_zip="$work/notarize-payload.zip"
	if [ -n "$notary_profile" ]; then
		echo "==> Submitting Agent VMM.app for Apple notarization (keychain profile)..."
		ditto -c -k --norsrc --noextattr --keepParent "$gui_app" "$notarize_zip"
		xcrun notarytool submit "$notarize_zip" --keychain-profile "$notary_profile" --wait
		xcrun stapler staple "$gui_app"
		notarized=true
	elif [ -n "$asc_key_path" ] && [ -n "$asc_key_id" ] && [ -n "$asc_issuer_id" ]; then
		test -s "$asc_key_path"
		echo "==> Submitting Agent VMM.app for Apple notarization (ASC API key)..."
		ditto -c -k --norsrc --noextattr --keepParent "$gui_app" "$notarize_zip"
		xcrun notarytool submit "$notarize_zip" \
			--key "$asc_key_path" \
			--key-id "$asc_key_id" \
			--issuer "$asc_issuer_id" \
			--wait
		xcrun stapler staple "$gui_app"
		notarized=true
	else
		echo "warning: Developer ID signed without notarization credentials; skipping notarytool" >&2
	fi
fi

app_zip="$output/Agent-VMM-macos-arm64.app.zip"
dmg_out="$output/Agent-VMM-macos-arm64.dmg"
archive="$output/${pkg_name}.tar.gz"
checksums="$output/SHA256SUMS.txt"
metadata="$output/release-metadata.json"

echo "==> Creating updater bundle archive $app_zip..."
rm -f "$app_zip"
ditto -c -k --norsrc --noextattr --keepParent "$gui_app" "$app_zip"

dmg_name=""
if [ "$skip_dmg" != "1" ]; then
	echo "==> Creating disk image $dmg_out..."
	dmg_stage="$work/dmg-root"
	mkdir -p "$dmg_stage"
	ditto "$gui_app" "$dmg_stage/Agent VMM.app"
	ln -s /Applications "$dmg_stage/Applications"
	rm -f "$dmg_out"
	hdiutil create \
		-srcfolder "$dmg_stage" \
		-volname "Agent VMM" \
		-fs HFS+ \
		-format UDZO \
		-ov \
		"$dmg_out" >/dev/null
	dmg_name=$(basename "$dmg_out")
fi

echo "==> Creating release tarball $archive..."
COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata -C "$work" -czf "$archive" "$pkg_name"

(
	cd "$output"
	if [ -n "$dmg_name" ]; then
		shasum -a 256 "$(basename "$app_zip")" "$dmg_name" "$(basename "$archive")" > "$checksums"
	else
		shasum -a 256 "$(basename "$app_zip")" "$(basename "$archive")" > "$checksums"
	fi
)

app_zip_sha256=$(shasum -a 256 "$app_zip" | awk '{print $1}')
app_zip_size=$(wc -c < "$app_zip" | tr -d ' ')
archive_sha256=$(shasum -a 256 "$archive" | awk '{print $1}')
archive_size=$(wc -c < "$archive" | tr -d ' ')
jq -n \
	--arg version "$version" \
	--argjson build_number "$build_number" \
	--arg release_id "$release_id" \
	--arg sign_mode "$sign_mode" \
	--argjson notarized "$notarized" \
	--arg app_zip "$(basename "$app_zip")" \
	--arg app_zip_sha256 "$app_zip_sha256" \
	--argjson app_zip_size "$app_zip_size" \
	--arg dmg "$dmg_name" \
	--arg artifact "$(basename "$archive")" \
	--arg artifact_sha256 "$archive_sha256" \
	--argjson artifact_size "$archive_size" \
	'{schema_version: 2, platform: "darwin/arm64", version: $version, build_number: $build_number,
	  release_id: $release_id, sign_mode: $sign_mode, notarized: $notarized,
	  app_zip: $app_zip, app_zip_sha256: $app_zip_sha256, app_zip_size: $app_zip_size,
	  dmg: $dmg, artifact: $artifact, artifact_sha256: $artifact_sha256, artifact_size: $artifact_size}' \
	> "$metadata"

cat "$checksums"
cat "$metadata"
