#!/usr/bin/env python3
"""Plan CI jobs from changed paths, PR-to-main tree reuse, and main cache freshness."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

ZERO_SHA = "0" * 40
DEFAULT_CACHE_MAX_AGE_DAYS = 5
DEFAULT_PION_CACHE_TAG = "278fa512027bc86f2c00671e14c244ad882c13db-66c0b2a65a081787"
DEFAULT_RUST_VERSION = "1.96.0"

CI_SCOPES = ("protocol", "rust", "pion", "macos")
EXTENDED_SCOPES = ("guest",)
ALL_SCOPES = CI_SCOPES + EXTENDED_SCOPES

CHECK_RUN_NAMES = {
    "protocol": "Protocol and workflows / Linux arm64",
    "rust": "Rust workspace / Linux",
    "pion": "Pion VMM Host / Linux",
    "macos": "macOS app and packaging",
    "guest": "Guest and Linux Host / Linux arm64",
}

DOC_ROOT_FILES = frozenset(
    {
        "AGENTS.md",
        "CHANGELOG.md",
        "CLA.md",
        "CONTRIBUTING.md",
        "README.md",
        "SECURITY.md",
        ".gitignore",
    }
)

CARGO_INPUT_FILES = ("Cargo.toml", "Cargo.lock", ".cargo/config.toml")


@dataclass(frozen=True)
class CacheSpec:
    key: str
    exact: bool


@dataclass(frozen=True)
class CacheKeys:
    rust_version: str
    cargo_reg_hash: str
    cargo_target_hash: str
    guest_hash: str
    pion_key: str

    def reg_key(self, platform: str) -> str:
        return f"cargo-reg-{platform}-{self.rust_version}-{self.cargo_reg_hash}"

    def target_prefix(self, platform: str) -> str:
        return f"cargo-target-{platform}-{self.rust_version}-{self.cargo_target_hash}-"

    def guest_stamp_prefix(self) -> str:
        return f"guest-buildkit-arm64-{self.guest_hash}-"

    def required_for_scope(self, scope: str) -> list[CacheSpec]:
        if scope == "protocol":
            return []
        if scope == "pion":
            return [CacheSpec(key=self.pion_key, exact=True)] if self.pion_key else []
        if scope == "rust":
            if not self.cargo_reg_hash or not self.cargo_target_hash:
                return []
            return [
                CacheSpec(key=self.reg_key("linux-x64"), exact=True),
                CacheSpec(key=self.target_prefix("linux-x64"), exact=False),
            ]
        if scope == "macos":
            if not self.cargo_reg_hash or not self.cargo_target_hash:
                return []
            return [
                CacheSpec(key=self.reg_key("macos-arm64"), exact=True),
                CacheSpec(key=self.target_prefix("macos-arm64"), exact=False),
            ]
        if scope == "guest":
            if not self.guest_hash or not self.cargo_reg_hash or not self.cargo_target_hash:
                return []
            return [
                CacheSpec(key=self.guest_stamp_prefix(), exact=False),
                CacheSpec(key=self.reg_key("linux-arm64"), exact=True),
                CacheSpec(key=self.target_prefix("linux-arm64"), exact=False),
            ]
        return []


def _hash_files(repo_root: Path, rel_paths: Sequence[str]) -> str:
    """Hash a deterministic list of repo-relative files."""
    digest = hashlib.sha256()
    found = 0
    for rel in sorted(set(rel_paths)):
        full = repo_root / rel
        if not full.is_file():
            return ""
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        file_digest = hashlib.sha256()
        with full.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                file_digest.update(chunk)
        digest.update(file_digest.digest())
        digest.update(b"\0")
        found += 1
    if found == 0:
        return ""
    return digest.hexdigest()[:16]


def compute_cache_keys(
    repo_root: Path,
    rust_version: str = DEFAULT_RUST_VERSION,
    pion_cache_tag: str = DEFAULT_PION_CACHE_TAG,
) -> CacheKeys:
    """Compute cache keys from workspace inputs checked out at repo_root."""
    cargo_reg_hash = _hash_files(repo_root, ("Cargo.lock",))
    cargo_target_hash = _hash_files(repo_root, CARGO_INPUT_FILES)

    guest_files: list[str] = list(CARGO_INPUT_FILES)
    if (repo_root / ".dockerignore").is_file():
        guest_files.append(".dockerignore")
    guest_dir = repo_root / "build" / "guest"
    if guest_dir.is_dir():
        for path in sorted(guest_dir.rglob("*")):
            if path.is_file():
                guest_files.append(path.relative_to(repo_root).as_posix())
        guest_hash = _hash_files(repo_root, guest_files)
    else:
        guest_hash = ""

    pion_key = f"pion-toolchain-{pion_cache_tag}-linux-x64" if pion_cache_tag else ""
    return CacheKeys(
        rust_version=rust_version,
        cargo_reg_hash=cargo_reg_hash,
        cargo_target_hash=cargo_target_hash,
        guest_hash=guest_hash,
        pion_key=pion_key,
    )


def normalize_path(raw: str) -> str | None:
    """Normalize a repo-relative POSIX path, returning None on invalid inputs."""
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or "\x00" in path:
        return None
    pure = PurePosixPath(path)
    if pure.is_absolute() or ".." in pure.parts:
        return None
    normalized = pure.as_posix()
    return normalized if normalized and normalized != "." else None


def classify_path(raw_path: str) -> set[str]:
    """Return the set of CI scopes affected by a single changed file path.

    Unknown or malformed paths fail closed to all scopes.
    """
    path = normalize_path(raw_path)
    if path is None:
        return set(ALL_SCOPES)

    # Pure docs and repository metadata that no build, test, or lint reads.
    if path in DOC_ROOT_FILES:
        return set()
    if path.startswith(".codex/"):
        return set()
    if path.startswith("spec/tla/") or path.startswith("tools/tla/"):
        return set()
    if path.startswith("docs/"):
        # build/check-generated.sh diffs docs/reference/api in the rust job.
        if path.startswith("docs/reference/api/"):
            return {"rust"}
        return set()

    # GitHub configuration and workflows.
    if path == ".github/dependabot.yml":
        return set()
    if path == ".github/actionlint.yaml":
        return {"protocol"}
    if path == ".github/workflows/ci.yml":
        return set(CI_SCOPES)
    if path == ".github/workflows/extended-ci.yml":
        return {"protocol", "guest"}
    if path in (
        ".github/workflows/cla.yml",
        ".github/workflows/lifecycle-models.yml",
        ".github/workflows/release.yml",
    ):
        return {"protocol"}
    if path.startswith(".github/scripts/"):
        return set(ALL_SCOPES)
    if path.startswith(".github/"):
        return set(ALL_SCOPES)

    # Protocol definitions and buf configuration.
    if path.startswith("api/"):
        return {"protocol", "rust", "macos", "guest"}
    if path == "buf.yaml":
        return {"protocol", "rust"}

    # Pure Pion workspace (independent of Rust, macOS, and Guest).
    if path.startswith("pion/"):
        return {"pion"}

    # Rust workspace, build tools, and bundled legal notices.
    if path in ("Cargo.toml", "Cargo.lock", "Makefile") or path.startswith(".cargo/"):
        return {"rust", "macos", "guest"}
    if path.startswith("third_party/"):
        return {"rust", "macos", "guest"}
    if path in ("LICENSE", "NOTICE"):
        return {"macos", "guest"}
    if path.startswith("bins/l4h-dom0d/"):
        return {"rust", "guest"}
    if path.startswith("crates/") or path.startswith("bins/") or path.startswith("xtask/"):
        return {"rust", "macos", "guest"}

    # Build scripts and assets.
    if path == "build/protoc.sh":
        return {"rust", "macos", "guest"}
    if path == "build/check-generated.sh":
        return {"rust"}
    if path == "build/host/sbom.sh":
        return {"guest"}
    if path.startswith("build/host/"):
        return {"macos"}
    if path == ".dockerignore" or path.startswith("build/guest/") or path.startswith("build/host-linux/"):
        return {"guest"}

    # Fail closed for scripts/, new top-level files, or any unrecognized path.
    return set(ALL_SCOPES)


def classify_paths(paths: Sequence[str], workflow_scopes: Sequence[str]) -> tuple[dict[str, bool], dict[str, list[str]]]:
    """Classify changed paths into booleans and sample reasons per scope."""
    needed = {scope: False for scope in workflow_scopes}
    reasons: dict[str, list[str]] = {scope: [] for scope in workflow_scopes}
    for raw in paths:
        affected = classify_path(raw)
        for scope in workflow_scopes:
            if scope in affected:
                needed[scope] = True
                if len(reasons[scope]) < 5:
                    reasons[scope].append(raw)
    return needed, reasons


def _run_git(repo_root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _is_zero_sha(sha: str) -> bool:
    return not sha or sha == ZERO_SHA or set(sha) == {"0"}


def get_tree_sha(repo_root: Path, rev: str) -> str | None:
    if _is_zero_sha(rev):
        return None
    proc = _run_git(repo_root, ["rev-parse", "--verify", f"{rev}^{{tree}}"])
    if proc.returncode != 0:
        return None
    tree = proc.stdout.strip()
    return tree if len(tree) == 40 else None


def collect_changed_paths(
    repo_root: Path,
    event_name: str,
    base_sha: str,
    head_sha: str,
) -> tuple[list[str] | None, str]:
    """Return (changed_paths, reason). None means fail-closed (run all scopes)."""
    if event_name in ("schedule", "workflow_dispatch"):
        return None, f"event={event_name} runs all checks"

    if _is_zero_sha(head_sha):
        return None, "missing head sha"

    head_check = _run_git(repo_root, ["cat-file", "-t", head_sha])
    if head_check.returncode != 0 or head_check.stdout.strip() != "commit":
        return None, f"head commit {head_sha[:9]} unavailable"

    if _is_zero_sha(base_sha):
        return None, "missing or zero base sha"

    base_check = _run_git(repo_root, ["cat-file", "-t", base_sha])
    if base_check.returncode != 0 or base_check.stdout.strip() != "commit":
        return None, f"base commit {base_sha[:9]} unavailable (shallow or missing)"

    if event_name == "pull_request":
        diff_args = ["diff", "--name-only", "-z", f"{base_sha}...{head_sha}"]
        diff_desc = f"{base_sha[:9]}...{head_sha[:9]}"
    elif event_name == "push":
        diff_args = ["diff", "--name-only", "-z", base_sha, head_sha]
        diff_desc = f"{base_sha[:9]}..{head_sha[:9]}"
    else:
        return None, f"unsupported event={event_name}"

    diff = _run_git(repo_root, diff_args)
    if diff.returncode != 0:
        err = diff.stderr.strip().splitlines()
        detail = err[0] if err else "git diff failed"
        return None, f"diff {diff_desc} failed: {detail}"

    paths = [entry for entry in diff.stdout.split("\x00") if entry]
    if not paths:
        return None, f"empty diff for {diff_desc} (fail-closed)"
    return paths, f"diff {diff_desc} ({len(paths)} files)"


def _parse_iso8601(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class GitHubReader:
    """Minimal read-only GitHub REST API client using stdlib urllib."""

    def __init__(self, token: str, api_base: str = "https://api.github.com", timeout: int = 15) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout

    def get_json(self, path: str) -> Any:
        url = path if path.startswith("https://") else f"{self._api_base}/{path.lstrip('/')}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "agent-vmm-ci-plan",
            },
        )
        with urllib.request.urlopen(req, timeout=self._timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _select_latest_check_runs(check_runs: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Select the newest github-actions check-run per name."""
    latest: dict[str, tuple[tuple[str, str, int], Mapping[str, Any]]] = {}
    for run in check_runs:
        app = run.get("app") or {}
        if app.get("slug") != "github-actions":
            continue
        name = run.get("name")
        if not isinstance(name, str) or not name:
            continue
        sort_key = (
            str(run.get("completed_at") or ""),
            str(run.get("started_at") or ""),
            int(run.get("id") or 0),
        )
        prev = latest.get(name)
        if prev is None or sort_key >= prev[0]:
            latest[name] = (sort_key, run)
    return {name: entry[1] for name, entry in latest.items()}


def _is_cache_fresh(
    caches: Sequence[Mapping[str, Any]],
    spec: CacheSpec,
    now: datetime,
    max_age_days: int,
) -> tuple[bool, str]:
    cutoff = now - timedelta(days=max_age_days)
    best_ts: datetime | None = None
    best_key = ""
    for entry in caches:
        if entry.get("ref") != "refs/heads/main":
            continue
        key = str(entry.get("key") or "")
        matched = key == spec.key if spec.exact else key.startswith(spec.key)
        if not matched:
            continue
        accessed = _parse_iso8601(entry.get("last_accessed_at"))
        created = _parse_iso8601(entry.get("created_at"))
        ts = accessed or created
        if ts is None:
            continue
        if best_ts is None or ts > best_ts:
            best_ts = ts
            best_key = key
    if best_ts is None:
        return False, f"missing main cache {spec.key}"
    if best_ts < cutoff:
        return False, f"stale main cache {best_key} ({best_ts.isoformat()})"
    return True, f"fresh main cache {best_key}"


def evaluate_pr_reuse(
    *,
    repository: str,
    head_sha: str,
    head_tree_sha: str,
    needed_scopes: Sequence[str],
    cache_keys: CacheKeys,
    api_get: Callable[[str], Any],
    now: datetime | None = None,
    cache_max_age_days: int = DEFAULT_CACHE_MAX_AGE_DAYS,
) -> tuple[dict[str, bool], dict[str, str]]:
    """Return (reusable_by_scope, notes_by_scope) for a push to main.

    Strictly requires:
    - A merged same-repository PR whose merge_commit_sha matches head_sha and base.ref == main
    - Exact whole-tree SHA equality between head_sha and pr.head.sha
    - github-actions check-run completed with conclusion == success for each scope
    - Fresh refs/heads/main cache entries for every required cache key of that scope
    """
    reusable = {scope: False for scope in needed_scopes}
    notes: dict[str, str] = {}
    if not needed_scopes:
        return reusable, notes

    now_utc = now or datetime.now(timezone.utc)

    try:
        pulls = api_get(f"repos/{repository}/commits/{head_sha}/pulls?per_page=20")
    except Exception as exc:  # noqa: BLE001 - fail closed on any API error
        reason = f"PR lookup failed: {exc}"
        return reusable, {scope: reason for scope in needed_scopes}

    if not isinstance(pulls, list):
        reason = "PR lookup returned unexpected payload"
        return reusable, {scope: reason for scope in needed_scopes}

    matched_pr: Mapping[str, Any] | None = None
    for pr in pulls:
        if not isinstance(pr, Mapping):
            continue
        if not pr.get("merged_at"):
            continue
        if pr.get("merge_commit_sha") != head_sha:
            continue
        base = pr.get("base") or {}
        head = pr.get("head") or {}
        base_repo = (base.get("repo") or {}).get("full_name")
        head_repo = (head.get("repo") or {}).get("full_name")
        if base.get("ref") != "main":
            continue
        if base_repo != repository or head_repo != repository:
            continue
        pr_head_sha = str(head.get("sha") or "")
        if len(pr_head_sha) != 40:
            continue
        matched_pr = pr
        break

    if matched_pr is None:
        reason = "no merged same-repo PR matching head commit"
        return reusable, {scope: reason for scope in needed_scopes}

    pr_number = matched_pr.get("number")
    pr_head_sha = str(matched_pr["head"]["sha"])

    try:
        pr_commit = api_get(f"repos/{repository}/commits/{pr_head_sha}")
    except Exception as exc:  # noqa: BLE001 - fail closed on any API error
        reason = f"PR #{pr_number} commit lookup failed: {exc}"
        return reusable, {scope: reason for scope in needed_scopes}

    pr_tree_sha = str(((pr_commit or {}).get("commit") or {}).get("tree", {}).get("sha") or "")
    if len(pr_tree_sha) != 40 or pr_tree_sha != head_tree_sha:
        reason = f"PR #{pr_number} tree mismatch ({pr_tree_sha[:9]} != {head_tree_sha[:9]})"
        return reusable, {scope: reason for scope in needed_scopes}

    try:
        check_runs: list[Mapping[str, Any]] = []
        for page in (1, 2, 3):
            payload = api_get(
                f"repos/{repository}/commits/{pr_head_sha}/check-runs?per_page=100&page={page}"
            )
            batch = payload.get("check_runs") if isinstance(payload, Mapping) else None
            if not isinstance(batch, list):
                raise ValueError("unexpected check-runs payload")
            check_runs.extend(batch)
            total = int(payload.get("total_count") or len(check_runs))
            if len(check_runs) >= total or not batch:
                break
        else:
            raise ValueError("check-runs exceeded pagination cap")
    except Exception as exc:  # noqa: BLE001 - fail closed on any API error
        reason = f"PR #{pr_number} check-runs lookup failed: {exc}"
        return reusable, {scope: reason for scope in needed_scopes}

    latest_checks = _select_latest_check_runs(check_runs)

    # Check scopes whose PR check-run passed, then verify main cache freshness.
    cache_lookup_cache: dict[str, list[Mapping[str, Any]]] = {}
    for scope in needed_scopes:
        check_name = CHECK_RUN_NAMES[scope]
        check = latest_checks.get(check_name)
        if check is None:
            notes[scope] = f"PR #{pr_number} missing check '{check_name}'"
            continue
        status = check.get("status")
        conclusion = check.get("conclusion")
        if status != "completed" or conclusion != "success":
            notes[scope] = f"PR #{pr_number} check '{check_name}' is {status}/{conclusion}"
            continue

        specs = cache_keys.required_for_scope(scope)
        all_fresh = True
        cache_note = "no cache required"
        for spec in specs:
            if spec.key not in cache_lookup_cache:
                encoded_key = urllib.parse.quote(spec.key, safe="")
                try:
                    data = api_get(
                        f"repos/{repository}/actions/caches?ref=refs/heads/main&key={encoded_key}&sort=last_accessed_at&direction=desc&per_page=20"
                    )
                    entries = data.get("actions_caches") if isinstance(data, Mapping) else None
                    if not isinstance(entries, list):
                        raise ValueError("unexpected caches payload")
                    cache_lookup_cache[spec.key] = entries
                except Exception as exc:  # noqa: BLE001 - fail closed on any API error
                    all_fresh = False
                    cache_note = f"cache lookup failed for {spec.key}: {exc}"
                    break
            fresh, detail = _is_cache_fresh(
                cache_lookup_cache[spec.key], spec, now_utc, cache_max_age_days
            )
            if not fresh:
                all_fresh = False
                cache_note = detail
                break
            cache_note = detail

        if not all_fresh:
            notes[scope] = f"PR #{pr_number} green, but refreshing cache ({cache_note})"
            continue

        reusable[scope] = True
        notes[scope] = f"reused PR #{pr_number} exact tree {head_tree_sha[:9]} ({cache_note})"

    return reusable, notes


def plan_workflow(
    *,
    repo_root: Path,
    workflow: str,
    event_name: str,
    ref: str,
    base_sha: str,
    head_sha: str,
    repository: str = "",
    pr_head_repo: str = "",
    token: str = "",
    same_tree_reuse: bool = True,
    rust_version: str = DEFAULT_RUST_VERSION,
    pion_cache_tag: str = DEFAULT_PION_CACHE_TAG,
    cache_max_age_days: int = DEFAULT_CACHE_MAX_AGE_DAYS,
    api_get: Callable[[str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute the full workflow plan."""
    if workflow == "ci":
        scopes = CI_SCOPES
    elif workflow == "extended-ci":
        scopes = EXTENDED_SCOPES
    else:
        raise ValueError(f"unsupported workflow: {workflow}")

    cache_keys = compute_cache_keys(
        repo_root, rust_version=rust_version, pion_cache_tag=pion_cache_tag
    )
    changed_paths, diff_reason = collect_changed_paths(repo_root, event_name, base_sha, head_sha)

    if changed_paths is None:
        needed = {scope: True for scope in scopes}
        path_reasons = {scope: [diff_reason] for scope in scopes}
    else:
        needed, path_reasons = classify_paths(changed_paths, scopes)

    reused = {scope: False for scope in scopes}
    reuse_notes: dict[str, str] = {}

    is_main_push = event_name == "push" and ref == "refs/heads/main"
    active_scopes = [scope for scope in scopes if needed[scope]]

    if is_main_push and same_tree_reuse and active_scopes:
        head_tree_sha = get_tree_sha(repo_root, head_sha)
        if head_tree_sha is None:
            for scope in active_scopes:
                reuse_notes[scope] = "unable to resolve HEAD tree SHA"
        elif not repository or (api_get is None and not token):
            for scope in active_scopes:
                reuse_notes[scope] = "reuse lookup disabled (missing repository or token)"
        else:
            reader = api_get or GitHubReader(token).get_json
            reused, reuse_notes = evaluate_pr_reuse(
                repository=repository,
                head_sha=head_sha,
                head_tree_sha=head_tree_sha,
                needed_scopes=active_scopes,
                cache_keys=cache_keys,
                api_get=reader,
                now=now,
                cache_max_age_days=cache_max_age_days,
            )

    run_flags = {scope: (needed[scope] and not reused[scope]) for scope in scopes}
    if event_name == "pull_request" and pr_head_repo and repository and pr_head_repo != repository:
        pr_origin = f"fork PR ({pr_head_repo})"
    elif event_name == "pull_request":
        pr_origin = "same-repo PR"
    else:
        pr_origin = event_name

    return {
        "workflow": workflow,
        "event_name": event_name,
        "ref": ref,
        "origin": pr_origin,
        "diff_reason": diff_reason,
        "changed_count": len(changed_paths) if changed_paths is not None else -1,
        "needed": needed,
        "reused": reused,
        "run": run_flags,
        "path_reasons": path_reasons,
        "reuse_notes": reuse_notes,
        "cache_keys": {
            "cargo_reg_hash": cache_keys.cargo_reg_hash,
            "cargo_target_hash": cache_keys.cargo_target_hash,
            "guest_hash": cache_keys.guest_hash,
            "pion_key": cache_keys.pion_key,
        },
    }


def _write_github_output(path: Path, plan: Mapping[str, Any]) -> None:
    lines: list[str] = []
    for scope, should_run in plan["run"].items():
        lines.append(f"run_{scope}={'true' if should_run else 'false'}")
    for key, value in plan["cache_keys"].items():
        lines.append(f"{key}={value}")
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _write_github_summary(path: Path, plan: Mapping[str, Any]) -> None:
    lines = [
        f"### CI Plan (`{plan['workflow']}`)",
        "",
        f"- Trigger: `{plan['origin']}` on `{plan['ref']}`",
        f"- Diff: {plan['diff_reason']}",
        "",
        "| Job scope | Needed | Reused | Run | Reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    for scope in plan["run"]:
        needed = "yes" if plan["needed"][scope] else "no"
        reused = "yes" if plan["reused"][scope] else "no"
        will_run = "yes" if plan["run"][scope] else "skip"
        if plan["reuse_notes"].get(scope):
            reason = plan["reuse_notes"][scope]
        elif plan["path_reasons"].get(scope):
            reason = ", ".join(plan["path_reasons"][scope])
        else:
            reason = "no matching paths changed"
        lines.append(f"| `{scope}` | {needed} | {reused} | **{will_run}** | {reason} |")
    lines.append("")
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--workflow", required=True, choices=("ci", "extended-ci"))
    parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--base-sha", default=os.environ.get("PLAN_BASE_SHA", ""))
    parser.add_argument("--head-sha", default=os.environ.get("PLAN_HEAD_SHA", os.environ.get("GITHUB_SHA", "")))
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--pr-head-repo", default=os.environ.get("PLAN_PR_HEAD_REPO", ""))
    parser.add_argument("--rust-version", default=os.environ.get("RUST_VERSION", DEFAULT_RUST_VERSION))
    parser.add_argument("--pion-cache-tag", default=os.environ.get("PION_CACHE_TAG", DEFAULT_PION_CACHE_TAG))
    parser.add_argument("--cache-max-age-days", type=int, default=DEFAULT_CACHE_MAX_AGE_DAYS)
    parser.add_argument("--disable-reuse", action="store_true")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    parser.add_argument("--github-summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    args = parser.parse_args(argv)

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    plan = plan_workflow(
        repo_root=Path(args.repo_root).resolve(),
        workflow=args.workflow,
        event_name=args.event_name,
        ref=args.ref,
        base_sha=args.base_sha,
        head_sha=args.head_sha,
        repository=args.repository,
        pr_head_repo=args.pr_head_repo,
        token=token,
        same_tree_reuse=not args.disable_reuse,
        rust_version=args.rust_version,
        pion_cache_tag=args.pion_cache_tag,
        cache_max_age_days=args.cache_max_age_days,
    )

    if args.github_output:
        _write_github_output(Path(args.github_output), plan)
    if args.github_summary:
        _write_github_summary(Path(args.github_summary), plan)
    print(json.dumps(plan, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
