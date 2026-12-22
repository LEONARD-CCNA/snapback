"""What changed between two snapshots, and which snapshots hold a file."""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase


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


@dataclass
class Version:
    """One distinct version of a file, and the snapshots that hold it."""

    path: str
    host: str
    size: int
    mtime_ns: int
    sha256: str
    snapshots: list[dict] = field(default_factory=list)  # oldest first


def find_versions(snaps: list[dict], pattern: str) -> list[Version]:
    """Every version of every file whose name or stored path matches, newest version first within each file.

    A pattern with no slash matches the file's name anywhere; one with a slash matches the whole stored path,
    as for --exclude. Case is ignored, because the person looking has usually forgotten how it was written.
    """
    wanted = pattern.replace("\\", "/").strip("/").lower()
    found: dict[tuple[str, str, str], Version] = {}
    for snap in snaps:
        for e in snap["entries"]:
            if e["type"] != "file":
                continue
            path = e["path"]
            target = path if "/" in wanted else path.rsplit("/", 1)[-1]
            if not fnmatchcase(target.lower(), wanted):
                continue
            key = (snap["host"], path, e["sha256"])
            if key not in found:
                found[key] = Version(path, snap["host"], e["size"], e["mtime_ns"], e["sha256"])
            found[key].snapshots.append(snap)
    versions = sorted(found.values(), key=lambda v: v.snapshots[-1]["time_utc"], reverse=True)
    return sorted(versions, key=lambda v: (v.path, v.host))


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
