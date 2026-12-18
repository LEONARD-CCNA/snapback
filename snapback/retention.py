"""Which snapshots to keep: the newest few, then one per day, week, month and year.

Snapshots are grouped by machine and by the set of folders backed up, and
each group is judged on its own, so a rule never deletes one machine's only
backup because another machine backed up more recently.

For each rule, walking from newest to oldest, the first snapshot seen in
each new hour, day, week, month or year is kept, until the rule's count of
periods is used up. A snapshot is kept if any rule keeps it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

RULES = ("last", "hourly", "daily", "weekly", "monthly", "yearly")


@dataclass
class Policy:
    last: int = 0
    hourly: int = 0
    daily: int = 0
    weekly: int = 0
    monthly: int = 0
    yearly: int = 0

    def empty(self) -> bool:
        return not any(getattr(self, r) for r in RULES)

    def describe(self) -> str:
        words = {
            "last": "the last {}",
            "hourly": "{} hourly",
            "daily": "{} daily",
            "weekly": "{} weekly",
            "monthly": "{} monthly",
            "yearly": "{} yearly",
        }
        parts = [words[r].format(getattr(self, r)) for r in RULES if getattr(self, r)]
        return "keep " + ", ".join(parts) if parts else "keep nothing"


def period(rule: str, when: datetime, snap_id: str) -> str:
    if rule == "last":
        return snap_id
    if rule == "hourly":
        return when.strftime("%Y-%m-%d %H:00")
    if rule == "daily":
        return when.strftime("%Y-%m-%d")
    if rule == "weekly":
        year, week, _ = when.isocalendar()
        return f"{year}-W{week:02d}"
    if rule == "monthly":
        return when.strftime("%Y-%m")
    return when.strftime("%Y")


@dataclass
class Decision:
    snapshot: dict
    keep: bool
    reasons: list[str] = field(default_factory=list)


def group_key(snap: dict) -> tuple:
    return (snap["host"], tuple(sorted(snap["paths"])))


def apply(snapshots: list[dict], policy: Policy) -> list[Decision]:
    """Decide for every snapshot. Returned newest first within each group."""
    if policy.empty():
        raise ValueError("a retention policy needs at least one --keep rule")
    groups: dict[tuple, list[dict]] = {}
    for snap in snapshots:
        groups.setdefault(group_key(snap), []).append(snap)

    decisions = []
    for key in sorted(groups):
        snaps = sorted(groups[key], key=lambda s: (s["time_utc"], s["id"]), reverse=True)
        reasons: dict[str, list[str]] = {s["id"]: [] for s in snaps}
        for rule in RULES:
            wanted = getattr(policy, rule)
            if not wanted:
                continue
            seen: list[str] = []
            for snap in snaps:
                when = datetime.fromisoformat(snap["time"])
                p = period(rule, when, snap["id"])
                if p in seen:
                    continue
                if len(seen) >= wanted:
                    break
                seen.append(p)
                label = f"last {len(seen)}" if rule == "last" else f"{rule} {p}"
                reasons[snap["id"]].append(label)
        for snap in snaps:
            decisions.append(Decision(snap, bool(reasons[snap["id"]]), reasons[snap["id"]]))
    return decisions
