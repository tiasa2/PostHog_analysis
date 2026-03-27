"""
Engineering impact dashboard — load user_impact_scores.json and explore with Streamlit.

Run: streamlit run dashboard.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

POSTHOG_ORANGE = "#F54E00"
POSTHOG_BLACK = "#000000"
POSTHOG_GRAY = "#1D1D1D"
ACCENT_MUTED = "#E8E8E8"


def _default_json_path() -> Path:
    return Path(__file__).resolve().parent / "user_impact_scores.json"


def load_leaderboard(path: Path) -> tuple[dict, List[Dict[str, Any]]]:
    with path.open(encoding="utf-8") as f:
        payload = json.load(f)
    rows = payload.get("leaderboard") or []
    if not isinstance(rows, list):
        raise ValueError("Invalid JSON: expected 'leaderboard' list")
    return payload, rows


def is_automation_account(username: str) -> bool:
    u = username.lower()
    if "copilot" in u or "dependabot" in u or "greptile" in u:
        return True
    if u.endswith("[bot]") or "-app" in u:
        return True
    if u in ("github-actions", "github-actions[bot]"):
        return True
    return False


def classify_persona(row: Dict[str, Any], top5: List[Dict[str, Any]]) -> tuple[str, str]:
    """
    Return (short_label, one_line_blurb).
    """
    user = row.get("Username", "")
    ap = float(row.get("Author_Points") or 0)
    rp = float(row.get("Reviewer_Points") or 0)
    total = ap + rp
    rev_share = (rp / total) if total > 0 else 0.0
    merged = int(row.get("Merged_PRs") or 0)
    rigorous = int(row.get("Rigorous_Reviews") or 0)
    reviews_done = int(row.get("Reviews_Done") or 0)
    core = int(row.get("Core_PRs") or 0)

    max_merged_top5 = max(int(r.get("Merged_PRs") or 0) for r in top5) if top5 else merged
    max_rev_top5 = max(int(r.get("Reviews_Done") or 0) for r in top5) if top5 else reviews_done

    if merged == 0 and rp > 0:
        return (
            "Review Powerhouse",
            "Review-only signal in this window — drives unblock via reviews.",
        )
    if rev_share >= 0.52 and reviews_done >= max_rev_top5 * 0.85:
        return (
            "Review Powerhouse",
            "Reviewer points dominate — keeps the queue moving.",
        )
    if merged >= max_merged_top5 * 0.92 and ap >= rp * 1.05:
        return (
            "Velocity King",
            "Very high merge volume with author-led impact.",
        )
    if core >= 15 and merged > 0 and (core / merged) >= 0.12:
        return (
            "Core Infrastructure Champion",
            "Strong share of core-path PRs among merges.",
        )
    if rigorous >= 5 and (rigorous / max(reviews_done, 1)) >= 0.05:
        return (
            "Quality Gatekeeper",
            "Notable CHANGES_REQUESTED — pushes rigor on reviews.",
        )
    if ap >= rp * 1.15 and merged > 40:
        return (
            "Shipping Machine",
            "Author-weighted impact with steady merge cadence.",
        )
    return (
        "Balanced Contributor",
        "Healthy mix of shipping and reviewing.",
    )


def turnaround_bar_figure(row: Dict[str, Any]) -> go.Figure:
    ap = float(row.get("Author_Points") or 0)
    rp = float(row.get("Reviewer_Points") or 0)
    fig = go.Figure(
        data=[
            go.Bar(
                name="Author_Points",
                x=["Contribution"],
                y=[ap],
                marker_color=POSTHOG_ORANGE,
                text=[f"{ap:.1f}"],
                textposition="outside",
            ),
            go.Bar(
                name="Reviewer_Points",
                x=["Contribution"],
                y=[rp],
                marker_color=POSTHOG_BLACK,
                text=[f"{rp:.1f}"],
                textposition="outside",
            ),
        ]
    )
    fig.update_layout(
        barmode="group",
        height=280,
        margin=dict(l=20, r=20, t=40, b=40),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=POSTHOG_BLACK, size=12),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="center", x=0.5),
        yaxis=dict(title="Points", gridcolor=ACCENT_MUTED),
    )
    return fig


def impact_bar_top5(top5: List[Dict[str, Any]]) -> go.Figure:
    names = [r["Username"] for r in top5]
    scores = [float(r["Total_Impact_Score"]) for r in top5]
    fig = go.Figure(
        data=[
            go.Bar(
                x=names,
                y=scores,
                marker_color=POSTHOG_ORANGE,
                text=[f"{s:.1f}" for s in scores],
                textposition="outside",
            )
        ]
    )
    fig.update_layout(
        title=dict(text="Top 5 — Total impact score", font=dict(color=POSTHOG_BLACK, size=18)),
        height=420,
        margin=dict(l=40, r=20, t=60, b=80),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color=POSTHOG_BLACK),
        xaxis=dict(title="", tickangle=-25),
        yaxis=dict(title="Score", gridcolor=ACCENT_MUTED),
        showlegend=False,
    )
    return fig


def main() -> None:
    st.set_page_config(
        page_title="PostHog Engineering Impact",
        page_icon="🦔",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    st.markdown(
        f"""
        <style>
            .block-container {{ padding-top: 1.2rem; padding-bottom: 2rem; max-width: 1200px; }}
            h1 {{ color: {POSTHOG_BLACK}; font-weight: 700; letter-spacing: -0.02em; }}
            h2, h3 {{ color: {POSTHOG_GRAY}; font-weight: 600; }}
            div[data-testid="stMetricValue"] {{ color: {POSTHOG_ORANGE} !important; font-weight: 700; }}
            div[data-testid="stMetricLabel"] {{ color: {POSTHOG_GRAY} !important; }}
            [data-testid="stSidebar"] {{ background-color: #FAFAFA; }}
        </style>
        """,
        unsafe_allow_html=True,
    )

    st.title("Engineering impact")
    st.caption("Leader view · merged PRs, reviews, and turnaround — PostHog style")

    with st.expander("📊 How is Impact Calculated?"):
        st.markdown(
            r"""
### 📊 How is Impact Calculated?

To avoid vanity metrics like "lines of code" or raw commit counts, this dashboard calculates a **Multi-Dimensional Impact Score** based on the last 90 days of GitHub activity.

The score assumes that a highly impactful engineer does two things: they **ship complex, high-value code** (The Closer), and they **unblock their teammates** (The Enabler).

The **Total Impact Score** is the sum of **Author Points** and **Reviewer Points**, calculated using the following evidence-based axes:

#### 1. Delivery & Complexity (Author Points)
Points are strictly awarded for **Merged PRs** (abandoned or open PRs do not grant author points).
* **Base Velocity:** `+5 points` for every merged PR.
* **Quality / PR Type:** PRs are parsed by title to reward user-facing value and technical debt reduction:
  * `Feature` (feat): `+3 points`
  * `Fix` (fix): `+2 points`
  * `Chore` (chore/other): `+1 point`
* **Complexity (Blast Radius):** If a PR touches critical infrastructure or high-risk paths (e.g., `posthog/api`, `plugin-server`, or labels containing `core`), it receives a `+5 point` specialist bonus.
* **Recency Decay:** To ensure the leaderboard reflects current impact, Author Points are multiplied by a time-decay factor. A PR merged today retains **100%** of its value, scaling down linearly to **50%** for a PR merged 90 days ago.

#### 2. Team Enablement (Reviewer Points)
Engineering velocity relies heavily on the "Review Bridge." Reviewers are rewarded for their thoroughness on *all* PRs (Open, Closed, or Merged).
* **The Gatekeeper (`CHANGES_REQUESTED`):** `+4 points`. The highest value is given to reviewers who catch bugs, enforce architectural standards, and maintain codebase quality before a merge.
* **The Unblocker (`APPROVED`):** `+2 points`. Verifying code and unblocking teammates to keep the pipeline moving.
* **The Context Provider (`COMMENTED`):** `+1 point`. Chiming in with helpful context or minor suggestions without officially approving or blocking.

#### 3. Contextual Metrics (Velocity)
While not directly added to the points formula, the dashboard also tracks **Average Turnaround Time** (hours from PR creation to merge) to provide leaders with a clear picture of an engineer's delivery speed.
"""
        )

    default_path = _default_json_path()
    with st.sidebar:
        st.header("Data")
        json_path = st.text_input(
            "Path to user_impact_scores.json",
            value=str(default_path),
        )
        path = Path(json_path).expanduser()
        st.header("Filters")
        exclude_bots = st.checkbox("Exclude automation accounts", value=True)
        st.markdown(
            "Show engineers who **merge** in under **X** hours "
            "(avg open→merge). Review-only profiles stay visible."
        )

    try:
        meta, rows = load_leaderboard(path)
    except FileNotFoundError:
        st.error(f"File not found: {path}")
        st.stop()
    except (json.JSONDecodeError, ValueError) as e:
        st.error(f"Could not load leaderboard: {e}")
        st.stop()

    df = pd.DataFrame(rows)
    if df.empty:
        st.warning("No rows in leaderboard.")
        st.stop()

    if exclude_bots and "Username" in df.columns:
        mask = ~df["Username"].astype(str).map(is_automation_account)
        df_human = df[mask].copy()
    else:
        df_human = df.copy()

    total_merged = int(df_human["Merged_PRs"].sum())
    total_reviews = int(df_human["Reviews_Done"].sum())
    tt_hours = float(df_human["Total_Turnaround_Hours"].sum())
    merged_denom = int(df_human["Merged_PRs"].sum())
    team_avg_turnaround = (tt_hours / merged_denom) if merged_denom > 0 else 0.0

    turnaround_series = df_human.loc[df_human["Merged_PRs"] > 0, "Avg_Turnaround_Hours"]
    max_observed = float(turnaround_series.max()) if len(turnaround_series) else 200.0
    slider_max = max(24.0, min(max_observed * 1.1, 500.0))

    with st.sidebar:
        max_turnaround_h = st.slider(
            "Max avg turnaround (hours)",
            min_value=1.0,
            max_value=float(slider_max),
            value=min(72.0, float(slider_max)),
            step=1.0,
            help="Keep rows with no merges, or Avg_Turnaround_Hours ≤ this value.",
        )
        st.caption(f"Dataset `as_of`: **{meta.get('as_of_utc', '—')}**")

    filt = (df_human["Merged_PRs"] == 0) | (
        df_human["Avg_Turnaround_Hours"] <= max_turnaround_h
    )
    df_show = df_human.loc[filt].sort_values(
        "Total_Impact_Score", ascending=False
    ).reset_index(drop=True)

    c1, c2, c3 = st.columns(3)
    with c1:
        st.metric("Total PRs merged (team)", f"{total_merged:,}")
    with c2:
        st.metric("Total reviews done (team)", f"{total_reviews:,}")
    with c3:
        st.metric(
            "Avg turnaround (team)",
            f"{team_avg_turnaround:.1f} h",
            help="Σ turnaround hours ÷ Σ merged PRs (human subset)",
        )

    st.plotly_chart(impact_bar_top5(df_show.head(5).to_dict("records")), use_container_width=True)

    st.subheader("Top 5 (after filters)")
    top5 = df_show.head(5).copy()
    top5.insert(0, "#", range(1, len(top5) + 1))
    display_cols = [
        "#",
        "Username",
        "Total_Impact_Score",
        "Merged_PRs",
        "Reviews_Done",
        "Author_Points",
        "Reviewer_Points",
        "Avg_Turnaround_Hours",
        "Core_PRs",
    ]
    avail = [c for c in display_cols if c in top5.columns]
    st.dataframe(
        top5[avail].assign(
            Total_Impact_Score=top5["Total_Impact_Score"].round(2),
            Author_Points=top5["Author_Points"].round(2),
            Reviewer_Points=top5["Reviewer_Points"].round(2),
            Avg_Turnaround_Hours=top5["Avg_Turnaround_Hours"].round(2),
        ),
        hide_index=True,
        use_container_width=True,
    )

    st.markdown("---")
    st.subheader("Contribution profiles — why they rank")

    top5_records = top5.drop(columns=["#"], errors="ignore").to_dict("records")
    for i, row in enumerate(top5_records):
        label, blurb = classify_persona(row, top5_records)
        merged_n = int(row.get("Merged_PRs") or 0)
        avg_h = float(row.get("Avg_Turnaround_Hours") or 0)
        speed_note = (
            f"**{avg_h:.1f} h** avg open→merge across **{merged_n}** merged PRs."
            if merged_n > 0
            else "**Review-only** in this window (no merge avg)."
        )

        with st.container():
            st.markdown(
                f"#### `{row['Username']}` — _{label}_"
            )
            st.markdown(f"*{blurb}*")
            col_a, col_b = st.columns((1, 1))
            with col_a:
                st.plotly_chart(turnaround_bar_figure(row), use_container_width=True)
            with col_b:
                st.markdown("##### Speed")
                st.markdown(speed_note)
                st.markdown(
                    f"**Impact:** {float(row['Total_Impact_Score']):.1f} · "
                    f"**Reviews:** {int(row['Reviews_Done'])} · "
                    f"**Rigorous:** {int(row.get('Rigorous_Reviews') or 0)}"
                )
        if i < len(top5_records) - 1:
            st.markdown("")

    with st.expander("Full filtered ranking"):
        st.dataframe(df_show, hide_index=True, use_container_width=True)


if __name__ == "__main__":
    main()
