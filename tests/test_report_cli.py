import os
import re
import subprocess
import sys

import pytest

from conftest import FAST_KDF, at, write
from snapback.backup import backup
from snapback.cli import main
from snapback.maintenance import check
from snapback.repo import Repository
from snapback.report import gather, to_html, to_text
from snapback.retention import Policy


def test_report_healthy_then_stale(repo, tmp_path):
    write(tmp_path / "src" / "a.txt", "a")
    backup(repo, [tmp_path / "src"], host="fs01", now=at(0))
    check(repo, read_data=True)
    fresh = gather(repo, now=at(0, 9))
    assert fresh.healthy and fresh.problems == []
    late = gather(repo, now=at(2, 9))
    assert not late.healthy
    assert late.problems == ["No backup of fs01 (" + str(tmp_path / "src") + ") since 01 Sep 2026 02:00, 2 days ago."]


def test_report_flags_a_failed_check_and_skipped_files(repo, tmp_path):
    write(tmp_path / "src" / "a.bin", os.urandom(1000))
    snap = backup(repo, [tmp_path / "src"], now=at(0))
    oid = snap["entries"][-1]["chunks"][0]
    (repo.path / "objects" / oid[:2] / oid).unlink()
    check(repo)
    st = gather(repo, now=at(0, 3))
    assert any("1 missing chunk" in p for p in st.problems)


def test_report_never_checked_is_a_note_not_a_problem(repo, tmp_path):
    write(tmp_path / "src" / "a.txt", "a")
    backup(repo, [tmp_path / "src"], now=at(0))
    st = gather(repo, now=at(0, 1))
    assert st.healthy and any("never been checked" in n for n in st.notes)


def test_html_report_escapes_file_names_and_shows_policy(repo, tmp_path):
    name = "<img src=x onerror=alert(1)>.txt" if os.name == "posix" else "report & summary.txt"
    write(tmp_path / "src" / name, "x")
    for day in range(10):
        backup(repo, [tmp_path / "src"], host="fs<01>", now=at(day))
    snap = repo.resolve("latest")
    snap["warnings"] = [f"/srv/{name}: skipped, permission denied"]
    repo.save_snapshot(snap)
    html = to_html(gather(repo, policy=Policy(daily=3), now=at(9, 5)))
    assert "<img" not in html and "fs<01>" not in html
    assert "fs&lt;01&gt;" in html
    assert "default-src 'none'" in html
    assert html.count("Removed by policy") == 7 and html.count("Kept: ") == 3
    text = to_text(gather(repo, policy=Policy(daily=3), now=at(9, 5)))
    assert text.count("remove") == 7


# -- command line ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SNAPBACK_REPOSITORY", str(tmp_path / "repo"))
    monkeypatch.setenv("SNAPBACK_PASSWORD", "correct horse battery staple")
    Repository.init(tmp_path / "repo", "correct horse battery staple", kdf=FAST_KDF)
    write(tmp_path / "src" / "Documents" / "cv.docx", os.urandom(5000))
    write(tmp_path / "src" / "Documents" / "~$cv.docx", "lock")
    return tmp_path


def test_cli_backup_list_restore(cli_env, capsys):
    t = cli_env
    assert main(["backup", str(t / "src"), "-e", "~$*"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"Snapshot [0-9a-f]{8} saved: 1 file", out)
    assert main(["snapshots"]) == 0
    assert main(["ls", "latest"]) == 0
    assert "cv.docx" in capsys.readouterr().out
    assert main(["restore", "latest", "-t", str(t / "out")]) == 0
    assert "matched the checksum" in capsys.readouterr().out
    assert main(["restore", "latest", "-t", str(t / "out")]) == 2  # would overwrite
    assert "already exist" in capsys.readouterr().err


def test_cli_wrong_passphrase(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("SNAPBACK_PASSWORD", "wrong")
    assert main(["snapshots"]) == 2
    assert "wrong passphrase" in capsys.readouterr().err


def test_cli_passphrase_file_and_permission_warning(cli_env, monkeypatch, capsys):
    monkeypatch.delenv("SNAPBACK_PASSWORD")
    pw = cli_env / "backup.pass"
    pw.write_text("correct horse battery staple\n")
    if os.name == "posix":
        pw.chmod(0o644)
    assert main(["snapshots", "--password-file", str(pw)]) == 0
    if os.name == "posix":
        assert "can be read by other users" in capsys.readouterr().err


def test_cli_check_exit_code_on_damage(cli_env, capsys):
    main(["backup", str(cli_env / "src"), "-q"])
    assert main(["check", "--read-data"]) == 0
    objects = cli_env / "repo" / "objects"
    victim = next(p for p in objects.rglob("*") if p.is_file())
    victim.write_bytes(b"\x00" * victim.stat().st_size)
    assert main(["check", "--read-data"]) == 3
    err = capsys.readouterr().err
    assert "damaged" in err and "can't fully restore" in err


def test_cli_forget_needs_a_rule(cli_env, capsys):
    assert main(["forget"]) == 2
    assert "--keep" in capsys.readouterr().err


def test_cli_report_html(cli_env, capsys):
    main(["backup", str(cli_env / "src"), "-q"])
    assert main(["report", "--html", str(cli_env / "r.html"), "--keep-daily", "7"]) == 0
    assert "Backups are healthy" in (cli_env / "r.html").read_text()


def test_cli_change_passphrase(cli_env, monkeypatch):
    new = cli_env / "new.pass"
    new.write_text("a new long passphrase\n")
    assert main(["passwd", "--new-password-file", str(new)]) == 0
    assert main(["snapshots", "-q"]) == 2
    monkeypatch.setenv("SNAPBACK_PASSWORD", "a new long passphrase")
    assert main(["snapshots", "-q"]) == 0


def test_cli_no_passphrase_when_not_interactive(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SNAPBACK")}
    # With input from the null device, as under a scheduler. On Windows NUL
    # pretends to be a terminal, so this would hang if that weren't handled.
    r = subprocess.run([sys.executable, "-m", "snapback", "snapshots", "-r", str(tmp_path)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 2 and "no passphrase" in r.stderr


def test_cli_example_exclude_file(cli_env, capsys):
    from pathlib import Path

    write(cli_env / "src" / "Thumbs.db", "x")
    write(cli_env / "src" / "app" / "node_modules" / "lib.js", "x")
    excludes = Path(__file__).resolve().parent.parent / "examples" / "excludes.txt"
    assert main(["backup", str(cli_env / "src"), "--exclude-file", str(excludes), "-q"]) == 0
    main(["ls", "latest"])
    out = capsys.readouterr().out
    assert "cv.docx" in out
    assert "~$cv.docx" not in out and "Thumbs.db" not in out and "node_modules" not in out


def test_cli_find(cli_env, capsys):
    main(["backup", str(cli_env / "src"), "-q"])
    name = next(p for p in (cli_env / "src").rglob("*") if p.is_file()).name
    capsys.readouterr()
    assert main(["find", name.upper()]) == 0
    out = capsys.readouterr().out
    assert name in out and "snapback restore" in out
    assert main(["find", "no-such-file.txt"]) == 1
    assert "No snapshot has a file" in capsys.readouterr().out
