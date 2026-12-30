#!/usr/bin/env python3
"""Unit tests for prune_caches.py and workflow cache-key hygiene."""

from __future__ import annotations

from pathlib import Path
import io
import json
import re
import sys
import unittest
from unittest import mock
import urllib.error
from urllib.parse import parse_qs, urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
WORKFLOWS_DIR = SCRIPTS_DIR.parent / "workflows"

sys.path.insert(0, str(SCRIPTS_DIR))

import prune_caches  # noqa: E402


def _entry(
    cache_id: int,
    key: str,
    created_at: str,
    *,
    ref: str = "refs/heads/main",
    last_accessed_at: str | None = None,
    size_in_bytes: int = 1000,
) -> dict[str, object]:
    return {
        "id": cache_id,
        "key": key,
        "ref": ref,
        "created_at": created_at,
        "last_accessed_at": last_accessed_at or created_at,
        "size_in_bytes": size_in_bytes,
    }


def _parse_workflow_steps(path: Path) -> list[dict[str, object]]:
    """Minimal stdlib parser returning step metadata for actions/cache and prune steps."""
    lines = path.read_text(encoding="utf-8").splitlines()
    steps: list[dict[str, object]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip(" ")
        if not stripped.startswith("- "):
            i += 1
            continue
        step_indent = len(line) - len(stripped)
        if step_indent < 4:
            i += 1
            continue
        block: list[tuple[int, str]] = [(step_indent + 2, stripped[2:])]
        i += 1
        while i < len(lines):
            nxt = lines[i]
            nxt_stripped = nxt.lstrip(" ")
            if not nxt_stripped or nxt_stripped.startswith("#"):
                i += 1
                continue
            nxt_indent = len(nxt) - len(nxt_stripped)
            if nxt_indent <= step_indent:
                break
            block.append((nxt_indent, nxt_stripped))
            i += 1

        raw = "\n".join(text for _, text in block)
        if "actions/cache/" not in raw and "prune_caches.py" not in raw:
            continue

        uses = ""
        if_expr = ""
        key = ""
        continue_on_error = False
        for _, text in block:
            if text.startswith("uses:"):
                uses = text.split(":", 1)[1].strip()
            elif text.startswith("if:"):
                if_expr = text.split(":", 1)[1].strip()
            elif text.startswith("key:"):
                key = text.split(":", 1)[1].strip()
            elif text.startswith("continue-on-error:"):
                continue_on_error = text.split(":", 1)[1].strip().lower() == "true"

        steps.append(
            {
                "workflow": path.name,
                "uses": uses,
                "if": if_expr,
                "key": key,
                "continue_on_error": continue_on_error,
                "raw": raw,
            }
        )
    return steps


class PruneSelectionTest(unittest.TestCase):
    def test_keep_latest_by_created_at_ignoring_last_accessed_at(self) -> None:
        entries = [
            _entry(
                1,
                "guest-buildkit-arm64-old-sha1",
                "2026-12-30T10:00:00Z",
                last_accessed_at="2026-12-30T16:00:00Z",
            ),
            _entry(
                2,
                "guest-buildkit-arm64-old-sha2",
                "2026-12-30T12:00:00Z",
                last_accessed_at="2026-12-30T15:00:00Z",
            ),
            _entry(
                3,
                "guest-buildkit-arm64-new",
                "2026-12-30T14:00:00Z",
                last_accessed_at="2026-12-30T14:00:00Z",
            ),
        ]
        kept, to_delete = prune_caches.select_prune_candidates(
            entries,
            prefix="guest-buildkit-arm64-",
            keep=1,
        )
        self.assertEqual([e["id"] for e in kept], [3])
        self.assertEqual([e["id"] for e in to_delete], [2, 1])

    def test_keep_key_pins_exact_key_and_counts_toward_keep(self) -> None:
        entries = [
            _entry(10, "cargo-target-linux-x64-1.96.0-hashA", "2026-12-30T10:00:00Z"),
            _entry(11, "cargo-target-linux-x64-1.96.0-hashB", "2026-12-30T11:00:00Z"),
            _entry(12, "cargo-target-linux-x64-1.96.0-hashC", "2026-12-30T12:00:00Z"),
        ]
        kept, to_delete = prune_caches.select_prune_candidates(
            entries,
            prefix="cargo-target-linux-x64-",
            keep=1,
            keep_key="cargo-target-linux-x64-1.96.0-hashA",
        )
        self.assertEqual([e["id"] for e in kept], [10])
        self.assertEqual([e["id"] for e in to_delete], [12, 11])

        kept2, to_delete2 = prune_caches.select_prune_candidates(
            entries,
            prefix="cargo-target-linux-x64-",
            keep=2,
            keep_key="cargo-target-linux-x64-1.96.0-hashA",
        )
        self.assertEqual([e["id"] for e in kept2], [10, 12])
        self.assertEqual([e["id"] for e in to_delete2], [11])

    def test_ignores_non_main_refs_wrong_prefix_case_and_wrong_suffix(self) -> None:
        entries = [
            _entry(1, "pion-toolchain-tag1-linux-x64", "2026-12-30T10:00:00Z"),
            _entry(2, "pion-toolchain-tag2-linux-x64", "2026-12-30T11:00:00Z"),
            _entry(3, "pion-toolchain-tag3-linux-x64", "2026-12-30T12:00:00Z", ref="refs/pull/7/merge"),
            _entry(4, "PION-TOOLCHAIN-tag0-linux-x64", "2026-12-30T09:00:00Z"),
            _entry(5, "pion-toolchain-tag0-darwin-arm64", "2026-12-30T08:00:00Z"),
        ]
        kept, to_delete = prune_caches.select_prune_candidates(
            entries,
            prefix="pion-toolchain-",
            suffix="-linux-x64",
            keep=1,
        )
        self.assertEqual([e["id"] for e in kept], [2])
        self.assertEqual([e["id"] for e in to_delete], [1])

    def test_validation_guards(self) -> None:
        with self.assertRaises(ValueError):
            prune_caches.select_prune_candidates([], prefix="", keep=1)
        with self.assertRaises(ValueError):
            prune_caches.select_prune_candidates([], prefix="guest-", keep=0)
        with self.assertRaises(ValueError):
            prune_caches.select_prune_candidates([], prefix="guest-", keep=1, ref="refs/pull/1/merge")

    def test_prune_ignores_404_and_reports_other_errors(self) -> None:
        entries = [
            _entry(1, "guest-buildkit-arm64-a", "2026-12-30T10:00:00Z"),
            _entry(2, "guest-buildkit-arm64-b", "2026-12-30T11:00:00Z"),
            _entry(3, "guest-buildkit-arm64-c", "2026-12-30T12:00:00Z"),
        ]
        calls: list[int] = []

        def fake_delete(_repo: str, cache_id: int) -> str:
            calls.append(cache_id)
            if cache_id == 2:
                return "not_found"
            if cache_id == 1:
                raise RuntimeError("http 500")
            return "deleted"

        result = prune_caches.prune_prefix(
            repository="AFK-surf/agent-vmm",
            prefix="guest-buildkit-arm64-",
            keep=1,
            list_fn=lambda _r, _p, _ref: entries,
            delete_fn=fake_delete,
        )
        self.assertEqual(calls, [2, 1])
        self.assertEqual([e["id"] for e in result.kept], [3])
        self.assertEqual([e["id"] for e in result.not_found], [2])
        self.assertEqual(result.deleted, [])
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.errors[0][0]["id"], 1)

    def test_prune_dry_run_never_deletes(self) -> None:
        entries = [
            _entry(1, "guest-buildkit-arm64-old", "2026-12-30T10:00:00Z"),
            _entry(2, "guest-buildkit-arm64-new", "2026-12-30T12:00:00Z"),
        ]
        called = False

        def fail_delete(_repo: str, _cache_id: int) -> str:
            nonlocal called
            called = True
            raise AssertionError("delete must not be called in dry-run")

        result = prune_caches.prune_prefix(
            repository="AFK-surf/agent-vmm",
            prefix="guest-buildkit-arm64-",
            keep=1,
            dry_run=True,
            list_fn=lambda _r, _p, _ref: entries,
            delete_fn=fail_delete,
        )
        self.assertFalse(called)
        self.assertEqual([e["id"] for e in result.kept], [2])
        self.assertEqual([e["id"] for e in result.deleted], [1])

    def test_cli_skips_non_main_ref_without_token(self) -> None:
        rc = prune_caches.main(
            [
                "--repository",
                "AFK-surf/agent-vmm",
                "--ref",
                "refs/pull/99/merge",
                "--prefix",
                "guest-buildkit-arm64-",
            ]
        )
        self.assertEqual(rc, 0)

    def test_github_client_list_pagination_and_delete_404(self) -> None:
        seen: list[tuple[str, str]] = []

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()
                return False

        def fake_urlopen(req, timeout=20):  # noqa: ARG001
            seen.append((req.get_method(), req.full_url))
            parsed = urlparse(req.full_url)
            qs = parse_qs(parsed.query)
            if req.get_method() == "GET":
                page = int(qs["page"][0])
                self.assertEqual(qs["ref"], ["refs/heads/main"])
                self.assertEqual(qs["sort"], ["created_at"])
                self.assertEqual(qs["direction"], ["desc"])
                if page == 1:
                    payload = {
                        "total_count": 2,
                        "actions_caches": [_entry(101, "guest-buildkit-arm64-a", "2026-12-30T10:00:00Z")],
                    }
                else:
                    payload = {
                        "total_count": 2,
                        "actions_caches": [_entry(102, "guest-buildkit-arm64-b", "2026-12-30T12:00:00Z")],
                    }
                return _FakeResp(json.dumps(payload).encode("utf-8"))
            if req.full_url.endswith("/101"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
            if req.full_url.endswith("/102"):
                return _FakeResp(b"")
            raise AssertionError(f"unexpected request: {req.get_method()} {req.full_url}")

        client = prune_caches.GitHubCacheClient("tok", api_base="https://api.example.test")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            listed = client.list_caches("AFK-surf/agent-vmm", "guest-buildkit-arm64-")
            self.assertEqual([e["id"] for e in listed], [101, 102])
            self.assertEqual(client.delete_cache("AFK-surf/agent-vmm", 101), "not_found")
            self.assertEqual(client.delete_cache("AFK-surf/agent-vmm", 102), "deleted")
        self.assertEqual([m for m, _ in seen], ["GET", "GET", "DELETE", "DELETE"])


class WorkflowCacheHygieneTest(unittest.TestCase):
    def test_no_per_commit_or_per_run_suffix_in_cache_keys(self) -> None:
        forbidden = re.compile(r"github\.(sha|run_id|run_attempt|run_number)\b")
        workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertTrue(workflow_files)
        cache_step_count = 0
        for wf in workflow_files:
            for step in _parse_workflow_steps(wf):
                uses = str(step["uses"])
                if uses.startswith("actions/cache/"):
                    cache_step_count += 1
                    key = str(step["key"])
                    self.assertTrue(key, f"{wf.name}: missing key in {uses}")
                    self.assertIsNone(
                        forbidden.search(key),
                        f"{wf.name}: cache key must be content-addressed, got {key!r}",
                    )
        self.assertGreaterEqual(cache_step_count, 10)

    def test_ci_and_extended_ci_save_and_prune_only_on_main(self) -> None:
        found_prune = 0
        for wf_name in ("ci.yml", "extended-ci.yml"):
            wf_path = WORKFLOWS_DIR / wf_name
            steps = _parse_workflow_steps(wf_path)
            for step in steps:
                uses = str(step["uses"])
                if uses.startswith("actions/cache/save@"):
                    if_expr = str(step["if"])
                    self.assertIn("github.ref == 'refs/heads/main'", if_expr, wf_name)
                    self.assertIn("cache-hit != 'true'", if_expr, wf_name)
                elif "prune_caches.py" in str(step["raw"]):
                    found_prune += 1
                    if_expr = str(step["if"])
                    self.assertIn("github.ref == 'refs/heads/main'", if_expr, wf_name)
                    self.assertIn("github.event_name != 'pull_request'", if_expr, wf_name)
                    self.assertTrue(step["continue_on_error"], f"{wf_name}: prune must be non-blocking")
        self.assertGreaterEqual(found_prune, 4)

    def test_workflow_permissions_grant_actions_write_where_prune_runs(self) -> None:
        for wf_name, expected_count in (("ci.yml", 3), ("extended-ci.yml", 1)):
            text = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
            self.assertEqual(
                text.count("actions: write"),
                expected_count,
                f"{wf_name}: expected {expected_count} actions: write job permission blocks",
            )


if __name__ == "__main__":
    unittest.main()
