import argparse
import datetime as dt
import json
import os
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

import requests


GITHUB_GRAPHQL_URL = "https://api.github.com/graphql"
DEFAULT_OWNER = "PostHog"
DEFAULT_REPO = "posthog"
DEFAULT_DAYS = 90
DEFAULT_CHUNK_DAYS = 7


def iso_date(d: dt.date) -> str:
    return d.isoformat()


def utc_today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class GitHubGraphQLError(RuntimeError):
    pass


def _post_graphql(
    session: requests.Session,
    token: str,
    query: str,
    variables: Dict[str, Any],
    timeout_s: int = 60,
    max_retries: int = 6,
) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }

    backoff_s = 1.0
    last_error: Optional[str] = None

    for attempt in range(max_retries):
        try:
            resp = session.post(
                GITHUB_GRAPHQL_URL,
                json={"query": query, "variables": variables},
                headers=headers,
                timeout=timeout_s,
            )
        except requests.RequestException as e:
            last_error = str(e)
            if attempt < max_retries - 1:
                time.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
                continue
            raise GitHubGraphQLError(
                f"Network error calling GitHub GraphQL after {max_retries} attempts: {last_error}"
            ) from e

        if resp.status_code in (502, 503, 504, 429):
            if attempt < max_retries - 1:
                time.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
                continue
            raise GitHubGraphQLError(
                f"GitHub API HTTP {resp.status_code} after retries: {resp.text[:2000]}"
            )

        if resp.status_code == 401:
            raise GitHubGraphQLError(
                "GitHub API returned 401 Unauthorized. Ensure GITHUB_TOKEN or GH_TOKEN is set and valid."
            )

        if resp.status_code >= 400:
            raise GitHubGraphQLError(
                f"GitHub API HTTP error {resp.status_code}: {resp.text[:4000]}"
            )

        try:
            payload = resp.json()
        except json.JSONDecodeError as e:
            raise GitHubGraphQLError(
                f"GitHub returned non-JSON body (status {resp.status_code}): {resp.text[:1000]}"
            ) from e

        if payload.get("errors"):
            msg = json.dumps(payload["errors"], indent=2)[:4000]
            is_throttle = any(
                (e.get("type") == "RATE_LIMITED")
                or ("rate limit" in (e.get("message") or "").lower())
                for e in payload["errors"]
            )
            if is_throttle and attempt < max_retries - 1:
                time.sleep(backoff_s)
                backoff_s = min(30.0, backoff_s * 2.0)
                continue
            raise GitHubGraphQLError(f"GitHub GraphQL errors: {msg}")

        if "data" not in payload:
            raise GitHubGraphQLError(
                f"Unexpected GraphQL response (no 'data' key): {str(payload)[:2000]}"
            )

        return payload

    raise GitHubGraphQLError(f"Failed to call GitHub GraphQL API after retries. Last: {last_error}")


SEARCH_PRS_QUERY = """
query SearchPRs($query: String!, $after: String) {
  search(query: $query, type: ISSUE, first: 100, after: $after) {
    issueCount
    pageInfo {
      hasNextPage
      endCursor
    }
    nodes {
      __typename
      ... on PullRequest {
        number
        title
        url
        state
        isDraft
        merged
        createdAt
        updatedAt
        closedAt
        mergedAt
        mergeCommit {
          oid
        }
        additions
        deletions
        changedFiles
        baseRefName
        headRefName
        reviewDecision
        author {
          login
        }
        assignees(first: 20) {
          nodes {
            login
          }
        }
        labels(first: 100) {
          nodes {
            name
          }
        }
        files(first: 100) {
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            path
          }
        }
        reviews(first: 100) {
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            submittedAt
            state
            author {
              login
            }
          }
        }
      }
    }
  }
}
""".strip()


PAGINATE_FILES_QUERY = """
query PullRequestFiles($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      files(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          path
        }
      }
    }
  }
}
""".strip()


PAGINATE_REVIEWS_QUERY = """
query PullRequestReviews($owner: String!, $repo: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviews(first: 100, after: $after) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          submittedAt
          state
          author {
            login
          }
        }
      }
    }
  }
}
""".strip()


def _assignee_logins(assignees_obj: Optional[Dict[str, Any]]) -> List[str]:
    if not assignees_obj:
        return []
    nodes = assignees_obj.get("nodes") or []
    out: List[str] = []
    for n in nodes:
        login = (n or {}).get("login")
        if login:
            out.append(login)
    return out


def iter_date_chunks(
    start_inclusive: dt.date, end_inclusive: dt.date, chunk_days: int
) -> Iterator[Tuple[dt.date, dt.date]]:
    if chunk_days < 1:
        raise ValueError("chunk_days must be at least 1")
    if start_inclusive > end_inclusive:
        return
    span = chunk_days - 1
    cur = start_inclusive
    while cur <= end_inclusive:
        chunk_end = min(cur + dt.timedelta(days=span), end_inclusive)
        yield (cur, chunk_end)
        cur = chunk_end + dt.timedelta(days=1)


def build_merged_chunk_query(owner: str, repo: str, range_start: dt.date, range_end: dt.date) -> str:
    a, b = iso_date(range_start), iso_date(range_end)
    return f"repo:{owner}/{repo} is:pr is:merged merged:{a}..{b} sort:updated-desc"


def build_open_chunk_query(owner: str, repo: str, range_start: dt.date, range_end: dt.date) -> str:
    """Open PRs last touched (updated) in this date range (UTC, inclusive)."""
    a, b = iso_date(range_start), iso_date(range_end)
    return f"repo:{owner}/{repo} is:pr is:open updated:{a}..{b} sort:updated-desc"


def build_closed_unmerged_chunk_query(owner: str, repo: str, range_start: dt.date, range_end: dt.date) -> str:
    """Closed but not merged PRs, by close date (UTC, inclusive)."""
    a, b = iso_date(range_start), iso_date(range_end)
    return (
        f"repo:{owner}/{repo} is:pr is:closed is:unmerged closed:{a}..{b} sort:updated-desc"
    )


VALID_STATE_MODES = ("merged", "open", "closed")


def build_chunk_query_for_mode(
    mode: str, owner: str, repo: str, range_start: dt.date, range_end: dt.date
) -> str:
    if mode == "merged":
        return build_merged_chunk_query(owner, repo, range_start, range_end)
    if mode == "open":
        return build_open_chunk_query(owner, repo, range_start, range_end)
    if mode == "closed":
        return build_closed_unmerged_chunk_query(owner, repo, range_start, range_end)
    raise ValueError(f"Unknown PR mode: {mode!r}")


def chunk_date_qualifier(mode: str) -> str:
    if mode == "merged":
        return "merged"
    if mode == "open":
        return "updated"
    if mode == "closed":
        return "closed"
    return "date"


def _parse_pr_number_from_url(url: str) -> Optional[int]:
    try:
        tail = url.rstrip("/").split("/")[-1]
        return int(tail)
    except (ValueError, TypeError):
        return None


def _safe_login(author_obj: Optional[Dict[str, Any]]) -> Optional[str]:
    if not author_obj:
        return None
    return author_obj.get("login")


def _label_names(labels_obj: Optional[Dict[str, Any]]) -> List[str]:
    if not labels_obj:
        return []
    nodes = labels_obj.get("nodes") or []
    out: List[str] = []
    for n in nodes:
        name = (n or {}).get("name")
        if name:
            out.append(name)
    return out


def _extract_paths(
    files_obj: Optional[Dict[str, Any]],
) -> Tuple[List[str], bool, Optional[str]]:
    if not files_obj:
        return ([], False, None)
    nodes = files_obj.get("nodes") or []
    paths: List[str] = []
    for n in nodes:
        p = (n or {}).get("path")
        if p:
            paths.append(p)
    page = files_obj.get("pageInfo") or {}
    return (paths, bool(page.get("hasNextPage")), page.get("endCursor"))


def _extract_reviews(
    reviews_obj: Optional[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], bool, Optional[str]]:
    if not reviews_obj:
        return ([], False, None)
    nodes = reviews_obj.get("nodes") or []
    reviews: List[Dict[str, Any]] = []
    for n in nodes:
        if not n:
            continue
        reviews.append(
            {
                "reviewer": _safe_login(n.get("author")),
                "state": n.get("state"),
                "submittedAt": n.get("submittedAt"),
            }
        )
    page = reviews_obj.get("pageInfo") or {}
    return (reviews, bool(page.get("hasNextPage")), page.get("endCursor"))


def paginate_files(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    pr_number: int,
    initial_paths: List[str],
    initial_has_next: bool,
    initial_cursor: Optional[str],
) -> List[str]:
    paths = list(initial_paths)
    has_next = initial_has_next
    cursor = initial_cursor

    while has_next:
        payload = _post_graphql(
            session,
            token,
            PAGINATE_FILES_QUERY,
            {"owner": owner, "repo": repo, "number": pr_number, "after": cursor},
        )
        repo_obj = (payload.get("data") or {}).get("repository") or {}
        pr_obj = repo_obj.get("pullRequest")
        if pr_obj is None:
            raise GitHubGraphQLError(
                f"pullRequest #{pr_number} not found when paginating files (repository may be private or deleted)."
            )
        files_obj = pr_obj.get("files") or {}
        more_paths, has_next, cursor = _extract_paths(files_obj)
        paths.extend(more_paths)

    return sorted(set(paths))


def paginate_reviews(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    pr_number: int,
    initial_reviews: List[Dict[str, Any]],
    initial_has_next: bool,
    initial_cursor: Optional[str],
) -> List[Dict[str, Any]]:
    reviews = list(initial_reviews)
    has_next = initial_has_next
    cursor = initial_cursor

    while has_next:
        payload = _post_graphql(
            session,
            token,
            PAGINATE_REVIEWS_QUERY,
            {"owner": owner, "repo": repo, "number": pr_number, "after": cursor},
        )
        repo_obj = (payload.get("data") or {}).get("repository") or {}
        pr_obj = repo_obj.get("pullRequest")
        if pr_obj is None:
            raise GitHubGraphQLError(
                f"pullRequest #{pr_number} not found when paginating reviews."
            )
        reviews_obj = pr_obj.get("reviews") or {}
        more_reviews, has_next, cursor = _extract_reviews(reviews_obj)
        reviews.extend(more_reviews)

    return [
        {
            "reviewer": r.get("reviewer"),
            "state": r.get("state"),
            "submittedAt": r.get("submittedAt"),
        }
        for r in reviews
    ]


def pull_request_record_from_node(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    node: Dict[str, Any],
) -> Dict[str, Any]:
    pr_number_field = node.get("number")
    pr_title = node.get("title")
    pr_url = node.get("url")
    pr_state = node.get("state")
    is_draft = node.get("isDraft")
    merged_flag = node.get("merged")
    created_at = node.get("createdAt")
    updated_at = node.get("updatedAt")
    closed_at = node.get("closedAt")
    merged_at = node.get("mergedAt")
    merge_commit = node.get("mergeCommit") or {}
    merge_commit_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
    additions = node.get("additions")
    deletions = node.get("deletions")
    changed_files_count = node.get("changedFiles")
    base_ref = node.get("baseRefName")
    head_ref = node.get("headRefName")
    review_decision = node.get("reviewDecision")
    author_login = _safe_login(node.get("author"))
    assignees = _assignee_logins(node.get("assignees"))
    labels = _label_names(node.get("labels"))

    pr_number = _parse_pr_number_from_url(pr_url or "")

    initial_paths, files_has_next, files_cursor = _extract_paths(node.get("files"))
    if pr_number is not None:
        paths = paginate_files(
            session,
            token,
            owner,
            repo,
            pr_number,
            initial_paths=initial_paths,
            initial_has_next=files_has_next,
            initial_cursor=files_cursor,
        )
    else:
        paths = sorted(set(initial_paths))

    initial_reviews, reviews_has_next, reviews_cursor = _extract_reviews(node.get("reviews"))
    if pr_number is not None:
        reviews = paginate_reviews(
            session,
            token,
            owner,
            repo,
            pr_number,
            initial_reviews=initial_reviews,
            initial_has_next=reviews_has_next,
            initial_cursor=reviews_cursor,
        )
    else:
        reviews = [
            {
                "reviewer": r.get("reviewer"),
                "state": r.get("state"),
                "submittedAt": r.get("submittedAt"),
            }
            for r in initial_reviews
        ]

    return {
        "number": pr_number_field,
        "title": pr_title,
        "url": pr_url,
        "state": pr_state,
        "isDraft": is_draft,
        "merged": merged_flag,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "closedAt": closed_at,
        "mergedAt": merged_at,
        "mergeCommitOid": merge_commit_oid,
        "additions": additions,
        "deletions": deletions,
        "changedFiles": changed_files_count,
        "baseRefName": base_ref,
        "headRefName": head_ref,
        "reviewDecision": review_decision,
        "author": author_login,
        "assignees": assignees,
        "labels": labels,
        "files": paths,
        "reviews": reviews,
    }


def fetch_prs_for_single_search_query(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    graphql_query: str,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    after: Optional[str] = None

    while True:
        payload = _post_graphql(
            session, token, SEARCH_PRS_QUERY, {"query": graphql_query, "after": after}
        )
        search = (payload.get("data") or {}).get("search")
        if search is None:
            raise GitHubGraphQLError(
                "GraphQL response missing search data; check query syntax and API access."
            )

        nodes = search.get("nodes") or []
        for node in nodes:
            if not node or node.get("__typename") != "PullRequest":
                continue
            results.append(
                pull_request_record_from_node(session, token, owner, repo, node)
            )

        page = search.get("pageInfo") or {}
        has_next = bool(page.get("hasNextPage"))
        after = page.get("endCursor")

        if not has_next:
            break

    return results


def window_start_date(days: int) -> dt.date:
    """Calendar date at UTC midnight boundary: exactly `days` days before today (UTC)."""
    return utc_today() - dt.timedelta(days=days)


def _pr_sort_key(pr: Dict[str, Any]) -> str:
    return pr.get("mergedAt") or pr.get("closedAt") or pr.get("updatedAt") or ""


def fetch_prs_time_sliced_for_mode(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    days: int,
    chunk_days: int,
    mode: str,
) -> List[Dict[str, Any]]:
    """Fetch PRs for one state category (merged | open | closed unmerged) with 7-day (or custom) chunks."""
    end_date = utc_today()
    start_date = window_start_date(days)
    qualifier = chunk_date_qualifier(mode)

    print(
        f"\n=== State bucket: {mode!r} ===\n"
        f"Date window (UTC): {iso_date(start_date)} .. {iso_date(end_date)} "
        f"({days} days); per-chunk filter: {qualifier}; chunk size = {chunk_days} day(s)."
    )
    if mode == "merged":
        print("(merged: merge date in range)")
    elif mode == "open":
        print("(open: updated in range — still open; may include old PRs with recent activity)")
    else:
        print("(closed: unmerged PRs with close date in range)")

    by_url: Dict[str, Dict[str, Any]] = {}

    for chunk_start, chunk_end in iter_date_chunks(start_date, end_date, chunk_days):
        q = build_chunk_query_for_mode(mode, owner, repo, chunk_start, chunk_end)
        print(
            f"Fetching [{mode}] chunk {qualifier}:{iso_date(chunk_start)}..{iso_date(chunk_end)} …"
        )

        chunk_prs = fetch_prs_for_single_search_query(session, token, owner, repo, q)
        print(f"  → {len(chunk_prs)} PR(s) in this chunk (before dedupe in this bucket).")

        for pr in chunk_prs:
            url = pr.get("url")
            if not url:
                continue
            if url not in by_url:
                by_url[url] = pr

    out = list(by_url.values())
    out.sort(key=_pr_sort_key, reverse=True)
    print(f"Unique PRs in {mode!r} bucket after all chunks: {len(out)}")
    return out


def parse_states_arg(raw: str) -> List[str]:
    normalized = raw.replace(",", " ")
    parts = [p.strip().lower() for p in normalized.split() if p.strip()]
    if not parts:
        raise ValueError("At least one state is required (merged, open, closed).")
    seen: List[str] = []
    for p in parts:
        if p not in VALID_STATE_MODES:
            raise ValueError(
                f"Invalid state {p!r}. Choose from: {', '.join(VALID_STATE_MODES)}"
            )
        if p not in seen:
            seen.append(p)
    return seen


def fetch_prs_time_sliced_multi(
    session: requests.Session,
    token: str,
    owner: str,
    repo: str,
    days: int,
    chunk_days: int,
    modes: List[str],
) -> List[Dict[str, Any]]:
    """Run one or more state buckets and merge into a single list (dedupe by URL)."""
    by_url: Dict[str, Dict[str, Any]] = {}
    for mode in modes:
        for pr in fetch_prs_time_sliced_for_mode(
            session, token, owner, repo, days, chunk_days, mode
        ):
            url = pr.get("url")
            if not url:
                continue
            if url not in by_url:
                by_url[url] = pr
    combined = list(by_url.values())
    combined.sort(key=_pr_sort_key, reverse=True)
    print(f"\nTotal unique PRs across selected buckets {modes!r}: {len(combined)}")
    return combined


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch PR data from a GitHub repo via GraphQL (time-sliced search to avoid the 1,000 result cap). "
            "Use --states to choose merged, open, and/or closed-without-merge."
        )
    )
    parser.add_argument("--owner", default=DEFAULT_OWNER)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=(
            "UTC window length ending today. For merged: merge date in range. "
            "For open: updated in range. For closed: close date in range (unmerged only)."
        ),
    )
    parser.add_argument(
        "--chunk-days",
        type=int,
        default=DEFAULT_CHUNK_DAYS,
        help="Length of each search date window in days (default: 7).",
    )
    parser.add_argument(
        "--states",
        type=str,
        default="merged",
        help=(
            "Comma- or space-separated: merged, open, closed. "
            "\"closed\" means closed without merge. "
            "Examples: --states open,closed  |  Only merged (default): --states merged"
        ),
    )
    parser.add_argument("--out", default="posthog_data.json")
    args = parser.parse_args()

    if args.days < 1:
        print("error: --days must be at least 1", file=sys.stderr)
        return 2
    if args.chunk_days < 1:
        print("error: --chunk-days must be at least 1", file=sys.stderr)
        return 2

    try:
        modes = parse_states_arg(args.states)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print(
            "error: Missing GITHUB_TOKEN or GH_TOKEN. Export a token with read access to the repository.",
            file=sys.stderr,
        )
        return 2

    try:
        with requests.Session() as session:
            data = fetch_prs_time_sliced_multi(
                session=session,
                token=token,
                owner=args.owner,
                repo=args.repo,
                days=args.days,
                chunk_days=args.chunk_days,
                modes=modes,
            )

        output = {
            "repo": f"{args.owner}/{args.repo}",
            "states": modes,
            "days": args.days,
            "chunkDays": args.chunk_days,
            "windowStartUtc": iso_date(window_start_date(args.days)),
            "windowEndUtc": iso_date(utc_today()),
            "generatedAt": utc_now().isoformat(),
            "count": len(data),
            "pullRequests": data,
        }

        try:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(output, f, indent=2, ensure_ascii=False)
                f.write("\n")
        except OSError as e:
            print(f"error: Could not write {args.out}: {e}", file=sys.stderr)
            return 1

        print(f"Wrote {len(data)} PRs to {args.out}")
        return 0

    except GitHubGraphQLError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
