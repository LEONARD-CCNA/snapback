"""Forgetting old snapshots, removing unused data, and checking the repository."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime

from .repo import ObjectError, RepoError, Repository
from .retention import Decision, Policy, apply


# -- forget ---------------------------------------------------------------------


def forget(repo: Repository, policy: Policy, dry_run: bool = False) -> list[Decision]:
    with repo.lock(exclusive=True, purpose="forget"):
        snaps, problems = repo.load_snapshots()
        if problems:
            raise RepoError(
                "some snapshots can't be read, so nothing was removed: " + "; ".join(problems)
                + ". Run `snapback check`."
            )
        decisions = apply(snaps, policy)
        if not dry_run:
            for d in decisions:
                if not d.keep:
                    repo.delete_snapshot(d.snapshot["id"])
        return decisions


# -- prune ----------------------------------------------------------------------


@dataclass
class PruneResult:
    snapshots: int
    used_chunks: int
    removed_chunks: int
    removed_bytes: int
    removed_tmp: int
    dry_run: bool


def prune(repo: Repository, dry_run: bool = False) -> PruneResult:
    """Delete chunks no snapshot uses.

    Takes the repository's exclusive lock, so no backup can be adding chunks
    at the same time, and refuses to run if any snapshot can't be read,
    because it can't know which chunks that snapshot needs.
    """
    with repo.lock(exclusive=True, purpose="prune"):
        snaps, problems = repo.load_snapshots()
        if problems:
            raise RepoError(
                "some snapshots can't be read, so nothing was removed: " + "; ".join(problems)
                + ". Run `snapback check`."
            )
        used = {c for s in snaps for e in s["entries"] if e["type"] == "file" for c in e["chunks"]}
        stored = repo.list_objects()
        unused = [oid for oid in stored if oid not in used]
        removed_bytes = sum(stored[oid] for oid in unused)
        tmp = repo.stale_tmp_files()
        if not dry_run:
            for oid in unused:
                repo.delete_object(oid)
            for p in tmp:
                p.unlink(missing_ok=True)
        return PruneResult(len(snaps), len(used), len(unused), removed_bytes, len(tmp), dry_run)


# -- check ----------------------------------------------------------------------


@dataclass
class CheckResult:
    snapshots: int = 0
    files: int = 0
    chunks_used: int = 0
    chunks_read: int = 0
    read_data: bool = False
    percent: float = 100.0
    bad_snapshots: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    damaged: list[str] = field(default_factory=list)
    affected: dict[str, list[str]] = field(default_factory=dict)  # "snapshot id" -> damaged files
    unused_chunks: int = 0
    stale_tmp: int = 0

    @property
    def ok(self) -> bool:
        return not (self.bad_snapshots or self.missing or self.damaged)

    def summary(self, now: datetime | None = None) -> dict:
        return {
            "time": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
            "ok": self.ok,
            "read_data": self.read_data,
            "percent": self.percent,
            "snapshots": self.snapshots,
            "chunks_used": self.chunks_used,
            "chunks_read": self.chunks_read,
            "bad_snapshots": len(self.bad_snapshots),
            "missing": len(self.missing),
            "damaged": len(self.damaged),
            "affected_files": sum(len(v) for v in self.affected.values()),
        }


def check(repo: Repository, read_data: bool = False, percent: float = 100.0, seed=None,
          now: datetime | None = None) -> CheckResult:
    """Check that every snapshot can be read and every chunk it needs is there.

    With read_data, chunks are also decrypted and their contents compared
    with their names, which finds damage on the disk. `percent` reads only a
    random share of the chunks each time, so a large repository can be fully
    covered by checks spread over several nights.
    """
    res = CheckResult(read_data=read_data, percent=percent if read_data else 0.0)
    with repo.lock(exclusive=False, purpose="check"):
        snaps, res.bad_snapshots = repo.load_snapshots()
        res.snapshots = len(snaps)
        users: dict[str, list[tuple[str, str]]] = {}
        for s in snaps:
            for e in s["entries"]:
                if e["type"] != "file":
                    continue
                res.files += 1
                for c in e["chunks"]:
                    users.setdefault(c, []).append((s["id"], e["path"]))
        res.chunks_used = len(users)
        stored = repo.list_objects()
        res.unused_chunks = sum(1 for oid in stored if oid not in users)
        res.stale_tmp = len(repo.stale_tmp_files())

        bad: list[str] = sorted(oid for oid in users if oid not in stored)
        res.missing = list(bad)
        if read_data:
            present = sorted(oid for oid in users if oid in stored)
            if percent < 100:
                rng = random.Random(seed)
                count = max(1, round(len(present) * percent / 100)) if present else 0
                present = rng.sample(present, count)
            for oid in present:
                res.chunks_read += 1
                try:
                    repo.get_object(oid)
                except ObjectError:
                    res.damaged.append(oid)
                    bad.append(oid)

        for oid in bad:
            for snap_id, path in users[oid]:
                files = res.affected.setdefault(snap_id, [])
                if path not in files:
                    files.append(path)

    repo.save_state("last-check", res.summary(now))
    return res
