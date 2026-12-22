import os
from datetime import timedelta

import pytest

from conftest import at, write
from snapback.backup import BackupError, backup, matches, source_key
from snapback.diff import find_versions


def entries(snap):
    return {e["path"].split("/src/", 1)[-1] if "/src/" in e["path"] else e["path"]: e for e in snap["entries"]}


@pytest.fixture
def src(tmp_path):
    root = tmp_path / "src"
    write(root / "Finance" / "budget.xlsx", b"budget" * 1000)
    write(root / "Finance" / "Q3 report.pdf", os.urandom(200_000))
    write(root / "Sales" / "leads.csv", "name,phone\n")
    write(root / "Sales" / "~$leads.csv", "office lock file")
    write(root / "Sales" / "cache" / "thumb.db", "junk")
    write(root / "empty.txt", b"")
    (root / "Empty folder").mkdir()
    return root


def test_source_keys():
    assert source_key("/home/grace/Documents", windows=False) == "home/grace/Documents"
    assert source_key("/srv/odd\\name", windows=False) == "srv/odd\\name"
    assert source_key("/", windows=False) == ""
    assert source_key("C:\\Users\\grace\\Documents", windows=True) == "C/Users/grace/Documents"
    assert source_key("\\\\fs01\\share\\Finance", windows=True) == "fs01/share/Finance"


def test_exclude_patterns():
    assert matches(["*.tmp"], "a/b/x.tmp", "x.tmp")
    assert matches(["~$*"], "a/~$leads.csv", "~$leads.csv")
    assert matches(["home/*/Downloads"], "home/grace/Downloads", "Downloads")
    assert not matches(["home/*/Downloads"], "srv/home/grace/Downloads", "Downloads")
    assert not matches(["*.tmp"], "a/tmp/x.txt", "x.txt")


def test_first_backup_records_everything(repo, src):
    snap = backup(repo, [src], excludes=["~$*", "cache"], host="fs01")
    e = entries(snap)
    assert set(e) >= {"Finance/budget.xlsx", "Finance/Q3 report.pdf", "Sales/leads.csv", "empty.txt", "Empty folder"}
    assert "Sales/~$leads.csv" not in e and "Sales/cache" not in e and "Sales/cache/thumb.db" not in e
    assert e["empty.txt"]["chunks"] == [] and e["empty.txt"]["size"] == 0
    assert e["Empty folder"]["type"] == "dir"
    s = snap["stats"]
    assert s["files"] == 4 and s["unchanged_files"] == 0 and snap["host"] == "fs01"
    assert s["size"] == 6000 + 200_000 + len("name,phone\n")
    assert snap["paths"] == [str(src)] and snap["parent"] is None and snap["warnings"] == []


def test_second_backup_reads_only_what_changed(repo, src):
    first = backup(repo, [src])
    second = backup(repo, [src])
    assert second["parent"] == first["id"]
    assert second["stats"]["unchanged_files"] == second["stats"]["files"]
    assert second["stats"]["read_bytes"] == 0 and second["stats"]["new_data"] == 0

    write(src / "Sales" / "leads.csv", "name,phone\nWanjiru,0712\n")
    third = backup(repo, [src])
    assert third["stats"]["read_bytes"] == len("name,phone\nWanjiru,0712\n")
    assert third["stats"]["unchanged_files"] == third["stats"]["files"] - 1


def test_force_reads_everything_but_stores_nothing_new(repo, src):
    backup(repo, [src])
    again = backup(repo, [src], force=True)
    assert again["stats"]["unchanged_files"] == 0
    assert again["stats"]["read_bytes"] > 0 and again["stats"]["new_data"] == 0


def test_growing_file_only_adds_its_new_chunks(repo, tmp_path):
    big = write(tmp_path / "src" / "mail.pst", os.urandom(64 * 1024 * 3))
    backup(repo, [tmp_path / "src"])
    with open(big, "ab") as f:
        f.write(os.urandom(1000))
    snap = backup(repo, [tmp_path / "src"])
    assert snap["stats"]["new_chunks"] == 1  # three unchanged 64 KiB chunks reused
    assert snap["stats"]["new_data"] == 1000


def test_duplicate_files_are_stored_once(repo, tmp_path):
    payload = os.urandom(100_000)
    for who in ("grace", "brian", "faith"):
        write(tmp_path / "src" / who / "handbook.pdf", payload)
    snap = backup(repo, [tmp_path / "src"])
    assert snap["stats"]["size"] == 300_000
    assert snap["stats"]["new_data"] == 100_000


def test_repository_inside_a_source_is_skipped(tmp_path):
    from conftest import FAST_KDF
    from snapback.repo import Repository

    write(tmp_path / "data" / "a.txt", "a")
    inner = Repository.init(tmp_path / "data" / "backups", "pw", kdf=FAST_KDF)
    snap = backup(inner, [tmp_path / "data"])
    assert not any("backups" in e["path"] for e in snap["entries"])


@pytest.mark.skipif(os.name != "posix", reason="symbolic links need extra rights on Windows")
def test_links_are_recorded_not_followed(repo, tmp_path):
    write(tmp_path / "outside" / "secret.txt", "not part of the backup")
    write(tmp_path / "src" / "a.txt", "a")
    os.symlink(tmp_path / "outside", tmp_path / "src" / "shortcut")
    snap = backup(repo, [tmp_path / "src"])
    e = entries(snap)
    assert e["shortcut"]["type"] == "symlink"
    assert not any("secret" in p for p in e)


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="needs Linux permissions and a user other than root")
def test_unreadable_files_are_skipped_with_a_warning(repo, src):
    locked = src / "Finance" / "budget.xlsx"
    locked.chmod(0)
    try:
        snap = backup(repo, [src])
    finally:
        locked.chmod(0o644)
    assert "Finance/budget.xlsx" not in entries(snap)
    assert any("budget.xlsx: skipped, permission denied" in w for w in snap["warnings"])
    assert snap["stats"]["files"] == 5 and snap["stats"]["skipped"] == 1  # the other five are backed up


def test_file_changing_during_backup_is_flagged(repo, tmp_path, monkeypatch):
    f = write(tmp_path / "src" / "app.log", "line\n" * 100)
    real_put = repo.put_object

    def put_and_append(data):
        # Something keeps writing to the log: each time the start of the
        # file is read, another line is added.
        if data.startswith(b"line"):
            with open(f, "a") as log:
                log.write("another line\n")
        return real_put(data)

    monkeypatch.setattr(repo, "put_object", put_and_append)
    snap = backup(repo, [tmp_path / "src"])
    assert any("changed while it was being read" in w for w in snap["warnings"])
    assert entries(snap)["app.log"]["size"] > 0


def test_bad_sources_are_refused(repo, tmp_path):
    write(tmp_path / "a" / "b" / "c.txt")
    with pytest.raises(BackupError, match="doesn't exist"):
        backup(repo, [tmp_path / "missing"])
    with pytest.raises(BackupError, match="inside"):
        backup(repo, [tmp_path / "a", tmp_path / "a" / "b"])
    with pytest.raises(BackupError, match="which folders"):
        backup(repo, [])


def test_snapshot_time_keeps_its_time_zone(repo, tmp_path):
    from conftest import at

    write(tmp_path / "src" / "a.txt")
    snap = backup(repo, [tmp_path / "src"], now=at(0, 2))
    assert snap["time"] == "2026-09-01T02:00:00+03:00"
    assert snap["time_utc"] == "2026-08-31T23:00:00+00:00"


def test_two_backups_in_the_same_second_keep_their_order(repo, tmp_path):
    # Their ids are random, so sorting by whole seconds put "latest" on the wrong one about half the time.
    base = at(0)
    for i in range(8):
        write(tmp_path / "src" / "notes.txt", f"version {i}")
        backup(repo, [tmp_path / "src"], now=base + timedelta(microseconds=i + 1))
    snaps, _ = repo.load_snapshots()
    assert [entries(s)["notes.txt"]["size"] for s in snaps] == [9] * 8
    assert [s["parent"] for s in snaps[1:]] == [s["id"] for s in snaps[:-1]]
    assert repo.resolve("latest")["id"] == snaps[-1]["id"]


def test_file_that_grows_without_a_new_time_is_flagged(repo, tmp_path, monkeypatch):
    # Windows can report the old modification time for a moment after a write.
    f = write(tmp_path / "src" / "app.log", "line\n" * 100, mtime=1_700_000_000)
    real_put = repo.put_object

    def put_and_append(data):
        if data.startswith(b"line"):
            with open(f, "a") as log:
                log.write("another line\n")
            os.utime(f, (1_700_000_000, 1_700_000_000))
        return real_put(data)

    monkeypatch.setattr(repo, "put_object", put_and_append)
    snap = backup(repo, [tmp_path / "src"])
    assert any("changed while it was being read" in w for w in snap["warnings"])


def test_find_lists_each_version_once(repo, tmp_path):
    f = tmp_path / "src" / "Finance" / "Budget 2027.xlsx"
    for day, text in enumerate(["first", "first", "second draft"]):
        write(f, text, mtime=1_700_000_000 + day)
        write(tmp_path / "src" / "other.txt", str(day))
        backup(repo, [tmp_path / "src"], now=at(day), host="office-pc")
    snaps, _ = repo.load_snapshots()
    versions = find_versions(snaps, "budget*.XLSX")
    assert [(v.size, len(v.snapshots)) for v in versions] == [(12, 1), (5, 2)]  # newest first, repeats folded
    assert versions[0].path.endswith("Finance/Budget 2027.xlsx")
    assert find_versions(snaps, "*/Finance/budget*") == versions
    assert find_versions(snaps, "payroll*") == []
