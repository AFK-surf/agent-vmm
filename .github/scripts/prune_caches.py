#!/usr/bin/env python3
"""Prune superseded GitHub Actions cache entries for refs/heads/main."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

MAIN_REF = "refs/heads/main"


@dataclass(frozen=True)
class PruneResult:
    prefix: str
    suffix: str
    kept: list[dict[str, Any]]
    deleted: list[dict[str, Any]]
    not_found: list[dict[str, Any]]
    errors: list[tuple[dict[str, Any], str]]


def _parse_iso8601(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _entry_sort_key(entry: Mapping[str, Any]) -> tuple[datetime, int]:
    created = _parse_iso8601(str(entry.get("created_at") or ""))
    try:
        cache_id = int(entry.get("id") or 0)
    except (TypeError, ValueError):
        cache_id = 0
    return (created, cache_id)


def select_prune_candidates(
    entries: Sequence[Mapping[str, Any]],
    *,
    prefix: str,
    suffix: str = "",
    keep: int = 1,
    keep_key: str = "",
    ref: str = MAIN_REF,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition matching main-ref cache entries into (to_keep, to_delete).

    Matches strictly by exact ref, case-sensitive prefix, and optional suffix.
    Sorts newest-first by (created_at, id) so a concurrent read updating
    last_accessed_at on an older entry never evicts the newly saved generation.
    When keep_key is set and matches an entry, that entry is always preserved
    and counts toward the keep limit.
    """
    if not prefix:
        raise ValueError("prefix must be non-empty")
    if keep < 1:
        raise ValueError("keep must be >= 1")
    if ref != MAIN_REF:
        raise ValueError(f"refusing to prune non-main ref: {ref!r}")

    matching: list[dict[str, Any]] = []
    for raw in entries:
        if raw.get("ref") != ref:
            continue
        key = str(raw.get("key") or "")
        if not key.startswith(prefix):
            continue
        if suffix and not key.endswith(suffix):
            continue
        if raw.get("id") is None:
            continue
        matching.append(dict(raw))

    matching.sort(key=_entry_sort_key, reverse=True)

    kept: list[dict[str, Any]] = []
    kept_ids: set[Any] = set()

    if keep_key:
        for entry in matching:
            if str(entry.get("key") or "") == keep_key:
                kept.append(entry)
                kept_ids.add(entry.get("id"))
                break

    remaining: list[dict[str, Any]] = []
    for entry in matching:
        if entry.get("id") in kept_ids:
            continue
        if len(kept) < keep:
            kept.append(entry)
            kept_ids.add(entry.get("id"))
        else:
            remaining.append(entry)

    return kept, remaining


class GitHubCacheClient:
    """Minimal stdlib GitHub Actions cache REST client."""

    def __init__(self, token: str, api_base: str = "https://api.github.com", timeout: int = 20) -> None:
        self._token = token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-vmm-cache-prune",
        }

    def list_caches(self, repository: str, prefix: str, ref: str = MAIN_REF, max_pages: int = 10) -> list[dict[str, Any]]:
        encoded_ref = urllib.parse.quote(ref, safe="")
        encoded_key = urllib.parse.quote(prefix, safe="")
        results: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            url = (
                f"{self._api_base}/repos/{repository}/actions/caches"
                f"?ref={encoded_ref}&key={encoded_key}&sort=created_at&direction=desc"
                f"&per_page=100&page={page}"
            )
            req = urllib.request.Request(url, headers=self._headers(), method="GET")
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            batch = payload.get("actions_caches") if isinstance(payload, Mapping) else None
            if not isinstance(batch, list):
                raise ValueError("unexpected caches API payload")
            results.extend(dict(item) for item in batch if isinstance(item, Mapping))
            total = int(payload.get("total_count") or len(results))
            if not batch or len(results) >= total:
                break
        return results

    def delete_cache(self, repository: str, cache_id: int) -> str:
        url = f"{self._api_base}/repos/{repository}/actions/caches/{cache_id}"
        req = urllib.request.Request(url, headers=self._headers(), method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout):
                return "deleted"
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "not_found"
            raise


def prune_prefix(
    *,
    repository: str,
    prefix: str,
    suffix: str = "",
    keep: int = 1,
    keep_key: str = "",
    ref: str = MAIN_REF,
    dry_run: bool = False,
    list_fn: Callable[[str, str, str], Sequence[Mapping[str, Any]]],
    delete_fn: Callable[[str, int], str],
) -> PruneResult:
    """List and prune superseded cache entries for a single prefix."""
    entries = list_fn(repository, prefix, ref)
    kept, candidates = select_prune_candidates(
        entries,
        prefix=prefix,
        suffix=suffix,
        keep=keep,
        keep_key=keep_key,
        ref=ref,
    )
    deleted: list[dict[str, Any]] = []
    not_found: list[dict[str, Any]] = []
    errors: list[tuple[dict[str, Any], str]] = []

    if dry_run:
        return PruneResult(
            prefix=prefix,
            suffix=suffix,
            kept=kept,
            deleted=candidates,
            not_found=not_found,
            errors=errors,
        )

    for entry in candidates:
        cache_id = int(entry["id"])
        try:
            outcome = delete_fn(repository, cache_id)
        except Exception as exc:  # noqa: BLE001 - continue pruning remaining stale entries
            errors.append((entry, str(exc)))
            continue
        if outcome == "not_found":
            not_found.append(entry)
        else:
            deleted.append(entry)

    return PruneResult(
        prefix=prefix,
        suffix=suffix,
        kept=kept,
        deleted=deleted,
        not_found=not_found,
        errors=errors,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF", ""))
    parser.add_argument("--prefix", required=True, help="Case-sensitive cache key prefix to prune")
    parser.add_argument("--suffix", default="", help="Optional case-sensitive cache key suffix filter")
    parser.add_argument("--keep", type=int, default=1, help="Number of newest matching entries to keep (>= 1)")
    parser.add_argument("--keep-key", default="", help="Exact cache key that must always be kept if present")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.ref != MAIN_REF:
        print(f"Skipping cache prune for non-main ref: {args.ref or '<empty>'}")
        return 0

    if not args.repository:
        print("Missing --repository / GITHUB_REPOSITORY", file=sys.stderr)
        return 2

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("Missing GH_TOKEN / GITHUB_TOKEN", file=sys.stderr)
        return 2

    client = GitHubCacheClient(token)
    try:
        result = prune_prefix(
            repository=args.repository,
            prefix=args.prefix,
            suffix=args.suffix,
            keep=args.keep,
            keep_key=args.keep_key,
            ref=args.ref,
            dry_run=args.dry_run,
            list_fn=client.list_caches,
            delete_fn=client.delete_cache,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Cache prune failed for prefix {args.prefix!r}: {exc}", file=sys.stderr)
        return 1

    action = "would-delete" if args.dry_run else "deleted"
    print(
        f"prefix={result.prefix} suffix={result.suffix} "
        f"kept={len(result.kept)} {action}={len(result.deleted)} "
        f"not_found={len(result.not_found)} errors={len(result.errors)}"
    )
    for entry in result.kept:
        print(f"  keep id={entry.get('id')} key={entry.get('key')} size={entry.get('size_in_bytes')}")
    for entry in result.deleted:
        print(f"  {action} id={entry.get('id')} key={entry.get('key')} size={entry.get('size_in_bytes')}")
    for entry in result.not_found:
        print(f"  not_found id={entry.get('id')} key={entry.get('key')}")
    for entry, err in result.errors:
        print(f"  error id={entry.get('id')} key={entry.get('key')}: {err}", file=sys.stderr)

    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
