"""End-to-end run of the installed `snapback` command, on Linux or Windows.

It builds a small office share, then backs it up, changes it, restores old
and new versions, recovers from a simulated ransomware attack, applies a
retention policy, and finally damages the repository on purpose to make sure
`check` notices. Every step compares real files on disk.

    python tools/e2e.py OUT_DIR
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from snapback.backup import source_key

WINDOWS = os.name == "nt"
PASSPHRASE = "e2e: correct horse battery staple"


def log(msg: str) -> None:
    print(f"[e2e] {msg}", flush=True)


def run(*args, expect: int = 0, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", **(env_extra or {}))
    r = subprocess.run(["snapback", *args], capture_output=True, text=True, env=env, encoding="utf-8")
    shown = " ".join(str(a) for a in args)
    print(f"$ snapback {shown}\n{r.stdout}{r.stderr}".rstrip(), flush=True)
    if r.returncode != expect:
        raise SystemExit(f"FAILED: `snapback {shown}` exited {r.returncode}, expected {expect}")
    return r


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {what}")
    log(f"ok: {what}")


def snapshot_tree(root: Path, skip=()) -> dict:
    found = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if rel in skip:
                continue
            if p.is_symlink() or (WINDOWS and p.is_junction()):
                found[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                found[rel] = ("dir",)
            else:
                st = p.stat()
                mode = st.st_mode & 0o777 if not WINDOWS else bool(st.st_mode & 0o200)
                found[rel] = ("file", p.read_bytes(), mode, st.st_mtime_ns)
        dirnames[:] = [d for d in dirnames if not (Path(dirpath, d).is_symlink()
                                                     or (WINDOWS and Path(dirpath, d).is_junction()))]
    return found


def same(a: dict, b: dict, what: str) -> None:
    if a != b:
        only_a = sorted(set(a) - set(b))
        only_b = sorted(set(b) - set(a))
        differ = sorted(k for k in set(a) & set(b) if a[k] != b[k])
        raise SystemExit(f"FAILED: {what}\n  only in first: {only_a}\n  only in second: {only_b}\n  differ: {differ}")
    log(f"ok: {what} ({len(a)} entries identical, including contents, permissions and times)")


def build_share(src: Path) -> None:
    files = {
        "Finance/Budget 2027.xlsx": os.urandom(300_000),
        "Finance/Payroll/December.csv": "name,net\nGrace Wanjiru,85000\n" * 50,
        "Finance/Payroll/November.csv": "name,net\nGrace Wanjiru,85000\n" * 49,
        "Documents/Ripoti ya Mwaka – 2026.docx": os.urandom(120_000),
        "Documents/Mkataba wa Kazi (signed).pdf": os.urandom(80_000),
        "Documents/notes.txt": "Renew the KRA PIN for the new hire\n",
        "Media/office-party.mp4": os.urandom(3_500_000),
        "Templates/letterhead.dotx": os.urandom(40_000),
        "Templates/empty.txt": b"",
        "Sales/~$leads.xlsx": "Excel lock file",
        "Sales/leads.xlsx": os.urandom(60_000),
    }
    for rel, data in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
    (src / "Archive" / "2019" / "Empty folder").mkdir(parents=True)
    (src / "Templates" / "letterhead.dotx").chmod(0o444)  # read-only
    if WINDOWS:
        # An old-style profile junction that points back up the tree.
        subprocess.run(["cmd", "/c", "mklink", "/J", str(src / "Archive" / "loop"), str(src)],
                       check=True, capture_output=True)
    else:
        (src / "Finance" / "Payroll" / "December.csv").chmod(0o600)
        os.symlink("Documents/notes.txt", src / "notes-shortcut")
    old = time.time() - 86400 * 30
    for p in sorted(src.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if not p.is_symlink() and not (WINDOWS and p.is_junction()):
            os.utime(p, (old, old))


def main(out: Path) -> None:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    src, repo = out / "share", out / "repo"
    pw = out / "backup.pass"
    pw.write_text(PASSPHRASE + "\n", encoding="utf-8")
    if not WINDOWS:
        pw.chmod(0o600)
    os.environ.update(SNAPBACK_REPOSITORY=str(repo), SNAPBACK_PASSWORD_FILE=str(pw))
    os.environ.pop("SNAPBACK_PASSWORD", None)
    key = source_key(str(src.resolve()))
    skip = {"Archive/loop"} if WINDOWS else set()

    log("1. build a small office share and back it up")
    build_share(src)
    run("init")
    run("backup", str(src), "--exclude", "~$*", "--tag", "nightly")
    first_tree = snapshot_tree(src, skip | {"Sales/~$leads.xlsx"})
    snaps = json.loads(run("snapshots", "--json").stdout)
    check(len(snaps) == 1 and snaps[0]["stats"]["files"] == 10, "first snapshot holds the 10 files (lock file excluded)")
    if WINDOWS:
        listing = run("ls", "latest").stdout
        check(f"{key}/Archive/loop ->" in listing, "the looping junction was recorded as a link, not followed")

    log("2. a day of work: edit, add, delete, append")
    (src / "Documents" / "notes.txt").write_text("Renew the KRA PIN\nOrder toner\n", encoding="utf-8")
    (src / "Sales" / "January targets.xlsx").write_bytes(os.urandom(50_000))
    (src / "Finance" / "Payroll" / "November.csv").unlink()
    with open(src / "Media" / "office-party.mp4", "ab") as f:
        f.write(os.urandom(10_000))
    run("backup", str(src), "--exclude", "~$*")
    snaps = json.loads(run("snapshots", "--json").stdout)
    s = snaps[1]["stats"]
    check(s["unchanged_files"] == 7, "7 untouched files were not read again")
    check(s["new_data"] < 1_200_000, f"only {s['new_data']:,} bytes of new data stored for the changes")
    d = run("diff", snaps[0]["id"][:8], snaps[1]["id"][:8]).stdout
    check(f"+ {key}/Sales/January targets.xlsx" in d and f"- {key}/Finance/Payroll/November.csv" in d
          and f"M {key}/Documents/notes.txt" in d and f"M {key}/Media/office-party.mp4" in d
          and "2 changed" in d, "diff lists exactly the added, removed and changed files")
    second_tree = snapshot_tree(src, skip | {"Sales/~$leads.xlsx"})

    log("3. restore yesterday's version somewhere else")
    run("restore", snaps[0]["id"][:8], "--target", str(out / "restore-1"))
    restored = out / "restore-1" / Path(*key.split("/"))
    same(snapshot_tree(restored, skip), first_tree, "restored first snapshot matches the share as it was")

    log("4. ransomware encrypts the Finance folder; put it back in place")
    for p in (src / "Finance").rglob("*"):
        if p.is_file():
            p.chmod(0o644)
            p.write_bytes(b"ENCRYPTED BY RANSOMWARE " + os.urandom(64))
    (src / "Finance" / "HOW_TO_PAY.txt").write_text("send bitcoin", encoding="utf-8")
    r = run("restore", "latest", "--from", f"{key}/Finance", "--target", str(src / "Finance"), expect=2)
    check("already exist" in r.stderr, "restore won't overwrite files without --overwrite")
    run("restore", "latest", "--from", f"{key}/Finance", "--target", str(src / "Finance"), "--overwrite")
    finance_now = snapshot_tree(src / "Finance", {"HOW_TO_PAY.txt"})
    finance_then = {k[len("Finance/"):]: v for k, v in second_tree.items() if k.startswith("Finance/")}
    same(finance_now, finance_then, "Finance is back exactly as it was before the attack")
    (src / "Finance" / "HOW_TO_PAY.txt").unlink()  # restore adds files back; it never deletes

    log("5. verify every chunk")
    run("check", "--read-data")

    log("6. a lock left by another machine")
    (repo / "locks" / "remote").write_text(json.dumps(
        {"exclusive": True, "purpose": "prune", "host": "fs02", "pid": 4242, "time": "2026-12-18T01:00:00+03:00"}))
    r = run("backup", str(src), expect=2)
    check("in use: prune on fs02" in r.stderr, "a backup won't start while another machine prunes")
    run("unlock", "--all")

    log("7. the wrong passphrase")
    bad = out / "wrong.pass"
    bad.write_text("not it\n", encoding="utf-8")
    if not WINDOWS:
        bad.chmod(0o600)
    r = run("snapshots", expect=2, env_extra={"SNAPBACK_PASSWORD_FILE": str(bad)})
    check("wrong passphrase" in r.stderr, "the wrong passphrase opens nothing")

    log("8. retention: keep only the newest snapshot, free the space")
    before = sum(f.stat().st_size for f in (repo / "objects").rglob("*") if f.is_file())
    run("forget", "--keep-last", "1", "--prune")
    after = sum(f.stat().st_size for f in (repo / "objects").rglob("*") if f.is_file())
    check(len(json.loads(run("snapshots", "--json").stdout)) == 1, "one snapshot left")
    check(after < before, f"prune freed {before - after:,} bytes (November payroll and old versions)")
    run("check", "--read-data")
    run("restore", "latest", "--target", str(out / "restore-2"))
    same(snapshot_tree(out / "restore-2" / Path(*key.split("/")), skip), second_tree,
         "the remaining snapshot still restores completely")

    log("9. HTML report")
    run("report", "--html", str(out / "report.html"), "--keep-daily", "7")
    check("Backups are healthy" in (out / "report.html").read_text(encoding="utf-8"), "report says healthy")

    log("10. damage one chunk on disk on purpose")
    chunks = sorted(f for f in (repo / "objects").rglob("*") if f.is_file())
    victim = max(chunks, key=lambda f: f.stat().st_size)
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 0xFF
    victim.write_bytes(bytes(data))
    r = run("check", expect=0)
    check("No problems" in r.stdout, "a quick check can't see damage inside a chunk")
    r = run("check", "--read-data", expect=3)
    check("1 chunk damaged" in r.stderr and "office-party.mp4" in r.stderr, "a full check finds it and names the file")
    r = run("restore", "latest", "--target", str(out / "restore-3"), expect=1)
    check(r.stderr.count("error:") == 1 and "office-party.mp4" in r.stderr, "only that one file can't be restored")
    check(not (out / "restore-3" / Path(*key.split("/")) / "Media" / "office-party.mp4").exists(),
          "no corrupt copy of it was written")
    run("report", "--html", str(out / "report-after-damage.html"), expect=1)

    log("all steps passed")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "e2e-out").resolve())
