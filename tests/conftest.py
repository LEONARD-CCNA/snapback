import os
from datetime import datetime, timedelta, timezone

import pytest

from snapback.repo import Repository

FAST_KDF = {"name": "scrypt", "n": 1024, "r": 8, "p": 1}
EAT = timezone(timedelta(hours=3))  # Nairobi


@pytest.fixture
def repo(tmp_path):
    return Repository.init(tmp_path / "repo", "test passphrase", chunk_size=64 * 1024, kdf=FAST_KDF)


def write(path, data=b"x", mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def at(day, hour=2, minute=0):
    """A fixed time in Nairobi, `day` days after 1 Sep 2026."""
    return datetime(2026, 9, 1, hour, minute, tzinfo=EAT) + timedelta(days=day)


def tree(root):
    """Every file, folder and link under root, with contents and permissions."""
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if os.path.islink(p):
                found[rel] = ("link", os.readlink(p))
            elif os.path.isdir(p):
                found[rel] = ("dir",)
            else:
                st = os.stat(p)
                with open(p, "rb") as f:
                    found[rel] = ("file", f.read(), st.st_mode & 0o777, st.st_mtime_ns)
    return found
