"""Decides when a game's progress is worth a post."""

from __future__ import annotations

from progress import STATUSES, Project, game_of

MILESTONES = (10, 25, 50, 75, 90, 100)
STEP = 0.5  # percentage points a game must gain before an ordinary update mentions it
QUIET_SECONDS = 86400  # ordinary updates come at most once a day; milestones don't wait


def baseline(projects: list[Project]) -> dict[str, float]:
    return {p.id: p.percent for p in projects if p.percent is not None and not p.snapshot}


def news(projects: list[Project], seen: dict[str, float], since_last_post: float, statuses: dict[str, str]) -> tuple[list[str], dict[str, float]]:
    """Lines to post (maybe none) and what counts as announced afterwards.

    `seen` only ever goes up: a project's number can dip when it recounts its code, and climbing back
    to where it was is not news.
    """
    now = baseline(projects)
    after = dict(seen)
    gained, milestones = [], {}
    for p in projects:
        if p.id not in now:
            continue
        if p.id not in seen:
            after[p.id] = now[p.id]  # a newly listed project: start from here
            continue
        if passed := [m for m in MILESTONES if seen[p.id] < m <= now[p.id]]:
            milestones[p.id] = passed[-1]
        if now[p.id] - seen[p.id] >= STEP or p.id in milestones:
            gained.append(p)
    if not milestones and since_last_post < QUIET_SECONDS:
        gained = []
    lines = []
    for p in gained:
        text = f"**{p.name}:** {seen[p.id]:.2f}% → **{now[p.id]:.2f}%**"
        if p.id in milestones:
            text = f"🎉 {text}, fully decompiled!" if milestones[p.id] == 100 else f"🎉 {text}, past {milestones[p.id]}%"
        if status := statuses.get(game_of(p)):
            text += f"\n-# {STATUSES[status]}"
        lines.append(text)
        after[p.id] = now[p.id]
    return lines, after
