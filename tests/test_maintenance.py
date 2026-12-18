import os
from datetime import datetime, timedelta, timezone

import pytest

from conftest import at, write
from snapback.backup import backup
from snapback.maintenance import check, forget, prune
from snapback.repo import RepoError
from snapback.restore import restore
from snapback.retention import Policy, apply


def fake(day, hour=2, host="fs01", paths=("/srv/share",)):
    t = at(day, hour)
    return {"id": f"{day:04d}{hour:02d}{host}".ljust(32, "0")[:32], "time": t.isoformat(),
            "time_utc": t.astimezone(timezone.utc).isoformat(), "host": host, "paths": list(paths)}


def kept(decisions):
    return {d.snapshot["id"] for d in decisions if d.keep}


# -- retention -----------------------------------------------------------------------


def test_daily_weekly_monthly():
    # One backup a night for 120 nights, 1 Sep to 29 Dec 2026.
    snaps = [fake(d) for d in range(120)]
    decisions = apply(snaps, Policy(daily=7, weekly=4, monthly=6))
    keep = [d for d in decisions if d.keep]
    days = sorted(datetime.fromisoformat(d.snapshot["time"]).date() for d in keep)
    last = datetime.fromisoformat(snaps[-1]["time"]).date()
    assert days[-7:] == [last - timedelta(days=i) for i in range(6, -1, -1)]  # the last 7 nights
    months = {d.month for d in days}
    assert months == {9, 10, 11, 12}  # only 4 months exist, all kept
    # The oldest monthly keeper is the newest backup of September.
    assert days[0] == datetime(2026, 9, 30).date()
    assert len(keep) == len(kept(decisions)) < 7 + 4 + 6
    first_kept = next(d for d in decisions if d.keep)
    assert first_kept.reasons == ["daily 2026-12-29", "weekly 2026-W53", "monthly 2026-12"]


def test_several_backups_a_day_keep_the_newest():
    snaps = [fake(0, h) for h in (2, 10, 14, 23)] + [fake(1, 2)]
    decisions = apply(snaps, Policy(daily=2))
    assert kept(decisions) == {fake(1, 2)["id"], fake(0, 23)["id"]}


def test_keep_last():
    snaps = [fake(d) for d in range(10)]
    decisions = apply(snaps, Policy(last=3))
    assert kept(decisions) == {fake(d)["id"] for d in (7, 8, 9)}
    assert next(d for d in decisions if d.snapshot["id"] == fake(9)["id"]).reasons == ["last 1"]


def test_each_machine_is_judged_separately():
    snaps = [fake(d, host="laptop-grace") for d in range(3)] + [fake(d, host="fs01") for d in range(50, 60)]
    decisions = apply(snaps, Policy(last=2))
    assert len(kept(decisions)) == 4
    assert fake(2, host="laptop-grace")["id"] in kept(decisions)


def test_empty_policy_is_refused():
    with pytest.raises(ValueError, match="at least one"):
        apply([fake(0)], Policy())


# -- forget and prune on a real repository -----------------------------------------------


def nightly(repo, src, nights):
    """Simulate an office share changing a little every night."""
    snaps = []
    for night in range(nights):
        write(src / "daily" / f"sales-{night:03d}.csv", os.urandom(20_000))
        write(src / "ledger.xlsx", os.urandom(30_000))  # rewritten every day
        snaps.append(backup(repo, [src], host="fs01", now=at(night)))
    return snaps


def test_forget_then_prune_frees_space_and_keeps_restores_working(repo, tmp_path):
    src = tmp_path / "src"
    write(src / "handbook.pdf", os.urandom(100_000))
    snaps = nightly(repo, src, 30)
    before = sum(repo.list_objects().values())

    decisions = forget(repo, Policy(daily=7, weekly=2), dry_run=True)
    assert len(repo.list_snapshot_ids()) == 30  # dry run removes nothing
    decisions = forget(repo, Policy(daily=7, weekly=2))
    remaining = repo.list_snapshot_ids()
    assert len(remaining) == len(kept(decisions)) and 7 <= len(remaining) <= 9

    r = prune(repo)
    after = sum(repo.list_objects().values())
    assert r.removed_chunks > 0 and after < before
    assert r.removed_bytes == before - after
    # The old ledger versions are gone, but every sales file and the handbook remain:
    assert check(repo, read_data=True).ok
    latest = repo.resolve("latest")
    res = restore(repo, latest, str(tmp_path / "out"))
    assert res.errors == [] and res.files == 32
    assert prune(repo).removed_chunks == 0  # nothing left to remove


def test_prune_refuses_when_a_snapshot_cant_be_read(repo, tmp_path):
    src = tmp_path / "src"
    snaps = nightly(repo, src, 3)
    p = repo.path / "snapshots" / snaps[0]["id"]
    p.write_bytes(p.read_bytes()[:-5])
    with pytest.raises(RepoError, match="nothing was removed"):
        prune(repo)
    with pytest.raises(RepoError, match="nothing was removed"):
        forget(repo, Policy(last=1))


def test_prune_dry_run_and_leftover_temp_files(repo, tmp_path):
    nightly(repo, tmp_path / "src", 2)
    forget(repo, Policy(last=1))
    leftover = repo.path / "tmp" / "x.tmp"
    leftover.write_bytes(b"x")
    os.utime(leftover, (1, 1))
    dry = prune(repo, dry_run=True)
    assert dry.removed_chunks == 1 and dry.removed_tmp == 1 and leftover.exists()
    real = prune(repo)
    assert real.removed_chunks == 1 and not leftover.exists()


# -- check ----------------------------------------------------------------------------------


def test_check_finds_missing_and_damaged_data(repo, tmp_path):
    src = tmp_path / "src"
    write(src / "a.docx", os.urandom(100_000))
    write(src / "b.docx", os.urandom(100_000))
    snap = backup(repo, [src])
    assert check(repo).ok and check(repo, read_data=True).ok

    a = next(e for e in snap["entries"] if e["path"].endswith("a.docx"))["chunks"][0]
    b = next(e for e in snap["entries"] if e["path"].endswith("b.docx"))["chunks"][0]
    (repo.path / "objects" / a[:2] / a).unlink()
    pb = repo.path / "objects" / b[:2] / b
    pb.write_bytes(pb.read_bytes()[:-1] + b"\x00")

    quick = check(repo)
    assert quick.missing == [a] and quick.damaged == []  # damage needs reading
    full = check(repo, read_data=True)
    assert full.damaged == [b] and not full.ok
    affected = full.affected[snap["id"]]
    assert sorted(p.rsplit("/", 1)[-1] for p in affected) == ["a.docx", "b.docx"]
    state = repo.load_state("last-check")
    assert state["ok"] is False and state["missing"] == 1 and state["damaged"] == 1


def test_check_can_read_a_sample(repo, tmp_path):
    write(tmp_path / "src" / "big.bin", os.urandom(64 * 1024 * 20))
    backup(repo, [tmp_path / "src"])
    r = check(repo, read_data=True, percent=25, seed=1)
    assert r.chunks_used == 20 and r.chunks_read == 5 and r.ok
    assert repo.load_state("last-check")["percent"] == 25
