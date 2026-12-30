#!/usr/bin/env python3
"""Unit tests for scripts/publish-pion-release.py."""

import base64
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SCRIPT_PATH = Path(__file__).resolve().parent / "publish-pion-release.py"
SPEC = importlib.util.spec_from_file_location("publish_pion_release", SCRIPT_PATH)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MOD)

VALID_PUBKEY = base64.b64encode(bytes(range(1, 33))).decode("ascii")
VALID_NEXT_PUBKEY = base64.b64encode(bytes(range(33, 65))).decode("ascii")


class PublishPionReleaseTests(unittest.TestCase):
    def test_build_release_config(self):
        cfg = MOD.build_release_config(
            {
                "AGENT_VMM_R2_ENDPOINT": "https://0367b0648b476f564267fd6f4c2d515e.r2.cloudflarestorage.com/",
                "AGENT_VMM_R2_BUCKET": "cue-release",
                "AGENT_VMM_R2_PREFIX": "agent-vmm",
                "AGENT_VMM_UPDATE_BASE_URL": "https://cue-release.afk.surf/agent-vmm/",
            },
            "nightly",
            "macos-arm64",
        )
        self.assertEqual(cfg["bucket"], "cue-release")
        self.assertEqual(cfg["prefix"], "agent-vmm/nightly")
        self.assertEqual(cfg["public_base"], "https://cue-release.afk.surf/agent-vmm/nightly")
        self.assertEqual(cfg["kind"], "agent-vmm-macos-arm64")

    def test_build_info_stamping_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "pion/packages/vmm_gui/src/build_info.pion"
            target.parent.mkdir(parents=True)
            original = 'pub let BUILD_VERSION : String = "0.1.0-dev"\n'
            target.write_text(original, encoding="utf-8")
            meta_out = root / "out/updater-build-meta.json"
            observed = root / "observed.txt"

            env = {
                "AGENT_VMM_VERSION": "v0.2.0",
                "AGENT_VMM_BUILD_NUMBER": "30000042",
                "AGENT_VMM_BUILD_COMMIT": "abcdef123456",
                "AGENT_VMM_UPDATE_CHANNEL": "stable",
                "AGENT_VMM_UPDATE_BASE_URL": "https://cue-release.afk.surf/agent-vmm",
                "PION_RELEASE_PUBKEY": VALID_PUBKEY,
                "PION_RELEASE_NEXT_PUBKEY": VALID_NEXT_PUBKEY,
            }
            rc = MOD.package_build(
                root,
                env,
                ["/bin/cp", str(target), str(observed)],
                meta_out=meta_out,
            )
            self.assertEqual(rc, 0)
            # File restored cleanly after build
            self.assertEqual(target.read_text(encoding="utf-8"), original)
            stamped = observed.read_text(encoding="utf-8")
            self.assertIn('pub let BUILD_VERSION : String = "0.2.0"', stamped)
            self.assertIn("pub let BUILD_NUMBER : Int64 = 30000042L", stamped)
            self.assertIn('pub let BUILD_CHANNEL : String = "stable"', stamped)
            self.assertIn(f'pub let UPDATER_ED25519_PUBLIC_KEY : String = "{VALID_PUBKEY}"', stamped)
            meta = json.loads(meta_out.read_text(encoding="utf-8"))
            self.assertEqual(meta["build"], 30000042)
            self.assertEqual(meta["updater_ed25519_public_key"], VALID_PUBKEY)

    def test_release_configured_checks_embedded_pubkey_and_r2(self):
        with tempfile.TemporaryDirectory() as tmp:
            meta_path = Path(tmp) / "meta.json"
            meta_path.write_text(
                json.dumps({"updater_ed25519_public_key": VALID_PUBKEY}),
                encoding="utf-8",
            )
            # Unconfigured returns False cleanly
            self.assertFalse(MOD.release_configured({}, meta_path))
            # Matching pubkey + R2 returns True
            self.assertTrue(
                MOD.release_configured(
                    {
                        "PION_RELEASE_ED25519_SEED": "seed",
                        "PION_RELEASE_PUBKEY": VALID_PUBKEY,
                        "AGENT_VMM_R2_ACCESS_KEY_ID": "ak",
                        "AGENT_VMM_R2_SECRET_ACCESS_KEY": "sk",
                    },
                    meta_path,
                )
            )
            # Mismatched embedded pubkey raises
            with self.assertRaises(ValueError):
                MOD.release_configured(
                    {
                        "PION_RELEASE_ED25519_SEED": "seed",
                        "PION_RELEASE_PUBKEY": VALID_NEXT_PUBKEY,
                        "AGENT_VMM_R2_ACCESS_KEY_ID": "ak",
                        "AGENT_VMM_R2_SECRET_ACCESS_KEY": "sk",
                    },
                    meta_path,
                )

    def test_publish_delta_enabled_under_128mib_and_skipped_at_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "pion-release"
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            small_zip = Path(tmp) / "Agent-VMM-macos-arm64.app.zip"
            small_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

            env = {
                "PION_RELEASE_BIN": str(fake_bin),
                "PION_RELEASE_ED25519_SEED": "seed",
                "PION_RELEASE_PUBKEY": VALID_PUBKEY,
                "AGENT_VMM_R2_ACCESS_KEY_ID": "ak",
                "AGENT_VMM_R2_SECRET_ACCESS_KEY": "sk",
                "AGENT_VMM_R2_ENDPOINT": "https://0367b0648b476f564267fd6f4c2d515e.r2.cloudflarestorage.com",
                "AGENT_VMM_R2_BUCKET": "cue-release",
                "AGENT_VMM_R2_PREFIX": "agent-vmm",
                "AGENT_VMM_UPDATE_BASE_URL": "https://cue-release.afk.surf/agent-vmm",
            }
            captured = []
            rc = MOD.main(
                [
                    "publish",
                    "--target", "macos-arm64",
                    "--channel", "nightly",
                    "--version", "v0.1.30000042",
                    "--build", "30000042",
                    "--archive", str(small_zip),
                ],
                env=env,
                fetch_status=lambda _url: 404,
                runner=lambda cmd, _env: captured.append(cmd),
            )
            self.assertEqual(rc, 0)
            self.assertIn("--initial", captured[0])
            self.assertIn("--delta-mode", captured[0])
            self.assertIn("mac-zip", captured[0])

            # Simulate archive >= 128 MiB by lowering the threshold temporarily
            old_limit = MOD.DELTA_ARCHIVE_LIMIT_BYTES
            try:
                MOD.DELTA_ARCHIVE_LIMIT_BYTES = 10
                captured.clear()
                rc2 = MOD.main(
                    [
                        "publish",
                        "--target", "macos-arm64",
                        "--channel", "stable",
                        "--version", "v0.2.0",
                        "--build", "30000043",
                        "--archive", str(small_zip),
                    ],
                    env=env,
                    fetch_status=lambda _url: 200,
                    runner=lambda cmd, _env: captured.append(cmd),
                )
                self.assertEqual(rc2, 0)
                self.assertNotIn("--initial", captured[0])
                self.assertNotIn("--delta-mode", captured[0])
            finally:
                MOD.DELTA_ARCHIVE_LIMIT_BYTES = old_limit


if __name__ == "__main__":
    unittest.main()
