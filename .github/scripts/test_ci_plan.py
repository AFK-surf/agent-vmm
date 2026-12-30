#!/usr/bin/env python3
"""Unit tests for ci_plan.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_plan  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "author@example.com",
        "GIT_COMMITTER_NAME": "Test Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.com",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout.strip()


def _write(repo: Path, rel: str, content: str = "x\n") -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _make_base_repo(root: Path) -> str:
    _git(root, "init", "-b", "main")
    _write(root, "Cargo.toml", "[workspace]\n")
    _write(root, "Cargo.lock", "version = 4\n")
    _write(root, ".cargo/config.toml", "[alias]\n")
    _write(root, "build/guest/Dockerfile", "FROM scratch\n")
    _write(root, "build/guest/build.sh", "#!/bin/sh\n")
    _write(root, "README.md", "# test\n")
    _write(root, "pion/pion.toml", "[workspace]\n")
    _write(root, "crates/vmm-core/src/lib.rs", "pub fn ok() {}\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return _git(root, "rev-parse", "HEAD")


class PathClassificationTest(unittest.TestCase):
    def test_pure_pion_only_runs_pion(self) -> None:
        self.assertEqual(ci_plan.classify_path("pion/packages/vmm_gui/src/app.pion"), {"pion"})
        self.assertEqual(ci_plan.classify_path("pion/tests/dev_cli_mcp_test.py"), {"pion"})
        self.assertEqual(ci_plan.classify_path("pion/apps/vmm_gui_app/pion.lock"), {"pion"})

    def test_pure_rust_and_dom0d(self) -> None:
        self.assertEqual(
            ci_plan.classify_path("crates/vmm-core/src/lib.rs"),
            {"rust", "macos", "guest"},
        )
        self.assertEqual(
            ci_plan.classify_path("crates/vmm-data/Cargo.toml"),
            {"rust", "macos", "guest"},
        )
        self.assertEqual(
            ci_plan.classify_path("bins/vmm-guest-init/src/main.rs"),
            {"rust", "macos", "guest"},
        )
        self.assertEqual(
            ci_plan.classify_path("bins/l4h-dom0d/src/linux.rs"),
            {"rust", "guest"},
        )

    def test_pure_docs_and_metadata_skip_all(self) -> None:
        for path in (
            "README.md",
            "docs/design/overview.md",
            "docs/protocols/pion-vmm-host.md",
            ".codex/skills/ste-writing/SKILL.md",
            "spec/tla/ControllerAllocationLifecycle.tla",
            "tools/tla/run.sh",
            ".github/dependabot.yml",
        ):
            self.assertEqual(ci_plan.classify_path(path), set(), path)

    def test_generated_api_docs_only_runs_rust(self) -> None:
        self.assertEqual(ci_plan.classify_path("docs/reference/api/host-v1-runtime.md"), {"rust"})

    def test_api_and_buf_yaml(self) -> None:
        self.assertEqual(
            ci_plan.classify_path("api/host/v1/runtime.proto"),
            {"protocol", "rust", "macos", "guest"},
        )
        self.assertEqual(ci_plan.classify_path("buf.yaml"), {"protocol", "rust"})

    def test_dependabot_workflow_prs(self) -> None:
        self.assertEqual(
            ci_plan.classify_path(".github/workflows/extended-ci.yml"),
            {"protocol", "guest"},
        )
        self.assertEqual(
            ci_plan.classify_path(".github/workflows/lifecycle-models.yml"),
            {"protocol"},
        )
        self.assertEqual(
            ci_plan.classify_path(".github/workflows/release.yml"),
            {"protocol"},
        )
        self.assertEqual(
            ci_plan.classify_path(".dockerignore"),
            {"guest"},
        )
        self.assertEqual(
            ci_plan.classify_path(".github/workflows/ci.yml"),
            set(ci_plan.CI_SCOPES),
        )
        self.assertEqual(
            ci_plan.classify_path(".github/actionlint.yaml"),
            {"protocol"},
        )

    def test_license_and_notice_trigger_packaging(self) -> None:
        self.assertEqual(ci_plan.classify_path("LICENSE"), {"macos", "guest"})
        self.assertEqual(ci_plan.classify_path("NOTICE"), {"macos", "guest"})

    def test_build_paths(self) -> None:
        self.assertEqual(ci_plan.classify_path("build/host/sbom.sh"), {"guest"})
        self.assertEqual(ci_plan.classify_path("build/host/package.sh"), {"macos"})
        self.assertEqual(ci_plan.classify_path("build/guest/Dockerfile"), {"guest"})
        self.assertEqual(ci_plan.classify_path("build/host-linux/package.sh"), {"guest"})
        self.assertEqual(ci_plan.classify_path("build/protoc.sh"), {"rust", "macos", "guest"})
        self.assertEqual(ci_plan.classify_path("build/check-generated.sh"), {"rust"})

    def test_fail_closed_unknown_and_shared_paths(self) -> None:
        for path in (
            "scripts/macos-fast-verify.sh",
            ".github/scripts/ci_plan.py",
            ".github/new-config.yml",
            "new-top-level/file.txt",
            "../escape",
            "",
            "/etc/passwd",
        ):
            self.assertEqual(ci_plan.classify_path(path), set(ci_plan.ALL_SCOPES), path)


class GitAndReusePlanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.base_sha = _make_base_repo(self.repo)
        self.now = datetime(2026, 12, 30, 15, 0, 0, tzinfo=timezone.utc)
        self.keys = ci_plan.compute_cache_keys(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _fresh_cache_map(self, age_hours: int = 2) -> dict[str, list[dict[str, str]]]:
        ts = (self.now - timedelta(hours=age_hours)).isoformat().replace("+00:00", "Z")
        return {
            self.keys.pion_key: [
                {"key": self.keys.pion_key, "ref": "refs/heads/main", "last_accessed_at": ts}
            ],
            self.keys.reg_key("linux-x64"): [
                {"key": self.keys.reg_key("linux-x64"), "ref": "refs/heads/main", "last_accessed_at": ts}
            ],
            self.keys.target_key("linux-x64"): [
                {
                    "key": self.keys.target_key("linux-x64"),
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
            self.keys.reg_key("macos-arm64"): [
                {"key": self.keys.reg_key("macos-arm64"), "ref": "refs/heads/main", "last_accessed_at": ts}
            ],
            self.keys.target_key("macos-arm64"): [
                {
                    "key": self.keys.target_key("macos-arm64"),
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
            self.keys.guest_key(): [
                {
                    "key": self.keys.guest_key(),
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
            self.keys.reg_key("linux-arm64"): [
                {"key": self.keys.reg_key("linux-arm64"), "ref": "refs/heads/main", "last_accessed_at": ts}
            ],
            self.keys.target_key("linux-arm64"): [
                {
                    "key": self.keys.target_key("linux-arm64"),
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
        }

    def _make_api(
        self,
        *,
        merge_sha: str,
        pr_head_sha: str,
        pr_tree_sha: str,
        head_repo: str = "AFK-surf/agent-vmm",
        check_conclusions: dict[str, str] | None = None,
        caches: dict[str, list[dict[str, str]]] | None = None,
        app_slug: str = "github-actions",
        merged_at: str | None = "2026-12-30T14:55:00Z",
    ):
        conclusions = check_conclusions or {}
        cache_map = caches if caches is not None else self._fresh_cache_map()

        def api_get(endpoint: str):
            parsed = urlparse(endpoint)
            path = parsed.path
            qs = parse_qs(parsed.query)
            if path.endswith(f"/commits/{merge_sha}/pulls"):
                return [
                    {
                        "number": 42,
                        "merged_at": merged_at,
                        "merge_commit_sha": merge_sha,
                        "base": {"ref": "main", "repo": {"full_name": "AFK-surf/agent-vmm"}},
                        "head": {"sha": pr_head_sha, "repo": {"full_name": head_repo} if head_repo else None},
                    }
                ]
            if path.endswith(f"/commits/{pr_head_sha}"):
                return {"commit": {"tree": {"sha": pr_tree_sha}}}
            if path.endswith(f"/commits/{pr_head_sha}/check-runs"):
                runs = []
                for idx, (name, conclusion) in enumerate(conclusions.items(), 1):
                    runs.append(
                        {
                            "id": idx,
                            "name": name,
                            "status": "completed",
                            "conclusion": conclusion,
                            "completed_at": "2026-12-30T14:54:00Z",
                            "started_at": "2026-12-30T14:50:00Z",
                            "app": {"slug": app_slug},
                        }
                    )
                return {"total_count": len(runs), "check_runs": runs}
            if path.endswith("/actions/caches"):
                key = qs.get("key", [""])[0]
                return {"actions_caches": cache_map.get(key, [])}
            raise AssertionError(f"unexpected endpoint: {endpoint}")

        return api_get

    def test_pr_pure_pion_skips_rust_protocol_macos_and_guest(self) -> None:
        _write(self.repo, "pion/packages/vmm_dev/src/cli.pion", "fn main() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): tweak cli")
        head_sha = _git(self.repo, "rev-parse", "HEAD")

        ci_plan_res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="pull_request",
            ref="refs/pull/1/merge",
            base_sha=self.base_sha,
            head_sha=head_sha,
        )
        self.assertEqual(
            ci_plan_res["run"],
            {"protocol": False, "rust": False, "pion": True, "macos": False},
        )

        ext_plan_res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="extended-ci",
            event_name="pull_request",
            ref="refs/pull/1/merge",
            base_sha=self.base_sha,
            head_sha=head_sha,
        )
        self.assertEqual(ext_plan_res["run"], {"guest": False})

    def test_pr_pure_docs_skips_all_jobs(self) -> None:
        _write(self.repo, "docs/quickstart.md", "updated\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: update quickstart")
        head_sha = _git(self.repo, "rev-parse", "HEAD")

        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="pull_request",
            ref="refs/pull/2/merge",
            base_sha=self.base_sha,
            head_sha=head_sha,
        )
        self.assertEqual(
            res["run"],
            {"protocol": False, "rust": False, "pion": False, "macos": False},
        )

    def test_push_main_reuses_same_tree_when_checks_green_and_cache_warm(self) -> None:
        _write(self.repo, "pion/packages/vmm_host/src/host.pion", "fn ok() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): host (#42)")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")

        api = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="a" * 40,
            pr_tree_sha=tree_sha,
            check_conclusions={ci_plan.CHECK_RUN_NAMES["pion"]: "success"},
        )
        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api,
            now=self.now,
        )
        self.assertTrue(res["reused"]["pion"])
        self.assertEqual(
            res["run"],
            {"protocol": False, "rust": False, "pion": False, "macos": False},
        )

    def test_push_main_refuses_reuse_when_main_cache_cold_or_stale(self) -> None:
        _write(self.repo, "crates/vmm-core/src/lib.rs", "pub fn ok() -> bool { true }\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "fix(core): return bool (#42)")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")

        stale_caches = self._fresh_cache_map(age_hours=24 * 6)
        api_stale = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="b" * 40,
            pr_tree_sha=tree_sha,
            check_conclusions={
                ci_plan.CHECK_RUN_NAMES["rust"]: "success",
                ci_plan.CHECK_RUN_NAMES["macos"]: "success",
            },
            caches=stale_caches,
        )
        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api_stale,
            now=self.now,
        )
        self.assertFalse(res["reused"]["rust"])
        self.assertFalse(res["reused"]["macos"])
        self.assertTrue(res["run"]["rust"])
        self.assertTrue(res["run"]["macos"])

        api_cold = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="b" * 40,
            pr_tree_sha=tree_sha,
            check_conclusions={ci_plan.CHECK_RUN_NAMES["guest"]: "success"},
            caches={},
        )
        ext = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="extended-ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api_cold,
            now=self.now,
        )
        self.assertFalse(ext["reused"]["guest"])
        self.assertTrue(ext["run"]["guest"])
        self.assertIn("refreshing cache", ext["reuse_notes"]["guest"])

    def test_push_main_rejects_fork_pr_reuse(self) -> None:
        _write(self.repo, "pion/packages/vmm/src/main.pion", "fn main() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): fork (#42)")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")

        api = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="c" * 40,
            pr_tree_sha=tree_sha,
            head_repo="contributor/agent-vmm",
            check_conclusions={ci_plan.CHECK_RUN_NAMES["pion"]: "success"},
        )
        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api,
            now=self.now,
        )
        self.assertFalse(res["reused"]["pion"])
        self.assertTrue(res["run"]["pion"])

    def test_push_main_rejects_tree_mismatch_and_non_github_actions_check(self) -> None:
        _write(self.repo, "pion/packages/vmm/src/main.pion", "fn main() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): main (#42)")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")

        api_mismatch = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="d" * 40,
            pr_tree_sha="f" * 40,
            check_conclusions={ci_plan.CHECK_RUN_NAMES["pion"]: "success"},
        )
        res_mismatch = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api_mismatch,
            now=self.now,
        )
        self.assertTrue(res_mismatch["run"]["pion"])

        api_spoof = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="d" * 40,
            pr_tree_sha=tree_sha,
            check_conclusions={ci_plan.CHECK_RUN_NAMES["pion"]: "success"},
            app_slug="third-party-ci",
        )
        res_spoof = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api_spoof,
            now=self.now,
        )
        self.assertTrue(res_spoof["run"]["pion"])

    def test_push_main_two_parent_merge_commit(self) -> None:
        _git(self.repo, "checkout", "-b", "feat/pion")
        _write(self.repo, "pion/packages/vmm/src/main.pion", "fn feature() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): branch")
        _git(self.repo, "checkout", "main")
        _git(self.repo, "merge", "--no-ff", "feat/pion", "-m", "Merge feat/pion")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")

        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            same_tree_reuse=False,
        )
        self.assertEqual(
            res["run"],
            {"protocol": False, "rust": False, "pion": True, "macos": False},
        )

    def test_fail_closed_on_missing_or_zero_base_and_empty_diff(self) -> None:
        res_zero = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=ci_plan.ZERO_SHA,
            head_sha=self.base_sha,
            same_tree_reuse=False,
        )
        self.assertTrue(all(res_zero["run"].values()))

        res_missing = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="pull_request",
            ref="refs/pull/9/merge",
            base_sha="9" * 40,
            head_sha=self.base_sha,
        )
        self.assertTrue(all(res_missing["run"].values()))

        _git(self.repo, "commit", "--allow-empty", "-m", "empty")
        empty_sha = _git(self.repo, "rev-parse", "HEAD")
        res_empty = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=empty_sha,
            same_tree_reuse=False,
        )
        self.assertTrue(all(res_empty["run"].values()))

    def test_fail_closed_on_shallow_missing_base_and_api_error(self) -> None:
        _write(self.repo, "docs/a.md", "doc change\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: a")
        head_sha = _git(self.repo, "rev-parse", "HEAD")

        with tempfile.TemporaryDirectory() as shallow_tmp:
            shallow = Path(shallow_tmp) / "clone"
            subprocess.run(
                ["git", "clone", "--depth=1", f"file://{self.repo}", str(shallow)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            res_shallow = ci_plan.plan_workflow(
                repo_root=shallow,
                workflow="ci",
                event_name="push",
                ref="refs/heads/main",
                base_sha=self.base_sha,
                head_sha=head_sha,
                same_tree_reuse=False,
            )
            self.assertTrue(all(res_shallow["run"].values()))

        def boom(_endpoint: str):
            raise RuntimeError("rate limited")

        _write(self.repo, "pion/packages/vmm/src/main.pion", "fn err() {}\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat(pion): err")
        pion_sha = _git(self.repo, "rev-parse", "HEAD")
        res_err = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=head_sha,
            head_sha=pion_sha,
            repository="AFK-surf/agent-vmm",
            api_get=boom,
        )
        self.assertTrue(res_err["run"]["pion"])

    def test_schedule_and_workflow_dispatch_run_all(self) -> None:
        for event in ("schedule", "workflow_dispatch"):
            res = ci_plan.plan_workflow(
                repo_root=self.repo,
                workflow="extended-ci",
                event_name=event,
                ref="refs/heads/main",
                base_sha="",
                head_sha=self.base_sha,
            )
            self.assertEqual(res["run"], {"guest": True})

    def test_push_main_ignores_legacy_sha_suffixed_cache_key(self) -> None:
        _write(self.repo, "crates/vmm-core/src/lib.rs", "pub fn ok() -> i32 { 1 }\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "fix(core): return i32 (#42)")
        merge_sha = _git(self.repo, "rev-parse", "HEAD")
        tree_sha = _git(self.repo, "rev-parse", "HEAD^{tree}")

        ts = (self.now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        legacy_caches = {
            self.keys.guest_key(): [
                {
                    "key": self.keys.guest_key() + "-deadbeef",
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
            self.keys.reg_key("linux-arm64"): [
                {"key": self.keys.reg_key("linux-arm64"), "ref": "refs/heads/main", "last_accessed_at": ts}
            ],
            self.keys.target_key("linux-arm64"): [
                {
                    "key": self.keys.target_key("linux-arm64") + "-deadbeef",
                    "ref": "refs/heads/main",
                    "last_accessed_at": ts,
                }
            ],
        }
        api = self._make_api(
            merge_sha=merge_sha,
            pr_head_sha="e" * 40,
            pr_tree_sha=tree_sha,
            check_conclusions={ci_plan.CHECK_RUN_NAMES["guest"]: "success"},
            caches=legacy_caches,
        )
        res = ci_plan.plan_workflow(
            repo_root=self.repo,
            workflow="extended-ci",
            event_name="push",
            ref="refs/heads/main",
            base_sha=self.base_sha,
            head_sha=merge_sha,
            repository="AFK-surf/agent-vmm",
            api_get=api,
            now=self.now,
        )
        self.assertFalse(res["reused"]["guest"])
        self.assertTrue(res["run"]["guest"])
        self.assertIn("missing main cache", res["reuse_notes"]["guest"])

    def test_cache_key_changes_when_guest_or_cargo_inputs_change(self) -> None:
        before = ci_plan.compute_cache_keys(self.repo)
        _write(self.repo, "Cargo.lock", "version = 4\n# changed\n")
        after_cargo = ci_plan.compute_cache_keys(self.repo)
        self.assertNotEqual(before.cargo_reg_hash, after_cargo.cargo_reg_hash)
        self.assertNotEqual(before.cargo_target_hash, after_cargo.cargo_target_hash)
        self.assertNotEqual(before.guest_hash, after_cargo.guest_hash)

        _write(self.repo, "build/guest/build.sh", "#!/bin/sh\necho hi\n")
        after_guest = ci_plan.compute_cache_keys(self.repo)
        self.assertNotEqual(after_cargo.guest_hash, after_guest.guest_hash)
        self.assertEqual(after_cargo.cargo_reg_hash, after_guest.cargo_reg_hash)


if __name__ == "__main__":
    unittest.main()
