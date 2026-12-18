"""What changed between two snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Diff:
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    metadata: list[str] = field(default_factory=list)  # same contents, new permissions or time
    added_bytes: int = 0
    removed_bytes: int = 0


def _same_content(a: dict, b: dict) -> bool:
    if a["type"] != b["type"]:
        return False
    if a["type"] == "file":
        return a["sha256"] == b["sha256"]
    if a["type"] == "symlink":
        return a["target"] == b["target"]
    return True


def diff(old: dict, new: dict) -> Diff:
    before = {e["path"]: e for e in old["entries"]}
    after = {e["path"]: e for e in new["entries"]}
    d = Diff()
    for path in sorted(after.keys() - before.keys()):
        d.added.append(path)
        d.added_bytes += after[path].get("size", 0)
    for path in sorted(before.keys() - after.keys()):
        d.removed.append(path)
        d.removed_bytes += before[path].get("size", 0)
    for path in sorted(before.keys() & after.keys()):
        a, b = before[path], after[path]
        if not _same_content(a, b):
            d.changed.append(path)
        elif a["type"] != "dir" and (a.get("mode") != b.get("mode") or a["mtime_ns"] != b["mtime_ns"]):
            d.metadata.append(path)
    return d
