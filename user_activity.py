#!/usr/bin/env python3
"""Per-user PR activity from PostHog JSON exports only (no GitHub API calls)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# --- Author: exclude automation (merged PRs only) --------------------------------

BOT_LOGINS_LOWER: frozenset[str] = frozenset(
    {
        "greptile-apps",
        "dependabot",
        "dependabot-preview",
        "github-actions",
        "github-actions[bot]",
        "cursor",
        "copilot-pull-request-reviewer",
    }
)


def is_bot_author(login: str | None) -> bool:
    if not login or not isinstance(login, str):
        return True
    s = login.strip()
    if not s:
        return True
    lower = s.lower()
    if lower in BOT_LOGINS_LOWER:
        return True
    if lower.startswith("dependabot"):
        return True
    if lower.endswith("[bot]"):
        return True
    return False


# --- Core paths (substring match on path strings from JSON `files`) --------------

CORE_MARKERS = ("core", "infrastructure", "posthog/api", "plugin-server")


def path_touches_core(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return any(marker in normalized for marker in CORE_MARKERS)


def is_core_from_pr_files(pr: Mapping[str, Any]) -> bool:
    raw = pr.get("files")
    if not isinstance(raw, list):
        return False
    for item in raw:
        if isinstance(item, str) and path_touches_core(item):
            return True
    return False


def pr_type_from_title(title: Optional[str]) -> str:
    if not title:
        return "chore"
    t = title.lower()
    if "feat" in t:
        return "feature"
    if "fix" in t:
        return "fix"
    return "chore"


def should_skip_reviewer_login(login: str) -> bool:
    """Filter reviewers whose login contains bot, app, or greptile (case-insensitive)."""
    l = login.lower()
    return "bot" in l or "app" in l or "greptile" in l


def parse_repo_slug(repo_field: str) -> Tuple[str, str]:
    parts = repo_field.split("/")
    if len(parts) == 2 and parts[0] and parts[1]:
        return parts[0], parts[1]
    raise ValueError(f"Invalid repo slug: {repo_field!r} (expected owner/repo)")


def load_pull_requests(paths: Iterable[Path]) -> Tuple[List[Mapping[str, Any]], Optional[str]]:
    """Load and merge PR lists; dedupe by URL (first wins). Returns (prs, repo slug or None)."""
    prs: List[Mapping[str, Any]] = []
    repo_slug: Optional[str] = None
    for path in paths:
        with path.open(encoding="utf-8") as f:
            payload = json.load(f)
        r = payload.get("repo")
        if isinstance(r, str) and repo_slug is None:
            repo_slug = r
        block = payload.get("pullRequests")
        if not isinstance(block, list):
            raise ValueError(f"{path}: expected top-level 'pullRequests' list")
        prs.extend(block)

    by_url: Dict[str, Mapping[str, Any]] = {}
    for pr in prs:
        url = pr.get("url")
        if not isinstance(url, str) or not url:
            continue
        if url not in by_url:
            by_url[url] = pr
    return list(by_url.values()), repo_slug


def build_user_activity_from_json(
    prs: Iterable[Mapping[str, Any]],
    progress_every: int = 0,
) -> Dict[str, Dict[str, List[Any]]]:
    """
    authored_prs: merged-only dicts (url, start_time, end_time, type, is_core).
    reviewed_prs: all PRs; each entry { url, state } from export's reviews list.
    """
    authored: Dict[str, List[Dict[str, Any]]] = {}
    reviewed: Dict[str, List[Dict[str, str]]] = {}

    pr_list = list(prs)
    total = len(pr_list)

    for i, pr in enumerate(pr_list, start=1):
        if progress_every and i % progress_every == 0:
            print(f"Progress {i}/{total} …", flush=True)

        url = pr.get("url")
        if not isinstance(url, str) or not url:
            continue

        author_login = pr.get("author") if isinstance(pr.get("author"), str) else None
        author_lower = author_login.lower() if author_login else None

        merged_at = pr.get("mergedAt") or pr.get("merged_at")
        created_at = pr.get("createdAt") or pr.get("created_at")

        # --- Author: merged only (from JSON) ---
        if (
            merged_at
            and isinstance(merged_at, str)
            and author_login
            and not is_bot_author(author_login)
        ):
            pr_type = pr_type_from_title(
                pr.get("title") if isinstance(pr.get("title"), str) else None
            )
            is_core = is_core_from_pr_files(pr)
            authored.setdefault(author_login, []).append(
                {
                    "url": url,
                    "start_time": created_at,
                    "end_time": merged_at,
                    "type": pr_type,
                    "is_core": is_core,
                }
            )

        # --- Reviewers: same JSON `reviews` (GraphQL export, fully paginated at fetch time) ---
        raw_reviews = pr.get("reviews")
        if not isinstance(raw_reviews, list):
            continue
        for rev in raw_reviews:
            if not isinstance(rev, Mapping):
                continue
            login = rev.get("reviewer")
            if not isinstance(login, str) or not login:
                continue
            if should_skip_reviewer_login(login):
                continue
            if author_lower and login.lower() == author_lower:
                continue
            state = rev.get("state")
            if not isinstance(state, str):
                continue
            reviewed.setdefault(login, []).append({"url": url, "state": state})

    result: Dict[str, Dict[str, List[Any]]] = {}
    for login in sorted(set(authored) | set(reviewed)):
        a = authored.get(login, [])
        a_sorted = sorted(
            a, key=lambda x: (x.get("url") or "", x.get("end_time") or "")
        )
        r = reviewed.get(login, [])
        r_sorted = sorted(
            r, key=lambda x: (x.get("url") or "", x.get("state") or "")
        )
        result[login] = {"authored_prs": a_sorted, "reviewed_prs": r_sorted}
    return result


def snippet_dict(d: Mapping[str, Any], n: int) -> Dict[str, Any]:
    keys = sorted(d.keys())[:n]
    return {k: d[k] for k in keys}


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build per-user activity from JSON only: authored (merged only, type + is_core from title/files) "
            "and reviewed (all PRs, from embedded reviews)."
        )
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        type=Path,
        default=[Path("posthog_data.json")],
        help="JSON export(s) with pullRequests (default: posthog_data.json).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("user_activity.json"),
        help="Output JSON path (default: user_activity.json).",
    )
    parser.add_argument("--snippet", type=int, default=2, help="Users to print for sanity check.")
    parser.add_argument(
        "--progress-every",
        type=int,
        default=0,
        help="Print progress every N PRs (0 = disabled).",
    )
    args = parser.parse_args()

    paths = [p for p in args.inputs if p.exists()]
    missing = [str(p) for p in args.inputs if not p.exists()]
    if missing:
        print(f"error: file(s) not found: {', '.join(missing)}", file=sys.stderr)
        return 2
    if not paths:
        print("error: no input files", file=sys.stderr)
        return 2

    try:
        prs, repo_from_file = load_pull_requests(paths)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    activity = build_user_activity_from_json(
        prs, progress_every=max(0, args.progress_every)
    )

    try:
        args.out.write_text(
            json.dumps(activity, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as e:
        print(f"error: cannot write {args.out}: {e}", file=sys.stderr)
        return 1

    repo_note = ""
    if repo_from_file:
        try:
            o, r = parse_repo_slug(repo_from_file)
            repo_note = f" ({o}/{r})"
        except ValueError:
            repo_note = f" ({repo_from_file})"

    print(
        f"Wrote {len(activity)} users to {args.out} "
        f"({len(prs)} unique PRs{repo_note})."
    )

    n = max(0, args.snippet)
    preview_users = snippet_dict(activity, n)
    preview = {
        u: {
            "authored_prs": activity[u]["authored_prs"][:2],
            "reviewed_prs": activity[u]["reviewed_prs"][:3],
        }
        for u in preview_users
    }
    print(f"\nSample ({n} user(s), shallow slice of lists):\n")
    print(json.dumps(preview, indent=2, ensure_ascii=False))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
