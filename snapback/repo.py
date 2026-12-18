"""The backup repository on disk.

    config              plain JSON: format version, chunk size, encrypted master key
    objects/ab/abcd...  one encrypted, compressed chunk of file data per file
    snapshots/<id>      one encrypted list of files per backup
    state/<name>        encrypted small records, e.g. the last check result
    locks/<id>          who is using the repository right now
    tmp/                files being written; moved into place when complete

Every file is written to tmp/ and then renamed into place, so a backup that
is interrupted leaves no half-written chunk or snapshot behind. A snapshot is
only written after all of its chunks, so an interrupted backup leaves at
worst some unused chunks, which `prune` removes.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import stat
import time
import zlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .crypto import CryptoError, Key

FORMAT = "snapback"
VERSION = 1
DEFAULT_CHUNK = 1 << 20  # 1 MiB

RAW, ZLIB = b"\x00", b"\x01"


class RepoError(Exception):
    pass


class ObjectError(RepoError):
    """A chunk is missing or damaged."""

    def __init__(self, object_id: str, problem: str):
        super().__init__(f"chunk {object_id[:12]} is {problem}")
        self.object_id = object_id
        self.problem = problem  # "missing" or "damaged"


class LockError(RepoError):
    pass


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Repository:
    def __init__(self, path: Path, key: Key, config: dict):
        self.path = Path(path)
        self.key = key
        self.config = config
        self.chunk_size = int(config["chunk_size"])
        self._known: set[str] | None = None

    # -- creating and opening -------------------------------------------------

    @classmethod
    def init(cls, path, passphrase: str, chunk_size: int = DEFAULT_CHUNK, kdf: dict | None = None) -> "Repository":
        path = Path(path)
        if path.exists() and (not path.is_dir() or any(path.iterdir())):
            raise RepoError(f"{path} already exists and isn't an empty folder")
        if not passphrase:
            raise RepoError("the passphrase can't be empty")
        if not 4096 <= chunk_size <= 64 << 20:
            raise RepoError("chunk size must be between 4 KiB and 64 MiB")
        path.mkdir(parents=True, exist_ok=True)
        for sub in ("objects", "snapshots", "state", "locks", "tmp"):
            (path / sub).mkdir()
        key = Key.generate()
        config = {
            "format": FORMAT,
            "version": VERSION,
            "id": secrets.token_hex(16),
            "created": _now(),
            "chunk_size": chunk_size,
            "compression": "zlib",
            "encryption": "AES-256-GCM",
            "key": key.wrap(passphrase, kdf),
        }
        repo = cls(path, key, config)
        repo._write_config()
        return repo

    @classmethod
    def open(cls, path, passphrase: str) -> "Repository":
        path = Path(path)
        try:
            config = json.loads((path / "config").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise RepoError(f"{path} isn't a snapback repository (no config file)") from None
        except (OSError, ValueError) as exc:
            raise RepoError(f"can't read {path / 'config'}: {exc}") from None
        if config.get("format") != FORMAT:
            raise RepoError(f"{path} isn't a snapback repository")
        if config.get("version") != VERSION:
            raise RepoError(f"repository format {config.get('version')} isn't supported by this version")
        key = Key.unwrap(passphrase, config["key"])
        return cls(path, key, config)

    def change_passphrase(self, new: str, kdf: dict | None = None) -> None:
        if not new:
            raise RepoError("the passphrase can't be empty")
        params = kdf or {k: v for k, v in self.config["key"]["kdf"].items() if k != "salt"}
        self.config["key"] = self.key.wrap(new, params)
        self._write_config()

    def _write_config(self) -> None:
        self._atomic_write(self.path / "config", json.dumps(self.config, indent=2).encode("utf-8") + b"\n")

    # -- low-level writing ----------------------------------------------------

    def _atomic_write(self, dest: Path, data: bytes) -> None:
        tmp = self.path / "tmp" / f"{secrets.token_hex(8)}.tmp"
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        dest.parent.mkdir(exist_ok=True)
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)

    # -- chunks ---------------------------------------------------------------

    def _object_path(self, object_id: str) -> Path:
        return self.path / "objects" / object_id[:2] / object_id

    def list_objects(self) -> dict[str, int]:
        """Every stored chunk and its size on disk."""
        found = {}
        root = self.path / "objects"
        for sub in os.scandir(root):
            if not sub.is_dir():
                continue
            for entry in os.scandir(sub.path):
                if entry.is_file() and len(entry.name) == 64:
                    found[entry.name] = entry.stat().st_size
        return found

    def has_object(self, object_id: str) -> bool:
        if self._known is None:
            self._known = set(self.list_objects())
        return object_id in self._known

    def put_object(self, data: bytes) -> tuple[str, int]:
        """Store a chunk if it isn't stored already. Returns (id, bytes written)."""
        object_id = self.key.object_id(data)
        if self.has_object(object_id):
            return object_id, 0
        packed = zlib.compress(data, 6)
        payload = ZLIB + packed if len(packed) < len(data) else RAW + data
        blob = self.key.seal(payload, b"obj:" + object_id.encode())
        self._atomic_write(self._object_path(object_id), blob)
        self._known.add(object_id)
        return object_id, len(blob)

    def get_object(self, object_id: str) -> bytes:
        try:
            blob = self._object_path(object_id).read_bytes()
        except FileNotFoundError:
            raise ObjectError(object_id, "missing") from None
        try:
            payload = self.key.open(blob, b"obj:" + object_id.encode())
            if payload[:1] == ZLIB:
                data = zlib.decompress(payload[1:])
            elif payload[:1] == RAW:
                data = payload[1:]
            else:
                raise ValueError("unknown chunk type")
        except (CryptoError, ValueError, zlib.error):
            raise ObjectError(object_id, "damaged") from None
        if self.key.object_id(data) != object_id:
            raise ObjectError(object_id, "damaged")
        return data

    def delete_object(self, object_id: str) -> int:
        p = self._object_path(object_id)
        size = p.stat().st_size
        p.unlink()
        if self._known is not None:
            self._known.discard(object_id)
        return size

    # -- snapshots ------------------------------------------------------------

    def list_snapshot_ids(self) -> list[str]:
        return sorted(e.name for e in os.scandir(self.path / "snapshots") if e.is_file() and len(e.name) == 32)

    def save_snapshot(self, manifest: dict) -> None:
        snap_id = manifest["id"]
        data = zlib.compress(json.dumps(manifest, separators=(",", ":")).encode("utf-8"), 6)
        self._atomic_write(self.path / "snapshots" / snap_id, self.key.seal(data, b"snap:" + snap_id.encode()))

    def load_snapshot(self, snap_id: str) -> dict:
        try:
            blob = (self.path / "snapshots" / snap_id).read_bytes()
        except FileNotFoundError:
            raise RepoError(f"no snapshot {snap_id}") from None
        try:
            manifest = json.loads(zlib.decompress(self.key.open(blob, b"snap:" + snap_id.encode())))
        except (CryptoError, ValueError, zlib.error):
            raise RepoError(f"snapshot {snap_id[:8]} is damaged") from None
        if manifest.get("id") != snap_id:
            raise RepoError(f"snapshot {snap_id[:8]} is damaged")
        return manifest

    def load_snapshots(self) -> tuple[list[dict], list[str]]:
        """All snapshots oldest first, plus the problems with any that can't be read."""
        snaps, problems = [], []
        for snap_id in self.list_snapshot_ids():
            try:
                snaps.append(self.load_snapshot(snap_id))
            except RepoError as exc:
                problems.append(str(exc))
        snaps.sort(key=lambda s: (s["time_utc"], s["id"]))
        return snaps, problems

    def delete_snapshot(self, snap_id: str) -> None:
        (self.path / "snapshots" / snap_id).unlink()

    def resolve(self, ref: str, snaps: list[dict] | None = None) -> dict:
        """Find a snapshot by id prefix, or 'latest'."""
        if snaps is None:
            snaps, _ = self.load_snapshots()
        if not snaps:
            raise RepoError("the repository has no snapshots yet")
        if ref == "latest":
            return snaps[-1]
        matches = [s for s in snaps if s["id"].startswith(ref.lower())]
        if not matches or len(ref) < 4:
            raise RepoError(f"no snapshot matches {ref!r}")
        if len(matches) > 1:
            raise RepoError(f"{ref!r} matches {len(matches)} snapshots; give more of the id")
        return matches[0]

    # -- small encrypted records ----------------------------------------------

    def save_state(self, name: str, record: dict) -> None:
        data = json.dumps(record).encode("utf-8")
        self._atomic_write(self.path / "state" / name, self.key.seal(data, b"state:" + name.encode()))

    def load_state(self, name: str) -> dict | None:
        try:
            blob = (self.path / "state" / name).read_bytes()
        except FileNotFoundError:
            return None
        try:
            return json.loads(self.key.open(blob, b"state:" + name.encode()))
        except (CryptoError, ValueError):
            return None

    # -- leftovers -------------------------------------------------------------

    def stale_tmp_files(self, older_than: float = 3600) -> list[Path]:
        cutoff = time.time() - older_than
        return [Path(e.path) for e in os.scandir(self.path / "tmp") if e.stat().st_mtime < cutoff]

    def size_on_disk(self) -> int:
        total = 0
        for dirpath, _, files in os.walk(self.path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
        return total

    # -- locking ---------------------------------------------------------------

    def locks(self) -> list[dict]:
        found = []
        for entry in os.scandir(self.path / "locks"):
            try:
                info = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            info["file"] = entry.name
            found.append(info)
        return found

    @staticmethod
    def lock_is_stale(info: dict) -> bool:
        """A lock left by a process on this machine that no longer exists."""
        if info.get("host") != socket.gethostname():
            return False
        pid = int(info.get("pid", 0))
        if pid <= 0:
            return True
        if os.name == "nt":
            return False  # can't check cheaply on Windows; use `snapback unlock`
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    @contextmanager
    def lock(self, exclusive: bool, purpose: str):
        """Shared for backup, restore and check; exclusive for forget and prune.

        Several backups can run at once, but nothing runs alongside prune,
        which deletes chunks a running backup might be about to use.
        """
        name = secrets.token_hex(8)
        lock_path = self.path / "locks" / name
        info = {
            "exclusive": exclusive,
            "purpose": purpose,
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "time": _now(),
        }
        lock_path.write_text(json.dumps(info), encoding="utf-8")
        try:
            for other in self.locks():
                if other["file"] == name:
                    continue
                if self.lock_is_stale(other):
                    (self.path / "locks" / other["file"]).unlink(missing_ok=True)
                    continue
                if exclusive or other.get("exclusive"):
                    raise LockError(
                        f"the repository is in use: {other.get('purpose', '?')} on {other.get('host', '?')} "
                        f"(process {other.get('pid', '?')}) since {other.get('time', '?')}. "
                        "If that process has stopped, run `snapback unlock`."
                    )
            yield
        finally:
            lock_path.unlink(missing_ok=True)

    def remove_locks(self, all_locks: bool = False) -> int:
        removed = 0
        for info in self.locks():
            if all_locks or self.lock_is_stale(info):
                (self.path / "locks" / info["file"]).unlink(missing_ok=True)
                removed += 1
        return removed


def mode_bits(st) -> int:
    return stat.S_IMODE(st.st_mode)
