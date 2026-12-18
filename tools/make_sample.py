"""Build the example report in docs/ from an invented office.

A file server (fs01) backs up its shared folder every night at 01:30 and
applies the retention policy afterwards; a laptop backs up its Documents
folder after work on weekdays but hasn't been switched on since Monday.
Eleven weeks are simulated with real files, real backups and a real check,
and the report is generated as it would look at 08:00 on Friday 18 Dec 2026.

    python tools/make_sample.py SHARE_DIR LAPTOP_DIR    (e.g. /srv/share /home/grace/Documents)
"""

from __future__ import annotations

import random
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from snapback.backup import backup
from snapback.maintenance import check, forget, prune
from snapback.repo import Repository
from snapback.report import gather, to_html, to_text
from snapback.retention import Policy

EAT = timezone(timedelta(hours=3))
START = datetime(2026, 10, 2, tzinfo=EAT)
END = datetime(2026, 12, 18, tzinfo=EAT)
POLICY = Policy(daily=7, weekly=4, monthly=6)
rng = random.Random(2026)

CLIENTS = ["Mbegu Ltd", "Kilima Farms", "Pwani Logistics", "Jua Solar", "Tumaini School"]


def blob(n: int) -> bytes:
    return rng.randbytes(n)


def text(n: int) -> bytes:
    words = "invoice payment delivery quantity balance shilling order received approved pending".split()
    return (" ".join(rng.choice(words) for _ in range(n // 8)) + "\n").encode()


def put(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def seed_share(share: Path) -> None:
    for client in CLIENTS:
        put(share / "Clients" / client / "contract.pdf", blob(rng.randint(150_000, 400_000)))
        put(share / "Clients" / client / "notes.docx", text(30_000))
    put(share / "Finance" / "ledger 2026.xlsx", blob(900_000))
    put(share / "Finance" / "KRA" / "VAT returns 2026.xlsx", blob(250_000))
    put(share / "HR" / "staff handbook.pdf", blob(2_400_000))
    put(share / "HR" / "leave tracker.xlsx", blob(80_000))
    put(share / "Templates" / "letterhead.dotx", blob(60_000))
    put(share / "Templates" / "invoice.xltx", blob(45_000))
    for i in range(12):
        put(share / "Photos" / "site visits" / f"IMG_{4100 + i}.jpg", blob(rng.randint(1_500_000, 3_000_000)))


def workday_share(share: Path, day: datetime) -> None:
    if day.weekday() >= 5:
        return
    month = day.strftime("%Y-%m")
    # The ledger is edited daily: a few blocks change, the rest stays.
    ledger = share / "Finance" / "ledger 2026.xlsx"
    data = bytearray(ledger.read_bytes())
    data[-30_000:] = blob(30_000)
    ledger.write_bytes(bytes(data) + blob(rng.randint(2_000, 9_000)))
    for _ in range(rng.randint(1, 3)):
        client = rng.choice(CLIENTS)
        n = rng.randint(1000, 9999)
        put(share / "Clients" / client / "invoices" / month / f"INV-{n}.pdf", blob(rng.randint(40_000, 120_000)))
    if rng.random() < 0.3:
        put(share / "Photos" / "site visits" / f"IMG_{rng.randint(5000, 9999)}.jpg", blob(2_200_000))
    if day.day == 1 or (day.day <= 3 and day.weekday() == 0):
        put(share / "Finance" / "payroll" / f"payroll {month}.xlsx", blob(120_000))


def seed_laptop(laptop: Path) -> None:
    put(laptop / "CV - Grace Wanjiru.docx", text(40_000))
    put(laptop / "Board pack Q3.pptx", blob(4_000_000))
    put(laptop / "Budget proposal 2027.xlsx", blob(300_000))


def workday_laptop(laptop: Path, day: datetime) -> None:
    put(laptop / "Budget proposal 2027.xlsx", blob(300_000 + day.day * 1000))
    if rng.random() < 0.4:
        put(laptop / "Meeting notes" / f"{day:%Y-%m-%d}.docx", text(12_000))


def main(share: Path, laptop: Path) -> None:
    for d in (share, laptop):
        if d.exists():
            raise SystemExit(f"{d} already exists; give folders that don't")
    created = [p for d in (share, laptop) for p in [d, *d.parents] if not p.exists()]
    seed_share(share)
    seed_laptop(laptop)
    work = Path(tempfile.mkdtemp(prefix="snapback-sample-"))
    repo = Repository.init(work / "repo", "sample passphrase")

    day = START
    while day <= END:
        # the server, every night at 01:30, for the day before
        workday_share(share, day - timedelta(days=1))
        backup(repo, [share], host="fs01", now=day.replace(hour=1, minute=30))
        forget(repo, POLICY)
        if day.weekday() == 6:
            prune(repo)
        if day.weekday() == 3:  # Thursday nights: read 20% of the data
            check(repo, read_data=True, percent=20, now=day.replace(hour=3))
        # the laptop, weekdays at 17:40, until it stops after Monday 14 Dec
        if day.weekday() < 5 and day <= datetime(2026, 12, 14, tzinfo=EAT):
            workday_laptop(laptop, day)
            backup(repo, [laptop], host="grace-laptop", now=day.replace(hour=17, minute=40))
            forget(repo, POLICY)
        day += timedelta(days=1)

    prune(repo)
    check(repo, read_data=True, now=END.replace(hour=3, minute=10))
    st = gather(repo, policy=POLICY, now=END.replace(hour=8))
    out = Path(__file__).resolve().parent.parent / "docs"
    (out / "sample-report.html").write_text(to_html(st, title="Backup report: Kilimo Office"), encoding="utf-8")
    print(to_text(st))
    shutil.rmtree(work)
    for d in (share, laptop):
        shutil.rmtree(d)
    for p in sorted(created, key=lambda p: len(p.parts), reverse=True):
        if p.exists() and not any(p.iterdir()):
            p.rmdir()  # only folders this script made


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
