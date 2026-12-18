import os
import stat

import pytest

from conftest import tree, write
from snapback.backup import backup, source_key
from snapback.restore import RestoreError, restore, safe_parts

POSIX = os.name == "posix"


@pytest.fixture
def office(tmp_path):
    root = tmp_path / "src"
    write(root / "Finance" / "budget 2027.xlsx", os.urandom(150_000), mtime=1_700_000_000)
    write(root / "Finance" / "notes.txt", "Pay KRA by the 9th\n", mtime=1_700_000_100)
    write(root / "Mbegu Ltd" / "contrat signé.pdf", os.urandom(70_000))
    write(root / "empty.txt", b"")
    (root / "Archive" / "2019").mkdir(parents=True)
    if POSIX:
        (root / "Finance" / "notes.txt").chmod(0o600)
        os.symlink("Finance/notes.txt", root / "notes-link")
    os.utime(root / "Finance", (1_700_000_500, 1_700_000_500))
    return root


def restored_root(target, src):
    return os.path.join(target, *source_key(str(src)).split("/"))


def test_restore_gives_back_an_identical_tree(repo, office, tmp_path):
    snap = backup(repo, [office])
    res = restore(repo, snap, str(tmp_path / "out"))
    assert res.errors == [] and res.files == 4
    got = restored_root(tmp_path / "out", office)
    assert tree(got) == tree(office)
    assert os.stat(os.path.join(got, "Finance")).st_mtime == 1_700_000_500
    if POSIX:
        assert os.readlink(os.path.join(got, "notes-link")) == "Finance/notes.txt"


def test_restore_one_folder(repo, office, tmp_path):
    snap = backup(repo, [office])
    key = source_key(str(office))
    res = restore(repo, snap, str(tmp_path / "out"), includes=[f"{key}/Finance"])
    got = restored_root(tmp_path / "out", office)
    assert sorted(os.listdir(got)) == ["Finance"]
    assert res.files == 2


def test_restore_an_older_version(repo, office, tmp_path):
    first = backup(repo, [office])
    write(office / "Finance" / "notes.txt", "overwritten by mistake")
    backup(repo, [office])
    restore(repo, first, str(tmp_path / "out"))
    got = restored_root(tmp_path / "out", office)
    assert open(os.path.join(got, "Finance", "notes.txt")).read() == "Pay KRA by the 9th\n"


def test_wont_overwrite_unless_asked(repo, office, tmp_path):
    snap = backup(repo, [office])
    restore(repo, snap, str(tmp_path / "out"))
    got = restored_root(tmp_path / "out", office)
    with open(os.path.join(got, "Finance", "notes.txt"), "w") as f:
        f.write("newer work")
    with pytest.raises(RestoreError, match="already exist"):
        restore(repo, snap, str(tmp_path / "out"))
    assert open(os.path.join(got, "Finance", "notes.txt")).read() == "newer work"
    restore(repo, snap, str(tmp_path / "out"), overwrite=True)
    assert open(os.path.join(got, "Finance", "notes.txt")).read() == "Pay KRA by the 9th\n"


def test_restore_in_place_over_the_original(repo, office, tmp_path):
    snap = backup(repo, [office])
    (office / "Finance" / "budget 2027.xlsx").write_bytes(b"ransomware garbage")
    (office / "Finance" / "notes.txt").unlink()
    key = source_key(str(office))
    res = restore(repo, snap, str(office / "Finance"), base=f"{key}/Finance", overwrite=True)
    assert res.errors == [] and res.files == 2
    assert (office / "Finance" / "notes.txt").read_text() == "Pay KRA by the 9th\n"
    assert len((office / "Finance" / "budget 2027.xlsx").read_bytes()) == 150_000
    assert not (office / "Finance" / "Finance").exists()


def test_restore_a_single_file_into_a_folder(repo, office, tmp_path):
    snap = backup(repo, [office])
    key = source_key(str(office))
    restore(repo, snap, str(tmp_path / "desk"), base=f"{key}/Finance/notes.txt")
    assert os.listdir(tmp_path / "desk") == ["notes.txt"]


def test_damaged_chunk_loses_only_its_file(repo, office, tmp_path):
    snap = backup(repo, [office])
    budget = next(e for e in snap["entries"] if e["path"].endswith("budget 2027.xlsx"))
    victim = budget["chunks"][1]
    p = repo.path / "objects" / victim[:2] / victim
    blob = bytearray(p.read_bytes())
    blob[-1] ^= 0xFF
    p.write_bytes(bytes(blob))

    res = restore(repo, snap, str(tmp_path / "out"))
    assert len(res.errors) == 1 and "budget 2027.xlsx" in res.errors[0] and "damaged" in res.errors[0]
    got = restored_root(tmp_path / "out", office)
    assert not os.path.exists(os.path.join(got, "Finance", "budget 2027.xlsx"))
    assert [n for n in os.listdir(os.path.join(got, "Finance"))] == ["notes.txt"]  # no half-written leftovers
    assert res.files == 3


@pytest.mark.parametrize("bad", ["../etc/passwd", "/etc/passwd", "a/../../x", "a//b", "a/./b", "", "a\x00b"])
def test_unsafe_paths_are_refused(bad):
    with pytest.raises(RestoreError, match="unsafe"):
        safe_parts(bad)


def _forged(repo, entries):
    snap = {"id": "f0" * 16, "time": "2026-12-18T02:00:00+03:00", "time_utc": "2026-12-17T23:00:00+00:00",
            "host": "x", "paths": ["/x"], "entries": entries, "stats": {}}
    repo.save_snapshot(snap)
    return snap


def _file_entry(repo, path, data=b"owned"):
    import hashlib
    oid, _ = repo.put_object(data)
    return {"path": path, "type": "file", "mode": 0o644, "mtime_ns": 0, "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "chunks": [oid]}


def test_forged_snapshot_cant_escape_the_target(repo, tmp_path):
    snap = _forged(repo, [_file_entry(repo, "ok.txt"), _file_entry(repo, "../escaped.txt")])
    with pytest.raises(RestoreError, match="unsafe"):
        restore(repo, snap, str(tmp_path / "out"))
    assert not (tmp_path / "escaped.txt").exists()
    assert not (tmp_path / "out" / "ok.txt").exists()  # nothing is restored from a bad snapshot


@pytest.mark.skipif(not POSIX, reason="symbolic links")
def test_link_in_the_snapshot_cant_redirect_a_file(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    snap = _forged(repo, [
        {"path": "d", "type": "dir", "mode": 0o755, "mtime_ns": 0},
        {"path": "d/a", "type": "symlink", "target": str(outside), "mtime_ns": 0},
        _file_entry(repo, "d/a/evil.sh"),
    ])
    res = restore(repo, snap, str(tmp_path / "out"))
    assert list(outside.iterdir()) == []
    assert any("d/a" in e for e in res.errors)


@pytest.mark.skipif(not POSIX, reason="symbolic links")
def test_existing_link_in_the_target_isnt_followed(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "out" / "d").mkdir(parents=True)
    os.symlink(outside, tmp_path / "out" / "d" / "a")
    snap = _forged(repo, [_file_entry(repo, "d/a/evil.sh")])
    res = restore(repo, snap, str(tmp_path / "out"), overwrite=True)
    assert list(outside.iterdir()) == []
    assert "outside" in res.errors[0]


@pytest.mark.skipif(not POSIX, reason="permission bits")
def test_setuid_bits_are_not_restored(repo, tmp_path):
    e = _file_entry(repo, "tool")
    e["mode"] = 0o4755
    snap = _forged(repo, [e])
    restore(repo, snap, str(tmp_path / "out"))
    mode = stat.S_IMODE(os.stat(tmp_path / "out" / "tool").st_mode)
    assert mode == 0o755
