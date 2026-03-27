import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def calculate_impact_scores(
    raw_data_filepath: str,
    *,
    as_of: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """
    Score each user from user_activity-style JSON.

    as_of: reference instant for recency decay (default: current UTC time).
    """
    with open(raw_data_filepath, "r", encoding="utf-8") as f:
        engineers_data = json.load(f)

    current_time = as_of if as_of is not None else datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    leaderboard: List[Dict[str, Any]] = []

    for username, data in engineers_data.items():
        metrics: Dict[str, Any] = {
            "Username": username,
            "Total_Impact_Score": 0,
            "Merged_PRs": 0,
            "Core_PRs": 0,
            "Reviews_Done": 0,
            "Rigorous_Reviews": 0,
            "Author_Points": 0.0,
            "Reviewer_Points": 0.0,
            "Total_Turnaround_Hours": 0.0,
        }

        for pr in data.get("authored_prs", []):
            metrics["Merged_PRs"] += 1
            pr_score = 5.0

            if pr["type"] == "feature":
                pr_score += 3
            elif pr["type"] == "fix":
                pr_score += 2
            else:
                pr_score += 1

            if pr.get("is_core"):
                pr_score += 5
                metrics["Core_PRs"] += 1

            if pr.get("end_time") and pr.get("start_time"):
                try:
                    end_dt = datetime.fromisoformat(
                        pr["end_time"].replace("Z", "+00:00")
                    )
                    start_dt = datetime.fromisoformat(
                        pr["start_time"].replace("Z", "+00:00")
                    )
                    hours_taken = (end_dt - start_dt).total_seconds() / 3600.0
                    metrics["Total_Turnaround_Hours"] += hours_taken

                    days_ago = max(0, (current_time - end_dt).days)
                    recency_multiplier = max(0.5, 1.0 - (days_ago / 90) * 0.5)
                    pr_score = pr_score * recency_multiplier
                except (ValueError, TypeError):
                    pass

            metrics["Author_Points"] += pr_score

        for review in data.get("reviewed_prs", []):
            metrics["Reviews_Done"] += 1
            state = review.get("state")

            if state == "CHANGES_REQUESTED":
                metrics["Reviewer_Points"] += 4
                metrics["Rigorous_Reviews"] += 1
            elif state == "APPROVED":
                metrics["Reviewer_Points"] += 2
            elif state == "COMMENTED":
                metrics["Reviewer_Points"] += 1

        metrics["Avg_Turnaround_Hours"] = (
            round(metrics["Total_Turnaround_Hours"] / metrics["Merged_PRs"], 2)
            if metrics["Merged_PRs"] > 0
            else 0.0
        )
        metrics["Total_Turnaround_Hours"] = round(
            metrics["Total_Turnaround_Hours"], 2
        )
        metrics["Author_Points"] = round(metrics["Author_Points"], 2)
        metrics["Reviewer_Points"] = round(metrics["Reviewer_Points"], 2)
        metrics["Total_Impact_Score"] = round(
            metrics["Author_Points"] + metrics["Reviewer_Points"], 2
        )

        if metrics["Total_Impact_Score"] > 0:
            leaderboard.append(metrics)

    leaderboard.sort(key=lambda m: m["Total_Impact_Score"], reverse=True)
    return leaderboard


if __name__ == "__main__":
    import sys

    path = sys.argv[1] if len(sys.argv) > 1 else "user_activity.json"
    for row in calculate_impact_scores(path)[:10]:
        print(row)
