"""Putting files back."""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass, field

from .repo import ObjectError, Repository

WINDOWS = os.name == "nt"
# Characters Windows can't have in a file name. A backup taken on Linux can
# contain them; those files are reported rather than restored under another name.
_BAD_CHARS = set('<>:"|?*\\') if WINDOWS else set()


class RestoreError(Exception):
    pass


def safe_parts(path: str) -> list[str]:
    """Split a stored path, refusing anything that could land outside the target.

    Snapshots are encrypted and authenticated, so a bad path means the
    repository was written by something other than snapback. It is still
    checked, because restoring is often done as an administrator.
    """
    if not isinstance(path, str) or not path or "\x00" in path:
        raise RestoreError(f"unsafe path in snapshot: {path!r}")
    if path.startswith("/"):
        raise RestoreError(f"unsafe path in snapshot: {path!r}")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", "..") or set(part) & _BAD_CHARS:
            raise RestoreError(f"unsafe path in snapshot: {path!r}")
    return parts


def selected(path: str, includes: list[str]) -> bool:
    """Is this entry inside one of the requested paths, or one of the
    folders leading to it (so that folder is recreated with its permissions)?"""
    if not includes:
        return True
    for inc in includes:
        inc = inc.replace("\\", "/").strip("/")
        if path == inc or path.startswith(inc + "/") or inc.startswith(path + "/"):
            return True
    return False


@dataclass
class RestoreResult:
    files: int = 0
    dirs: int = 0
    symlinks: int = 0
    bytes: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class _Restorer:
    def __init__(self, repo: Repository, snapshot: dict, target: str, includes, overwrite: bool, base: str | None):
        self.repo = repo
        self.snapshot = snapshot
        os.makedirs(target, exist_ok=True)
        self.target = os.path.realpath(target)
        self.includes = list(includes or [])
        self.overwrite = overwrite
        self.base = base.replace("\\", "/").strip("/") if base else None
        self.result = RestoreResult()

    def relative(self, e: dict) -> list[str] | None:
        """Where an entry goes under the target, or None if it isn't wanted.

        Normally the whole stored path is recreated under the target. With a
        base folder (--from), only what is inside it is restored, straight
        into the target, which is how files are put back where they were.
        """
        parts = safe_parts(e["path"])
        if not selected(e["path"], self.includes):
            return None
        if self.base is None:
            return parts
        if e["path"] == self.base:
            return [] if e["type"] == "dir" else parts[-1:]
        if e["path"].startswith(self.base + "/"):
            return parts[len(self.base.split("/")):]
        return None

    def dest(self, parts: list[str]) -> str:
        return os.path.join(self.target, *parts)

    def inside(self, path: str) -> bool:
        real = os.path.realpath(path)
        return real == self.target or real.startswith(self.target.rstrip(os.sep) + os.sep)

    def run(self) -> RestoreResult:
        entries = []
        for e in self.snapshot["entries"]:
            parts = self.relative(e)
            if parts is not None:
                entries.append((e, parts))
        if not entries:
            raise RestoreError("nothing in the snapshot matches what was asked for")

        if not self.overwrite:
            clashes = [
                e["path"] for e, parts in entries
                if e["type"] != "dir" and os.path.lexists(self.dest(parts))
            ]
            if clashes:
                more = f" and {len(clashes) - 5} more" if len(clashes) > 5 else ""
                raise RestoreError(
                    f"{len(clashes)} file(s) already exist in {self.target}, for example "
                    + ", ".join(clashes[:5]) + more
                    + ". Restore into an empty folder, or add --overwrite."
                )

        dirs = [(e, p) for e, p in entries if e["type"] == "dir"]
        files = [(e, p) for e, p in entries if e["type"] == "file"]
        links = [(e, p) for e, p in entries if e["type"] == "symlink"]

        for e, parts in dirs:
            path = self.dest(parts)
            if os.path.islink(path) or (os.path.exists(path) and not os.path.isdir(path)):
                self.result.errors.append(f"{e['path']}: something that isn't a folder is in the way")
                continue
            os.makedirs(path, exist_ok=True)
            self.result.dirs += 1
        for e, parts in files:
            self._file(e, parts)
        # Links go last so that no file is ever written through one.
        for e, parts in links:
            self._link(e, parts)
        # Folder times and permissions go last, deepest first, because
        # writing into a folder changes its modification time.
        for e, parts in sorted(dirs, key=lambda d: len(d[1]), reverse=True):
            path = self.dest(parts)
            if os.path.isdir(path) and not os.path.islink(path):
                _set_meta(path, e)
        return self.result

    def _file(self, e: dict, parts: list[str]) -> None:
        path = self.dest(parts)
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        if not self.inside(folder):
            self.result.errors.append(f"{e['path']}: refused, it would be written outside {self.target}")
            return
        tmp = os.path.join(folder, f".{parts[-1]}.snapback-{secrets.token_hex(4)}")
        digest = hashlib.sha256()
        try:
            with open(tmp, "xb") as f:
                for object_id in e["chunks"]:
                    data = self.repo.get_object(object_id)
                    digest.update(data)
                    f.write(data)
            if digest.hexdigest() != e["sha256"]:
                raise RestoreError("its contents don't match the checksum taken at backup time")
            if WINDOWS and os.path.lexists(path):
                os.chmod(path, 0o666)  # Windows won't replace a read-only file
            os.replace(tmp, path)
        except (ObjectError, RestoreError) as exc:
            _remove(tmp)
            self.result.errors.append(f"{e['path']}: not restored, {exc}")
            return
        except OSError as exc:
            _remove(tmp)
            self.result.errors.append(f"{e['path']}: not restored, {exc.strerror or exc}")
            return
        _set_meta(path, e)
        self.result.files += 1
        self.result.bytes += e["size"]

    def _link(self, e: dict, parts: list[str]) -> None:
        path = self.dest(parts)
        if WINDOWS:
            self.result.warnings.append(f"{e['path']}: symbolic link not restored on Windows (it pointed to {e['target']})")
            return
        folder = os.path.dirname(path)
        os.makedirs(folder, exist_ok=True)
        if not self.inside(folder):
            self.result.errors.append(f"{e['path']}: refused, it would be written outside {self.target}")
            return
        try:
            if os.path.lexists(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    raise OSError(0, "a folder is in the way")
                os.unlink(path)
            os.symlink(e["target"], path)
            os.utime(path, ns=(e["mtime_ns"], e["mtime_ns"]), follow_symlinks=False)
        except NotImplementedError:
            pass
        except OSError as exc:
            self.result.errors.append(f"{e['path']}: link not restored, {exc.strerror or exc}")
            return
        self.result.symlinks += 1


def _set_meta(path: str, e: dict) -> None:
    try:
        if "mode" in e:
            os.chmod(path, e["mode"] & 0o1777)  # never restore setuid/setgid bits
        os.utime(path, ns=(e["mtime_ns"], e["mtime_ns"]))
    except OSError:
        pass


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def restore(repo: Repository, snapshot: dict, target: str, includes=None, overwrite: bool = False,
            base: str | None = None) -> RestoreResult:
    with repo.lock(exclusive=False, purpose="restore"):
        return _Restorer(repo, snapshot, target, includes, overwrite, base).run()
