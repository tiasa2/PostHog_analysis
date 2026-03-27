#!/usr/bin/env python3
"""Build a JSON leaderboard from user_activity.json using scoring.calculate_impact_scores."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from scoring import calculate_impact_scores


def parse_as_of(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = raw.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def add_ranks(leaderboard: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ranked: List[Dict[str, Any]] = []
    for i, row in enumerate(leaderboard, start=1):
        ranked.append({**row, "rank": i})
    return ranked


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compute impact scores from user_activity.json and write JSON."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=Path("user_activity.json"),
        help="Path to user_activity.json (default: user_activity.json)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("user_impact_scores.json"),
        help="Output JSON path (default: user_impact_scores.json)",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help=(
            "ISO-8601 instant for recency decay (e.g. 2026-03-26 or 2026-03-26T00:00:00+00:00). "
            "Default: current UTC time."
        ),
    )
    args = parser.parse_args()

    if not args.input.exists():
        print(f"error: not found: {args.input}", file=sys.stderr)
        return 2

    as_of = parse_as_of(args.as_of)
    reference_utc = as_of if as_of is not None else datetime.now(timezone.utc)
    leaderboard = calculate_impact_scores(str(args.input), as_of=reference_utc)
    ranked = add_ranks(leaderboard)

    payload = {
        "source": str(args.input.resolve()),
        "as_of_utc": reference_utc.isoformat(),
        "count": len(ranked),
        "leaderboard": ranked,
    }

    try:
        args.out.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    except OSError as e:
        print(f"error: cannot write {args.out}: {e}", file=sys.stderr)
        return 1

    print(f"Wrote {len(ranked)} scored users to {args.out}")
    if ranked:
        top = ranked[0]
        print(
            f"Top: {top.get('Username')} "
            f"(total={top.get('Total_Impact_Score')}, "
            f"merged={top.get('Merged_PRs')}, reviews={top.get('Reviews_Done')})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
