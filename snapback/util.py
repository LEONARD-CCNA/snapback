from __future__ import annotations

from datetime import datetime


def size(n: float) -> str:
    """1536 -> '1.5 KB'. Uses 1024 steps, labelled the way Windows Explorer does."""
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "bytes":
                return f"{int(n)} byte" + ("" if int(n) == 1 else "s")
            return f"{n:.1f} {unit}" if n < 10 else f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.0f} TB"


def when(iso: str) -> str:
    """'2026-12-18T02:00:05+03:00' -> '18 Dec 2026 02:00'."""
    return datetime.fromisoformat(iso).strftime("%d %b %Y %H:%M")


def ago(iso: str, now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()
    seconds = (now - datetime.fromisoformat(iso)).total_seconds()
    if seconds < 90:
        return "just now"
    minutes = seconds / 60
    if minutes < 90:
        return f"{minutes:.0f} minutes ago"
    hours = minutes / 60
    if hours < 36:
        return f"{hours:.0f} hours ago"
    days = hours / 24
    return f"{days:.0f} days ago"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n:,} {word if n == 1 else (many or word + 's')}"
