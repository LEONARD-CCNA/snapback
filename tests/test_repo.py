import hashlib
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from conftest import FAST_KDF
from snapback.crypto import WrongPassphrase
from snapback.repo import LockError, ObjectError, RepoError, Repository


def test_new_repository_layout_and_config(repo):
    for sub in ("objects", "snapshots", "state", "locks", "tmp"):
        assert (repo.path / sub).is_dir()
    config = json.loads((repo.path / "config").read_text())
    assert config["format"] == "snapback" and config["encryption"] == "AES-256-GCM"
    assert set(config["key"]) == {"kdf", "data"}  # only the wrapped key is stored


def test_open_needs_the_right_passphrase(repo):
    assert Repository.open(repo.path, "test passphrase").config["id"] == repo.config["id"]
    with pytest.raises(WrongPassphrase):
        Repository.open(repo.path, "Test passphrase")


def test_init_refuses_a_folder_with_files_in_it(tmp_path):
    (tmp_path / "stuff.txt").write_text("keep me")
    with pytest.raises(RepoError, match="isn't an empty folder"):
        Repository.init(tmp_path, "pw", kdf=FAST_KDF)
    with pytest.raises(RepoError, match="empty"):
        Repository.init(tmp_path / "new", "", kdf=FAST_KDF)


def test_open_something_that_isnt_a_repository(tmp_path):
    with pytest.raises(RepoError, match="isn't a snapback repository"):
        Repository.open(tmp_path, "pw")


def test_chunks_round_trip_and_are_stored_once(repo):
    data = b"invoice line\n" * 5000
    oid, written = repo.put_object(data)
    assert written > 0
    assert written < len(data) / 10  # repetitive text compresses
    assert repo.put_object(data) == (oid, 0)  # second copy costs nothing
    assert repo.get_object(oid) == data


def test_random_data_is_stored_without_compression(repo):
    data = os.urandom(50_000)
    oid, written = repo.put_object(data)
    assert written == len(data) + 1 + 12 + 16  # type byte, nonce, tag
    assert repo.get_object(oid) == data


def test_chunk_names_dont_reveal_contents(repo, tmp_path):
    data = b"the same file in two repositories"
    oid, _ = repo.put_object(data)
    other = Repository.init(tmp_path / "other", "test passphrase", kdf=FAST_KDF)
    oid2, _ = other.put_object(data)
    assert oid != oid2
    assert oid != hashlib.sha256(data).hexdigest()
    stored = (repo.path / "objects" / oid[:2] / oid).read_bytes()
    assert data not in stored


def test_changed_missing_and_swapped_chunks_are_detected(repo):
    a, _ = repo.put_object(b"a" * 1000)
    b, _ = repo.put_object(b"b" * 1000)
    pa = repo.path / "objects" / a[:2] / a
    pb = repo.path / "objects" / b[:2] / b

    blob = bytearray(pa.read_bytes())
    blob[20] ^= 1
    pa.write_bytes(bytes(blob))
    with pytest.raises(ObjectError) as exc:
        repo.get_object(a)
    assert exc.value.problem == "damaged"

    # A chunk moved under another chunk's name is also refused.
    pa.write_bytes(pb.read_bytes())
    with pytest.raises(ObjectError, match="damaged"):
        repo.get_object(a)

    pb.unlink()
    with pytest.raises(ObjectError) as exc:
        repo.get_object(b)
    assert exc.value.problem == "missing"


def test_snapshots_are_encrypted_and_checked(repo):
    manifest = {"id": "ab" * 16, "time": "2026-12-18T02:00:00+03:00", "time_utc": "2026-12-17T23:00:00+00:00",
                "host": "pc1", "paths": ["/srv/finance-secret"], "entries": [], "stats": {}}
    repo.save_snapshot(manifest)
    raw = (repo.path / "snapshots" / manifest["id"]).read_bytes()
    assert b"finance-secret" not in raw
    assert repo.load_snapshot(manifest["id"]) == manifest
    (repo.path / "snapshots" / manifest["id"]).write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    snaps, problems = repo.load_snapshots()
    assert snaps == [] and "damaged" in problems[0]


def test_change_passphrase_keeps_the_data(repo):
    oid, _ = repo.put_object(b"payroll")
    repo.change_passphrase("a much better passphrase")
    with pytest.raises(WrongPassphrase):
        Repository.open(repo.path, "test passphrase")
    again = Repository.open(repo.path, "a much better passphrase")
    assert again.get_object(oid) == b"payroll"


def test_resolve_by_prefix_and_latest(repo):
    for i, sid in enumerate(["aaaa1111" * 4, "aaaa2222" * 4, "bbbb3333" * 4]):
        repo.save_snapshot({"id": sid, "time": f"2026-12-1{i}T02:00:00+03:00",
                            "time_utc": f"2026-12-1{i}T00:00:00+00:00", "host": "h", "paths": ["/x"],
                            "entries": [], "stats": {}})
    assert repo.resolve("latest")["id"].startswith("bbbb")
    assert repo.resolve("aaaa2")["id"].startswith("aaaa2222")
    with pytest.raises(RepoError, match="matches 2"):
        repo.resolve("aaaa")
    with pytest.raises(RepoError, match="no snapshot"):
        repo.resolve("cccc")


# -- locks -------------------------------------------------------------------------------


def test_backups_can_share_but_prune_cant(repo):
    with repo.lock(exclusive=False, purpose="backup"):
        with repo.lock(exclusive=False, purpose="backup"):
            pass
        with pytest.raises(LockError, match="backup on"):
            with repo.lock(exclusive=True, purpose="prune"):
                pass
    with repo.lock(exclusive=True, purpose="prune"):
        with pytest.raises(LockError, match="prune"):
            with repo.lock(exclusive=False, purpose="backup"):
                pass
    assert list((repo.path / "locks").iterdir()) == []  # failed attempts leave nothing behind


@pytest.mark.skipif(os.name != "posix", reason="process check is POSIX only")
def test_lock_from_a_dead_process_is_cleared(repo):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (repo.path / "locks" / "old").write_text(json.dumps(
        {"exclusive": True, "purpose": "prune", "host": socket.gethostname(), "pid": dead.pid}))
    with repo.lock(exclusive=False, purpose="backup"):
        pass
    assert not (repo.path / "locks" / "old").exists()


def test_lock_from_another_machine_needs_unlock(repo):
    (repo.path / "locks" / "remote").write_text(json.dumps(
        {"exclusive": True, "purpose": "prune", "host": "another-pc", "pid": 1, "time": "2026-12-18T01:00:00+03:00"}))
    with pytest.raises(LockError, match="another-pc"):
        with repo.lock(exclusive=False, purpose="backup"):
            pass
    assert repo.remove_locks() == 0
    assert repo.remove_locks(all_locks=True) == 1
    with repo.lock(exclusive=False, purpose="backup"):
        pass


def test_interrupted_writes_leave_only_temporary_files(repo):
    leftover = repo.path / "tmp" / "deadbeef.tmp"
    leftover.write_bytes(b"half a chunk")
    old = time.time() - 7200
    os.utime(leftover, (old, old))
    assert repo.list_objects() == {}
    assert repo.stale_tmp_files() == [leftover]
