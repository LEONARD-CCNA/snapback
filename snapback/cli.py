"""Command line.

Exit codes, for schedulers and monitoring:
  0  done, no problems
  1  done, but some files were skipped or couldn't be restored
  2  couldn't run (wrong passphrase, repository in use, bad arguments...)
  3  check found missing or damaged data
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
from pathlib import Path

from . import __version__
from .backup import BackupError, backup
from .crypto import CryptoError, WrongPassphrase
from .diff import diff, find_versions
from .maintenance import check, forget, prune
from .repo import LockError, RepoError, Repository
from .report import gather, to_html, to_text
from .restore import RestoreError, restore
from .retention import RULES, Policy
from .util import plural, size, when

OK, PARTIAL, FAILED, DAMAGED = 0, 1, 2, 3


class UsageError(Exception):
    pass


# -- passphrase -------------------------------------------------------------------


def _read_password_file(path: str) -> str:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise UsageError(f"can't read the passphrase file {path}: {exc.strerror or exc}") from None
    if os.name == "posix" and p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"warning: {path} can be read by other users; run: chmod 600 {path}", file=sys.stderr)
    first = text.splitlines()[0] if text.splitlines() else ""
    if not first:
        raise UsageError(f"the passphrase file {path} is empty")
    return first


def interactive() -> bool:
    """Is there a person at a console who can type a passphrase?

    On Windows, input redirected from NUL claims to be a terminal, and
    getpass would then wait forever for a key, which hangs a scheduled task.
    Asking Windows whether stdin really is a console avoids that.
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
    except ValueError:
        return False
    if os.name != "nt":
        return True
    import ctypes
    import msvcrt

    try:
        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    except OSError:
        return False
    mode = ctypes.c_uint32()
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def passphrase(args, confirm: bool = False, prompt: str = "Passphrase: ") -> str:
    path = getattr(args, "password_file", None) or os.environ.get("SNAPBACK_PASSWORD_FILE")
    if path:
        return _read_password_file(path)
    if os.environ.get("SNAPBACK_PASSWORD"):
        return os.environ["SNAPBACK_PASSWORD"]
    if not interactive():
        raise UsageError("no passphrase: use --password-file, SNAPBACK_PASSWORD_FILE or SNAPBACK_PASSWORD")
    first = getpass.getpass(prompt)
    if confirm and getpass.getpass("Type it again: ") != first:
        raise UsageError("the two passphrases don't match")
    return first


def repo_path(args) -> str:
    path = args.repo or os.environ.get("SNAPBACK_REPOSITORY")
    if not path:
        raise UsageError("say which repository: --repo PATH or SNAPBACK_REPOSITORY")
    return path


def open_repo(args) -> Repository:
    return Repository.open(repo_path(args), passphrase(args))


def policy_from(args) -> Policy | None:
    p = Policy(**{r: getattr(args, f"keep_{r}") or 0 for r in RULES})
    return None if p.empty() else p


def say(args, *text) -> None:
    if not getattr(args, "quiet", False):
        print(*text)


# -- commands -----------------------------------------------------------------------


def cmd_init(args) -> int:
    path = repo_path(args)
    repo = Repository.init(path, passphrase(args, confirm=True, prompt="New passphrase: "),
                           chunk_size=args.chunk_size * 1024)
    say(args, f"Created an encrypted repository in {repo.path}.")
    say(args, "Keep the passphrase somewhere safe, such as a password manager. "
              "Without it the backups can't be read by anyone, including you.")
    return OK


def cmd_backup(args) -> int:
    excludes = list(args.exclude or [])
    for f in args.exclude_file or []:
        try:
            lines = Path(f).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise UsageError(f"can't read {f}: {exc.strerror or exc}") from None
        excludes += [ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    repo = open_repo(args)
    snap = backup(repo, args.paths, excludes=excludes, host=args.host, tags=args.tag or [], force=args.force)
    s = snap["stats"]
    say(args, f"Snapshot {snap['id'][:8]} saved: {plural(s['files'], 'file')} ({size(s['size'])}) "
              f"in {plural(s['dirs'], 'folder')}.")
    say(args, f"{plural(s['unchanged_files'], 'file')} unchanged since the last backup; "
              f"{size(s['new_data'])} of new data added as {size(s['new_stored'])} "
              f"in {s['seconds']:.1f} s.")
    for w in snap["warnings"]:
        print(f"warning: {w}", file=sys.stderr)
    return PARTIAL if snap["warnings"] else OK


def cmd_snapshots(args) -> int:
    repo = open_repo(args)
    snaps, problems = repo.load_snapshots()
    if args.host:
        snaps = [s for s in snaps if s["host"] == args.host]
    if args.json:
        print(json.dumps([{k: v for k, v in s.items() if k != "entries"} for s in snaps], indent=2))
    else:
        if not snaps:
            print("No snapshots yet.")
        for s in snaps:
            tags = f"  [{', '.join(s['tags'])}]" if s["tags"] else ""
            print(f"{s['id'][:8]}  {when(s['time'])}  {s['host']:<16} {plural(s['stats']['files'], 'file'):>12} "
                  f"{size(s['stats']['size']):>9}  {', '.join(s['paths'])}{tags}")
    for p in problems:
        print(f"error: {p}", file=sys.stderr)
    return FAILED if problems else OK


def cmd_ls(args) -> int:
    repo = open_repo(args)
    snap = repo.resolve(args.snapshot)
    prefix = (args.path or "").replace("\\", "/").strip("/")
    for e in snap["entries"]:
        if prefix and not (e["path"] == prefix or e["path"].startswith(prefix + "/")):
            continue
        if e["type"] == "dir":
            print(f"{'folder':>9}  {e['path']}/")
        elif e["type"] == "symlink":
            print(f"{'link':>9}  {e['path']} -> {e['target']}")
        else:
            print(f"{size(e['size']):>9}  {e['path']}")
    return OK


def cmd_diff(args) -> int:
    repo = open_repo(args)
    snaps, _ = repo.load_snapshots()
    old, new = repo.resolve(args.old, snaps), repo.resolve(args.new, snaps)
    d = diff(old, new)
    for p in d.added:
        print(f"+ {p}")
    for p in d.removed:
        print(f"- {p}")
    for p in d.changed:
        print(f"M {p}")
    if args.metadata:
        for p in d.metadata:
            print(f"T {p}")
    print(f"{len(d.added):,} added ({size(d.added_bytes)}), {len(d.removed):,} removed ({size(d.removed_bytes)}), "
          f"{len(d.changed):,} changed, {len(d.metadata):,} with only a new time or permissions.")
    return OK


def cmd_find(args) -> int:
    repo = open_repo(args)
    snaps, problems = repo.load_snapshots()
    versions = find_versions(snaps, args.pattern)
    if args.json:
        print(json.dumps([{"path": v.path, "host": v.host, "size": v.size, "sha256": v.sha256,
                           "snapshots": [s["id"] for s in v.snapshots]} for v in versions], indent=2))
    else:
        shown = None
        for v in versions:
            if (v.path, v.host) != shown:
                shown = (v.path, v.host)
                print(f"{v.path}  ({v.host})")
            first, last = v.snapshots[0], v.snapshots[-1]
            when_ = when(last["time"]) if first is last else f"{when(first['time'])} to {when(last['time'])}"
            print(f"  {last['id'][:8]}  {size(v.size):>9}  in {plural(len(v.snapshots), 'snapshot')}, {when_}")
        if versions:
            v = versions[0]
            print(f"\nTo get one back: snapback restore {v.snapshots[-1]['id'][:8]} --include '{v.path}' --target FOLDER")
        else:
            print(f"No snapshot has a file matching {args.pattern!r}.")
    for p in problems:
        print(f"error: {p}", file=sys.stderr)
    if problems:
        return FAILED
    return OK if versions else PARTIAL


def cmd_restore(args) -> int:
    repo = open_repo(args)
    snap = repo.resolve(args.snapshot)
    res = restore(repo, snap, args.target, includes=args.include or [], overwrite=args.overwrite,
                  base=getattr(args, "from_path", None))
    say(args, f"Restored {plural(res.files, 'file')} ({size(res.bytes)}), {plural(res.dirs, 'folder')} and "
              f"{plural(res.symlinks, 'link')} from {snap['id'][:8]} ({when(snap['time'])}) into {args.target}.")
    say(args, "Every restored file matched the checksum recorded when it was backed up."
        if not res.errors else "")
    for w in res.warnings:
        print(f"warning: {w}", file=sys.stderr)
    for e in res.errors:
        print(f"error: {e}", file=sys.stderr)
    return PARTIAL if res.errors else OK


def cmd_forget(args) -> int:
    policy = policy_from(args)
    if policy is None:
        raise UsageError("give at least one --keep-... rule, for example --keep-daily 7 --keep-weekly 4")
    repo = open_repo(args)
    decisions = forget(repo, policy, dry_run=args.dry_run)
    removed = [d for d in decisions if not d.keep]
    for d in decisions:
        s = d.snapshot
        verdict = "keep  " if d.keep else ("would remove" if args.dry_run else "removed")
        say(args, f"{verdict} {s['id'][:8]}  {when(s['time'])}  {s['host']}  {', '.join(d.reasons)}".rstrip())
    say(args, f"{policy.describe()}: {plural(len(decisions) - len(removed), 'snapshot')} kept, "
              f"{len(removed)} {'would be ' if args.dry_run else ''}removed.")
    if args.prune and not args.dry_run:
        return cmd_prune(args, repo)
    if removed and not args.dry_run:
        say(args, "Run `snapback prune` to free the space their data used.")
    return OK


def cmd_prune(args, repo: Repository | None = None) -> int:
    repo = repo or open_repo(args)
    r = prune(repo, dry_run=args.dry_run)
    verb = "Would remove" if r.dry_run else "Removed"
    say(args, f"{verb} {plural(r.removed_chunks, 'unused chunk')} ({size(r.removed_bytes)}); "
              f"{plural(r.used_chunks, 'chunk')} still used by {plural(r.snapshots, 'snapshot')}.")
    return OK


def cmd_check(args) -> int:
    repo = open_repo(args)
    read = args.read_data or args.read_data_percent is not None
    pct = args.read_data_percent if args.read_data_percent is not None else 100.0
    if not 0 < pct <= 100:
        raise UsageError("--read-data-percent must be between 0 and 100")
    r = check(repo, read_data=read, percent=pct)
    say(args, f"Checked {plural(r.snapshots, 'snapshot')}, {plural(r.files, 'file')} and "
              f"{plural(r.chunks_used, 'chunk')}" + (f"; decrypted and verified {r.chunks_read:,} of them." if read
                                                     else "; add --read-data to verify their contents too."))
    for b in r.bad_snapshots:
        print(f"error: {b}", file=sys.stderr)
    if r.missing:
        print(f"error: {plural(len(r.missing), 'chunk')} missing", file=sys.stderr)
    if r.damaged:
        print(f"error: {plural(len(r.damaged), 'chunk')} damaged", file=sys.stderr)
    for snap_id, files in r.affected.items():
        print(f"error: snapshot {snap_id[:8]} can't fully restore: {', '.join(files[:10])}"
              + (f" and {len(files) - 10} more" if len(files) > 10 else ""), file=sys.stderr)
    if r.unused_chunks:
        say(args, f"{plural(r.unused_chunks, 'chunk')} no longer used; `snapback prune` removes them.")
    if r.ok:
        say(args, "No problems found.")
        return OK
    return DAMAGED


def cmd_report(args) -> int:
    repo = open_repo(args)
    st = gather(repo, policy=policy_from(args), max_age_hours=args.max_age)
    if args.html:
        Path(args.html).write_text(to_html(st, title=args.title), encoding="utf-8")
        say(args, f"{'Healthy' if st.healthy else 'Needs attention'}; wrote {args.html}")
    else:
        sys.stdout.write(to_text(st))
    return OK if st.healthy else PARTIAL


def cmd_unlock(args) -> int:
    repo = open_repo(args)
    n = repo.remove_locks(all_locks=args.all)
    say(args, f"Removed {plural(n, 'lock')}.")
    return OK


def cmd_passwd(args) -> int:
    repo = open_repo(args)
    if args.new_password_file:
        new = _read_password_file(args.new_password_file)
    else:
        if not interactive():
            raise UsageError("give --new-password-file when not running interactively")
        new = getpass.getpass("New passphrase: ")
        if getpass.getpass("Type it again: ") != new:
            raise UsageError("the two passphrases don't match")
    repo.change_passphrase(new)
    say(args, "Passphrase changed. The old one no longer opens this repository.")
    return OK


# -- argument parsing --------------------------------------------------------------------


PERIODS = {"hourly": "hours", "daily": "days", "weekly": "weeks", "monthly": "months", "yearly": "years"}


def _keep_args(p) -> None:
    p.add_argument("--keep-last", type=int, metavar="N", help="keep the newest N snapshots")
    for rule, periods in PERIODS.items():
        p.add_argument(f"--keep-{rule}", type=int, metavar="N",
                       help=f"keep the newest snapshot in each of the last N {periods} that have one")


def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-r", "--repo", help="repository folder (or set SNAPBACK_REPOSITORY)")
    common.add_argument("--password-file", help="file whose first line is the passphrase (or SNAPBACK_PASSWORD_FILE)")
    common.add_argument("-q", "--quiet", action="store_true", help="only print warnings and errors")

    ap = argparse.ArgumentParser(
        prog="snapback",
        description="Encrypted, deduplicated backups you can check and restore.",
        epilog="Exit codes: 0 ok, 1 finished with some files skipped or not restored, "
               "2 couldn't run, 3 check found missing or damaged data.",
    )
    ap.add_argument("--version", action="version", version=f"snapback {__version__}")
    sub = ap.add_subparsers(dest="command", required=True, metavar="command")

    p = sub.add_parser("init", parents=[common], help="create a new encrypted repository")
    p.add_argument("--chunk-size", type=int, default=1024, metavar="KiB", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("backup", parents=[common], help="back up folders and files")
    p.add_argument("paths", nargs="+")
    p.add_argument("-e", "--exclude", action="append", metavar="PATTERN",
                   help="skip matching files or folders, e.g. '*.tmp' or 'home/*/Downloads' (repeatable)")
    p.add_argument("--exclude-file", action="append", metavar="FILE", help="file of patterns, one per line")
    p.add_argument("--tag", action="append", help="label this snapshot (repeatable)")
    p.add_argument("--host", help="machine name to record (default: this computer's name)")
    p.add_argument("--force", action="store_true", help="read every file, even unchanged ones")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("snapshots", parents=[common], help="list snapshots")
    p.add_argument("--host")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_snapshots)

    p = sub.add_parser("ls", parents=[common], help="list the files in a snapshot")
    p.add_argument("snapshot", help="snapshot id (or the start of it), or 'latest'")
    p.add_argument("path", nargs="?", help="only show this folder")
    p.set_defaults(func=cmd_ls)

    p = sub.add_parser("diff", parents=[common], help="show what changed between two snapshots")
    p.add_argument("old")
    p.add_argument("new")
    p.add_argument("--metadata", action="store_true", help="also list files whose only change is time or permissions")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser("find", parents=[common], help="find a file, and every version of it, in all snapshots")
    p.add_argument("pattern", help="a name such as 'budget*.xlsx', or a stored path such as 'home/*/notes.txt'")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("restore", parents=[common], help="restore files from a snapshot")
    p.add_argument("snapshot", help="snapshot id (or the start of it), or 'latest'")
    p.add_argument("-t", "--target", required=True, help="folder to restore into")
    p.add_argument("-i", "--include", action="append", metavar="PATH",
                   help="only restore this file or folder, as shown by `snapback ls` (repeatable)")
    p.add_argument("--from", dest="from_path", metavar="PATH",
                   help="restore only this folder or file, straight into the target instead of under its full path")
    p.add_argument("--overwrite", action="store_true", help="replace files that already exist in the target")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("forget", parents=[common], help="remove snapshots a retention policy doesn't keep")
    _keep_args(p)
    p.add_argument("--dry-run", action="store_true", help="only show what would be removed")
    p.add_argument("--prune", action="store_true", help="also free the space afterwards")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("prune", parents=[common], help="delete data no snapshot uses any more")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("check", parents=[common], help="check the repository for missing or damaged data")
    p.add_argument("--read-data", action="store_true", help="decrypt every chunk and verify it")
    p.add_argument("--read-data-percent", type=float, metavar="N", help="verify a random N%% of chunks")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("report", parents=[common], help="summarise backup health, as text or HTML")
    p.add_argument("--html", metavar="FILE", help="write an HTML report")
    p.add_argument("--title", default="Backup report")
    p.add_argument("--max-age", type=float, default=26, metavar="HOURS",
                   help="flag a machine whose last backup is older than this (default 26)")
    _keep_args(p)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("unlock", parents=[common], help="remove locks left by a backup that was killed")
    p.add_argument("--all", action="store_true", help="remove every lock, not only ones known to be stale")
    p.set_defaults(func=cmd_unlock)

    p = sub.add_parser("passwd", parents=[common], help="change the repository passphrase")
    p.add_argument("--new-password-file")
    p.set_defaults(func=cmd_passwd)
    return ap


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:  # a file name the console can't show must not stop a backup
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except WrongPassphrase:
        print("error: wrong passphrase", file=sys.stderr)
    except (UsageError, BackupError, RestoreError, LockError, RepoError, CryptoError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("stopped; nothing half-written was left in the repository", file=sys.stderr)
    return FAILED
