"""Taking a snapshot of some folders."""

from __future__ import annotations

import fnmatch
import getpass
import hashlib
import ntpath
import os
import re
import secrets
import socket
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import __version__
from .repo import Repository, mode_bits


# Windows reparse tags for junctions (mount points) and symbolic links. Other
# reparse points, such as OneDrive cloud files and folders, are real data.
LINK_TAGS = (0xA0000003, 0xA000000C)


class BackupError(Exception):
    pass


def source_key(abspath: str, windows: bool = os.name == "nt") -> str:
    """Where a source folder is kept inside a snapshot.

    /home/grace/Documents      -> home/grace/Documents
    C:\\Users\\grace\\Documents -> C/Users/grace/Documents
    \\\\fs01\\share\\Finance     -> fs01/share/Finance

    On Linux a backslash is an ordinary character in a file name, so only
    Windows paths are split on it.
    """
    if not windows:
        return "/".join(p for p in abspath.split("/") if p)
    drive, rest = ntpath.splitdrive(abspath)
    parts = [p for p in re.split(r"[\\/]+", drive.replace(":", "")) if p]
    parts += [p for p in re.split(r"[\\/]+", rest) if p]
    return "/".join(parts)


def matches(patterns: list[str], key: str, name: str) -> bool:
    """A pattern with no slash matches a name anywhere (*.tmp, node_modules);
    one with a slash matches the whole stored path (home/*/Downloads)."""
    for pattern in patterns:
        pattern = pattern.replace("\\", "/").strip("/")
        if "/" in pattern:
            if fnmatch.fnmatch(key, pattern):
                return True
        elif fnmatch.fnmatch(name, pattern):
            return True
    return False


@dataclass
class Stats:
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    size: int = 0  # total size of the files in the snapshot
    unchanged_files: int = 0  # files reused from the previous snapshot without reading
    read_bytes: int = 0
    new_data: int = 0  # bytes of file data not already in the repository
    new_stored: int = 0  # bytes written to the repository for that data
    new_chunks: int = 0
    skipped: int = 0


@dataclass
class Backup:
    repo: Repository
    sources: list[str]
    excludes: list[str] = field(default_factory=list)
    host: str | None = None
    tags: list[str] = field(default_factory=list)
    force: bool = False
    now: datetime | None = None  # for tests and sample data only
    progress: object = None

    def run(self) -> dict:
        started = time.monotonic()
        when = self.now if self.now is not None else datetime.now().astimezone()
        host = self.host or socket.gethostname()
        roots = self._check_sources()
        self.stats = Stats()
        self.warnings: list[str] = []
        self.entries: list[dict] = []
        self._repo_real = os.path.normcase(os.path.realpath(self.repo.path))

        with self.repo.lock(exclusive=False, purpose="backup"):
            parent = self._find_parent(host, [r[0] for r in roots])
            self._previous = {e["path"]: e for e in parent["entries"]} if parent else {}
            for abspath, key in roots:
                self._add(abspath, key, top=True)

            manifest = {
                "id": secrets.token_hex(16),
                "time": when.isoformat(timespec="seconds"),
                # To the microsecond: two backups can finish in the same second, and "latest" must mean the later one.
                "time_utc": when.astimezone(timezone.utc).isoformat(),
                "host": host,
                "user": _user(),
                "paths": [r[0] for r in roots],
                "tags": sorted(set(self.tags)),
                "parent": parent["id"] if parent else None,
                "program": f"snapback {__version__}",
                "excludes": list(self.excludes),
                "stats": dict(vars(self.stats), seconds=round(time.monotonic() - started, 2)),
                "warnings": self.warnings,
                "entries": self.entries,
            }
            self.repo.save_snapshot(manifest)
        return manifest

    # -- setup -------------------------------------------------------------------

    def _check_sources(self) -> list[tuple[str, str]]:
        if not self.sources:
            raise BackupError("say which folders or files to back up")
        roots = []
        for src in self.sources:
            abspath = os.path.abspath(src)
            if not os.path.lexists(abspath):
                raise BackupError(f"{src} doesn't exist")
            roots.append((abspath, source_key(abspath)))
        keys = [k for _, k in roots]
        for a in keys:
            for b in keys:
                if a != b and (b + "/").startswith(a + "/"):
                    raise BackupError(f"{b} is inside {a}; give only {a}")
        if len(set(keys)) != len(keys):
            raise BackupError("the same folder is listed twice")
        return sorted(roots, key=lambda r: r[1])

    def _find_parent(self, host: str, paths: list[str]) -> dict | None:
        """The newest snapshot of the same folders from the same machine."""
        if self.force:
            return None
        snaps, _ = self.repo.load_snapshots()
        for snap in reversed(snaps):
            if snap["host"] == host and sorted(snap["paths"]) == sorted(paths):
                return snap
        return None

    # -- walking -------------------------------------------------------------------

    def _warn(self, message: str) -> None:
        self.warnings.append(message)
        self.stats.skipped += 1

    def _add(self, abspath: str, key: str, top: bool = False) -> None:
        name = key.rsplit("/", 1)[-1]
        if not top and matches(self.excludes, key, name):
            return
        try:
            st = os.lstat(abspath)
        except OSError as exc:
            self._warn(f"{abspath}: skipped, {_reason(exc)}")
            return

        # On Windows, junctions and other reparse points look like folders.
        # Following them can loop forever (old profiles have junctions that
        # point back up the tree), so they are recorded as links instead.
        if stat.S_ISDIR(st.st_mode) and getattr(st, "st_reparse_tag", 0) in LINK_TAGS:
            self._add_link(abspath, key, st)
        elif stat.S_ISDIR(st.st_mode):
            if os.path.normcase(os.path.realpath(abspath)) == self._repo_real:
                return  # never back up the repository into itself
            try:
                with os.scandir(abspath) as it:
                    children = sorted(e.name for e in it)
            except OSError as exc:
                self._warn(f"{abspath}: folder skipped, {_reason(exc)}")
                return
            if key:  # backing up "/" itself has no entry for the root
                self.entries.append({"path": key, "type": "dir", "mode": mode_bits(st), "mtime_ns": st.st_mtime_ns})
                self.stats.dirs += 1
            for child in children:
                self._add(os.path.join(abspath, child), f"{key}/{child}" if key else child)
        elif stat.S_ISREG(st.st_mode):
            self._add_file(abspath, key, st)
        elif stat.S_ISLNK(st.st_mode):
            self._add_link(abspath, key, st)
        else:
            # sockets, pipes and device files hold no data worth restoring
            return

    def _add_link(self, abspath: str, key: str, st) -> None:
        try:
            target = os.readlink(abspath)
        except (OSError, ValueError) as exc:
            self._warn(f"{abspath}: link skipped, {_reason(exc) if isinstance(exc, OSError) else exc}")
            return
        self.entries.append({"path": key, "type": "symlink", "target": target, "mtime_ns": st.st_mtime_ns})
        self.stats.symlinks += 1

    def _add_file(self, abspath: str, key: str, st) -> None:
        prev = self._previous.get(key)
        if (
            prev is not None
            and prev["type"] == "file"
            and prev["size"] == st.st_size
            and prev["mtime_ns"] == st.st_mtime_ns
            and prev.get("ino", 0) in (0, st.st_ino)
            and all(self.repo.has_object(c) for c in prev["chunks"])
        ):
            entry = dict(prev, mode=mode_bits(st))
            self.stats.unchanged_files += 1
        else:
            entry = self._read_file(abspath, key, st)
            if entry is None:
                return
        self.entries.append(entry)
        self.stats.files += 1
        self.stats.size += entry["size"]
        if self.progress:
            self.progress(key)

    def _read_file(self, abspath: str, key: str, st, attempt: int = 1) -> dict | None:
        chunks, digest, size = [], hashlib.sha256(), 0
        new_data = new_stored = new_chunks = 0
        try:
            with open(abspath, "rb") as f:
                while True:
                    block = f.read(self.repo.chunk_size)
                    if not block:
                        break
                    digest.update(block)
                    size += len(block)
                    object_id, written = self.repo.put_object(block)
                    chunks.append(object_id)
                    if written:
                        new_data += len(block)
                        new_stored += written
                        new_chunks += 1
                after = os.fstat(f.fileno())
        except OSError as exc:
            self._warn(f"{abspath}: skipped, {_reason(exc)}")
            return None

        self.stats.read_bytes += size
        self.stats.new_data += new_data
        self.stats.new_stored += new_stored
        self.stats.new_chunks += new_chunks
        # The size is compared with the start as well as with what was read: Windows can leave the modification
        # time as it was for a moment, so a log that only grows would otherwise slip through.
        if after.st_size != size or after.st_size != st.st_size or after.st_mtime_ns != st.st_mtime_ns:
            if attempt == 1:
                return self._read_file(abspath, key, after, attempt=2)
            self.warnings.append(f"{abspath}: changed while it was being read; the copy may be inconsistent")
        return {
            "path": key,
            "type": "file",
            "mode": mode_bits(st),
            "mtime_ns": after.st_mtime_ns,
            "size": size,
            "ino": st.st_ino,
            "sha256": digest.hexdigest(),
            "chunks": chunks,
        }


def _reason(exc: OSError) -> str:
    if isinstance(exc, PermissionError):
        return "permission denied"
    if isinstance(exc, FileNotFoundError):
        return "it disappeared during the backup"
    return exc.strerror or str(exc)


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "?"


def backup(repo: Repository, sources, **kwargs) -> dict:
    return Backup(repo, list(sources), **kwargs).run()
