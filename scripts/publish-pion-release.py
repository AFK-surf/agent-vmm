#!/usr/bin/env python3
"""Stamp release builds, build pinned updater tools, and publish updates via pion_release."""

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PION_NATIVE_REPO = "https://github.com/AFK-surf/pion-native.git"
PION_RELEASE_TAG = "pion_release-v0.2.4"
PION_RELEASE_REV = "38b1eb86434cb41dc2f3af2555c478a91aa7bd04"
UPDATER_CLI_TAG = "updater_cli-v0.1.2"
UPDATER_CLI_REV = "e8b9047922612c0c54230e4eae5abbcca76b3377"
DEFAULT_UPDATE_BASE_URL = "https://cue-release.afk.surf/agent-vmm"
DEFAULT_JOB_BUDGET_SEC = 180
DELTA_PUBLISH_RESERVE_SEC = 50
MIN_DELTA_DEADLINE_SEC = 10
DESKTOP_DELTA_DEADLINE_CAP_SEC = 60
DELTA_ARCHIVE_LIMIT_BYTES = 128 * 1024 * 1024  # 128 MiB limit enforced by pion_release mac-zip delta

TARGETS = {
    "macos-arm64": ("macos", "arm64", "agent-vmm-macos-arm64"),
}


def validate_pubkey(value, label="PION_RELEASE_PUBKEY"):
    trimmed = (value or "").strip()
    if not trimmed:
        return ""
    try:
        raw = base64.b64decode(trimmed, validate=True)
    except Exception as error:
        raise ValueError(f"invalid base64 {label}") from error
    if len(raw) != 32:
        raise ValueError(f"{label} must decode to 32 bytes")
    if raw == bytes(32):
        raise ValueError(f"all-zero placeholder {label} is forbidden")
    return trimmed


def https_origin(value):
    if not re.fullmatch(r"https://[a-z0-9.-]+(?::[0-9]+)?", value):
        raise ValueError("expected a bare HTTPS origin")
    url = urlsplit(value)
    host = url.hostname or ""
    if (
        len(host) > 253
        or any(not 1 <= len(label) <= 63 or label[0] == "-" or label[-1] == "-" for label in host.split("."))
        or url.port == 0
    ):
        raise ValueError("invalid HTTPS origin host or port")
    return url


def validate_safe_prefix(trimmed, label):
    if not trimmed or len(trimmed) > 256:
        raise ValueError(f"invalid {label}")
    for part in trimmed.split("/"):
        if part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", part):
            raise ValueError(f"invalid {label}")
    return trimmed


def https_base_url(value):
    if not isinstance(value, str) or not value.startswith("https://"):
        raise ValueError("expected an HTTPS base URL")
    origin_text, slash, raw_path = value[8:].partition("/")
    https_origin("https://" + origin_text)
    if not slash or raw_path == "":
        return f"https://{origin_text}"
    trimmed = raw_path[:-1] if raw_path.endswith("/") else raw_path
    return f"https://{origin_text}/{validate_safe_prefix(trimmed, 'HTTPS base URL path')}"


def normalize_r2_prefix(value):
    if not isinstance(value, str):
        raise ValueError("invalid R2 prefix")
    if value == "":
        return ""
    if "//" in value:
        raise ValueError("invalid R2 prefix")
    trimmed = value.strip("/")
    return validate_safe_prefix(trimmed, "R2 prefix") if trimmed else ""


def build_release_config(env, channel, target):
    if target not in TARGETS:
        raise ValueError(f"unsupported target: {target}")
    if channel not in ("nightly", "stable"):
        raise ValueError(f"unsupported channel: {channel}")
    endpoint = (env.get("AGENT_VMM_R2_ENDPOINT") or "").rstrip("/")
    https_origin(endpoint)
    bucket = (env.get("AGENT_VMM_R2_BUCKET") or "").strip()
    base_url = https_base_url(env.get("AGENT_VMM_UPDATE_BASE_URL") or DEFAULT_UPDATE_BASE_URL)
    if not bucket:
        raise ValueError("missing AGENT_VMM_R2_BUCKET")
    base_prefix = normalize_r2_prefix(env.get("AGENT_VMM_R2_PREFIX") or "agent-vmm")
    prefix = f"{base_prefix}/{channel}" if base_prefix else channel
    _, _, kind = TARGETS[target]
    return {
        "backend": "s3",
        "endpoint": endpoint,
        "region": "auto",
        "bucket": bucket,
        "prefix": prefix,
        "public_base": f"{base_url}/{channel}",
        "kind": kind,
        "channel": channel,
    }


def build_metadata(version, build, archive_name):
    clean_version = version[1:] if version.startswith("v") else version
    if not re.fullmatch(r"[0-9][a-zA-Z0-9.-]{0,63}", clean_version) or ".." in clean_version:
        raise ValueError("invalid version")
    if not isinstance(build, int) or build <= 0 or build > 2_100_000_000:
        raise ValueError("invalid build number")
    if not archive_name or "/" in archive_name or "\\" in archive_name or ".." in archive_name:
        raise ValueError("invalid archive basename")
    return {
        "version": clean_version,
        "build": build,
        "file": archive_name,
    }


def configured_pubkey(env):
    """Return validated pubkey if both Ed25519 seed and pubkey are set, '' if neither, raise on partial."""
    seed = (env.get("PION_RELEASE_ED25519_SEED") or "").strip()
    pubkey = (env.get("PION_RELEASE_PUBKEY") or "").strip()
    if not seed and not pubkey:
        return ""
    if not seed or not pubkey:
        raise ValueError(
            "partial Ed25519 update configuration: both PION_RELEASE_PUBKEY and PION_RELEASE_ED25519_SEED must be set"
        )
    return validate_pubkey(pubkey)


def r2_credentials(env):
    access_key = (env.get("AGENT_VMM_R2_ACCESS_KEY_ID") or "").strip()
    secret_key = (env.get("AGENT_VMM_R2_SECRET_ACCESS_KEY") or "").strip()
    if bool(access_key) != bool(secret_key):
        raise ValueError("partial R2 credential configuration")
    return access_key, secret_key


def release_configured(env, build_meta_path):
    pubkey = configured_pubkey(env)
    if not pubkey:
        return False
    meta = json.loads(build_meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("invalid updater build metadata object")
    if meta.get("updater_ed25519_public_key") != pubkey:
        raise ValueError("embedded Ed25519 public key in build artifact does not match PION_RELEASE_PUBKEY")
    access_key, _ = r2_credentials(env)
    return bool(access_key)


def default_commit(root):
    if (root / ".git").exists():
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=8", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            short = result.stdout.strip().lower()
            if re.fullmatch(r"[0-9a-f]{7,40}", short):
                return short[:8]
    return "dev"


def build_number(root):
    shallow = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "--is-shallow-repository"],
        text=True,
    ).strip()
    if shallow != "false":
        raise ValueError("full Git history is required to calculate the Agent VMM build number")
    count = subprocess.check_output(["git", "-C", str(root), "rev-list", "--count", "HEAD"], text=True)
    build = 30_000_000 + int(count)
    if build > 2_100_000_000:
        raise ValueError("Agent VMM build number exceeds 32-bit signed limit")
    return build


def build_info_parts(env, root=ROOT):
    build = env.get("AGENT_VMM_BUILD_NUMBER") or "0"
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", build) or int(build) > 2_100_000_000:
        raise ValueError("invalid AGENT_VMM_BUILD_NUMBER")
    raw_version = env.get("AGENT_VMM_VERSION") or (f"0.1.{build}" if build != "0" else "0.1.0-dev")
    version = raw_version[1:] if raw_version.startswith("v") else raw_version
    if not re.fullmatch(r"[0-9][a-zA-Z0-9.-]{0,63}", version):
        raise ValueError("invalid AGENT_VMM_VERSION")
    raw_commit = env.get("AGENT_VMM_BUILD_COMMIT") or env.get("GITHUB_SHA") or default_commit(root)
    commit = raw_commit.strip().lower()
    if commit != "dev":
        if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise ValueError("invalid AGENT_VMM_BUILD_COMMIT")
        commit = commit[:8]
    channel = env.get("AGENT_VMM_UPDATE_CHANNEL") or "nightly"
    if channel not in ("stable", "nightly"):
        raise ValueError("invalid AGENT_VMM_UPDATE_CHANNEL")
    ed25519_key = validate_pubkey(env.get("PION_RELEASE_PUBKEY", ""))
    ed25519_next_key = validate_pubkey(env.get("PION_RELEASE_NEXT_PUBKEY", ""), label="PION_RELEASE_NEXT_PUBKEY")
    url = https_base_url(env.get("AGENT_VMM_UPDATE_BASE_URL") or DEFAULT_UPDATE_BASE_URL)
    src = (
        '/// Build and update-channel metadata stamped by `scripts/publish-pion-release.py package-build`.\n'
        '/// Local development defaults live here; release packaging temporarily stamps production values.\n\n'
        f'pub let BUILD_VERSION : String = "{version}"\n\n'
        f'pub let BUILD_NUMBER : Int64 = {build}L\n\n'
        f'pub let BUILD_COMMIT : String = "{commit}"\n\n'
        f'pub let BUILD_CHANNEL : String = "{channel}"\n\n'
        f'pub let UPDATE_BASE_URL : String = "{url}"\n\n'
        f'pub let UPDATER_ED25519_PUBLIC_KEY : String = "{ed25519_key}"\n\n'
        f'pub let UPDATER_ED25519_NEXT_PUBLIC_KEY : String = "{ed25519_next_key}"\n'
    )
    meta = {
        "build": int(build),
        "version": version,
        "commit": commit,
        "channel": channel,
        "updater_ed25519_public_key": ed25519_key,
        "updater_ed25519_next_public_key": ed25519_next_key,
    }
    return src, meta


@contextmanager
def staged_source(path, content):
    original = path.read_bytes()
    try:
        path.write_bytes(content)
        yield
    finally:
        path.write_bytes(original)


def package_build(root, env, command, meta_out=None):
    if not command:
        raise ValueError("missing compiler command")
    target = root / "pion/packages/vmm_gui/src/build_info.pion"
    src, meta = build_info_parts(env, root)
    with staged_source(target, src.encode("utf-8")):
        rc = subprocess.run(command, check=False).returncode
    if rc == 0 and meta_out is not None:
        out_path = Path(meta_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return rc


def fetch_feed_status(url):
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "agent-vmm-release/1"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def ensure_pionc(env):
    exe = "pionc.exe" if os.name == "nt" else "pionc"
    if env.get("PIONC") and Path(env["PIONC"]).is_file():
        return Path(env["PIONC"])
    if env.get("PION_TOOLCHAIN"):
        cand = Path(env["PION_TOOLCHAIN"]) / "bin" / exe
        if cand.is_file():
            return cand
    found = shutil.which(exe)
    if found:
        return Path(found)
    raise RuntimeError("pionc not found (set PION_TOOLCHAIN or PIONC)")


def _clean_pion_build_env(env, pionc):
    tc_dir = pionc.parent
    build_env = {
        k: v
        for k, v in env.items()
        if k not in ("PION_RELEASE_ED25519_SEED", "AGENT_VMM_R2_ACCESS_KEY_ID", "AGENT_VMM_R2_SECRET_ACCESS_KEY")
    }
    build_env["PIONC"] = str(pionc)
    if (tc_dir / "qbe").is_file() and "PION_QBE" not in build_env:
        build_env["PION_QBE"] = str(tc_dir / "qbe")
    if (tc_dir.parent / "lib/libpionrt.a").is_file() and "PION_RT_LIB" not in build_env:
        build_env["PION_RT_LIB"] = str(tc_dir.parent / "lib/libpionrt.a")
    elif (tc_dir / "libpionrt.a").is_file() and "PION_RT_LIB" not in build_env:
        build_env["PION_RT_LIB"] = str(tc_dir / "libpionrt.a")
    return build_env


def compile_pion_native_package(out_path, env, tag, subdir, expected_rev=None):
    pionc = ensure_pionc(env)
    build_env = _clean_pion_build_env(env, pionc)
    out_file = Path(out_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="agent-vmm-pion-native-") as temp_dir:
        repo_dir = Path(temp_dir) / "pion-native"
        subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", tag, PION_NATIVE_REPO, str(repo_dir)],
            env=build_env,
            check=True,
        )
        if expected_rev is not None:
            actual_rev = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
            if actual_rev != expected_rev:
                raise ValueError(f"tag {tag} resolved to {actual_rev}, expected {expected_rev}")
        subprocess.run(
            [str(pionc), "build", "-o", str(out_file), str(repo_dir / subdir)],
            env=build_env,
            check=True,
        )
    return out_file


def compile_pion_release_binary(out_path, env):
    return compile_pion_native_package(
        out_path, env, PION_RELEASE_TAG, "packages/pion_release", expected_rev=PION_RELEASE_REV
    )


def compile_updater_helper_binary(out_path, env):
    return compile_pion_native_package(
        out_path, env, UPDATER_CLI_TAG, "packages/updater_cli", expected_rev=UPDATER_CLI_REV
    )


def resolve_pion_release_binary(temp_dir, env):
    explicit = (env.get("PION_RELEASE_BIN") or "").strip()
    if explicit:
        bin_path = Path(explicit).resolve()
        if not bin_path.is_file():
            raise ValueError(f"PION_RELEASE_BIN not found: {bin_path}")
        return bin_path
    out_bin = Path(temp_dir) / "pion-release"
    return compile_pion_release_binary(out_bin, env)


def compute_delta_deadline_sec(env, cap_sec, now=None):
    raw_start = (env.get("JOB_START_EPOCH") or "").strip()
    if not raw_start:
        return cap_sec
    if not re.fullmatch(r"[1-9][0-9]*", raw_start):
        print(
            f"::warning::Ignoring invalid JOB_START_EPOCH={raw_start!r}; using default delta deadline {cap_sec}s.",
            file=sys.stderr,
        )
        return cap_sec
    start_epoch = int(raw_start)

    budget_sec = DEFAULT_JOB_BUDGET_SEC
    raw_budget = (env.get("JOB_BUDGET_SEC") or "").strip()
    if raw_budget:
        if re.fullmatch(r"[1-9][0-9]*", raw_budget):
            budget_sec = int(raw_budget)
        else:
            print(
                f"::warning::Ignoring invalid JOB_BUDGET_SEC={raw_budget!r}; using default {DEFAULT_JOB_BUDGET_SEC}s.",
                file=sys.stderr,
            )

    current_time = time.time() if now is None else now()
    elapsed = max(0, int(current_time - start_epoch))
    remaining = budget_sec - elapsed - DELTA_PUBLISH_RESERVE_SEC
    deadline = min(cap_sec, remaining)
    if deadline < MIN_DELTA_DEADLINE_SEC:
        print(
            f"::warning::Skipping SFDELTA1 delta generation: only {remaining}s delta budget remains.",
            file=sys.stderr,
        )
        return None
    return deadline


def publish(args, env, fetch_status=None, runner=None, now=None):
    pubkey = configured_pubkey(env)
    if not pubkey:
        print(
            "::notice::Unified pion_release publication skipped "
            "(PION_RELEASE_ED25519_SEED and PION_RELEASE_PUBKEY are not configured)."
        )
        return 0
    access_key, secret_key = r2_credentials(env)
    if not access_key:
        print("::notice::Unified pion_release publication skipped (AGENT_VMM_R2 credentials not configured).")
        return 0
    raw_prev_pubkey = getattr(args, "prev_pubkey", None)
    if raw_prev_pubkey is None:
        raw_prev_pubkey = env.get("PION_RELEASE_PREV_PUBKEY", "")
    prev_pubkey = validate_pubkey(raw_prev_pubkey, label="PION_RELEASE_PREV_PUBKEY")
    if prev_pubkey and base64.b64decode(prev_pubkey) == base64.b64decode(pubkey):
        raise ValueError("PION_RELEASE_PREV_PUBKEY must differ from PION_RELEASE_PUBKEY")
    archive = Path(args.archive).resolve()
    if not archive.is_file():
        raise ValueError(f"archive not found: {archive}")
    cfg = build_release_config(env, args.channel, args.target)
    meta = build_metadata(args.version, args.build, archive.name)
    os_name, arch_name, _ = TARGETS[args.target]
    feed_url = f"{cfg['public_base']}/latest-{os_name}-{arch_name}.json"
    status = (fetch_status or fetch_feed_status)(feed_url)
    if status not in (200, 404):
        raise ValueError(f"remote feed probe failed for {feed_url} (HTTP {status})")

    archive_size = archive.stat().st_size
    with tempfile.TemporaryDirectory(prefix="agent-vmm-pion-release-") as temp_dir:
        cfg_path = Path(temp_dir) / "release.json"
        meta_path = Path(temp_dir) / "build.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        binary = resolve_pion_release_binary(temp_dir, env)
        run_env = dict(env)
        run_env["AWS_ACCESS_KEY_ID"] = access_key
        run_env["AWS_SECRET_ACCESS_KEY"] = secret_key
        cmd = [
            str(binary),
            "publish",
            str(cfg_path),
            os_name,
            arch_name,
            str(meta_path),
            "--archive",
            str(archive),
            "--expected-pubkey",
            pubkey,
        ]
        if status == 404:
            cmd.append("--initial")
        elif prev_pubkey:
            cmd.extend(["--prev-pubkey", prev_pubkey])
        if os_name == "macos":
            if archive_size < DELTA_ARCHIVE_LIMIT_BYTES:
                delta_deadline = compute_delta_deadline_sec(env, DESKTOP_DELTA_DEADLINE_CAP_SEC, now=now)
                if delta_deadline is not None:
                    cmd.extend(["--delta-mode", "mac-zip", "--delta-deadline-sec", str(delta_deadline)])
            else:
                print(
                    f"::notice::Skipping mac-zip delta generation because archive size "
                    f"({archive_size} bytes) meets or exceeds pion_release 128 MiB delta limit; "
                    f"publishing full signed archive.",
                    file=sys.stderr,
                )
        if runner is None:
            subprocess.run(cmd, env=run_env, check=True)
        else:
            runner(cmd, run_env)
    return 0


def main(argv=None, env=None, fetch_status=None, runner=None, now=None):
    env = os.environ if env is None else env
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw_argv == ["build-number"]:
            print(build_number(ROOT))
            return 0
        if raw_argv[:1] == ["package-build"]:
            parser = argparse.ArgumentParser(description="Stamp build metadata for packaging.")
            parser.add_argument("--meta-out", type=Path)
            parser.add_argument("compiler", nargs=argparse.REMAINDER)
            args = parser.parse_args(raw_argv[1:])
            command = args.compiler[1:] if args.compiler[:1] == ["--"] else args.compiler
            return package_build(ROOT, env, command, meta_out=args.meta_out)
        if raw_argv[:1] == ["configured"]:
            parser = argparse.ArgumentParser(description="Check the embedded key and release configuration.")
            parser.add_argument("--build-meta", type=Path, required=True)
            args = parser.parse_args(raw_argv[1:])
            print("true" if release_configured(env, args.build_meta) else "false")
            return 0
        if raw_argv[:1] == ["build-bin"]:
            bp = argparse.ArgumentParser(description="Prebuild pinned pion_release binary.")
            bp.add_argument("--out", type=Path, required=True)
            bargs = bp.parse_args(raw_argv[1:])
            compile_pion_release_binary(bargs.out, env)
            return 0
        if raw_argv[:1] == ["build-updater-helper"]:
            up = argparse.ArgumentParser(description="Prebuild pinned updater_cli helper binary.")
            up.add_argument("--out", type=Path, required=True)
            uargs = up.parse_args(raw_argv[1:])
            compile_updater_helper_binary(uargs.out, env)
            return 0

        if raw_argv[:1] == ["publish"]:
            raw_argv = raw_argv[1:]
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--target", choices=tuple(TARGETS.keys()), required=True)
        parser.add_argument("--channel", choices=("nightly", "stable"), required=True)
        parser.add_argument("--version", required=True)
        parser.add_argument("--build", type=int, required=True)
        parser.add_argument("--archive", required=True)
        parser.add_argument("--prev-pubkey", default=None)
        args = parser.parse_args(raw_argv)
        return publish(args, env, fetch_status=fetch_status, runner=runner, now=now)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Release failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
