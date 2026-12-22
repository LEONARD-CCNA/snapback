# snapback

[![tests](https://github.com/LEONARD-CCNA/snapback/actions/workflows/tests.yml/badge.svg)](https://github.com/LEONARD-CCNA/snapback/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

`snapback` backs up folders on Windows or Linux into an encrypted repository, on a USB drive, a second disk or
a network share. It's built for the small office whose "backup" is someone copying the shared drive to an
external disk now and then:

- **Every backup is a full snapshot you can restore from**, but only changed data is stored. A file that hasn't
  changed isn't even read again, and identical files across folders and machines are stored once.
- **Everything is encrypted** with AES-256 before it's written, so a lost backup drive gives away nothing.
- **Restores are checked.** Each restored file is compared with the checksum taken when it was backed up, and
  a damaged file is reported, never written half-correct.
- **Old snapshots are thinned out by a policy**, such as "keep 7 daily, 4 weekly, 6 monthly", and the space is
  freed.
- **It tells you when something is wrong**: a machine that stopped backing up, files that were skipped, or
  data damaged on the backup disk.

![Example report](docs/report.png)

**[Open the example report](https://leonard-ccna.github.io/snapback/sample-report.html)** for an invented
office: eleven weeks of nightly file server backups and a laptop that stopped backing up on Monday. It was
made by [`tools/make_sample.py`](tools/make_sample.py) from real files, backups and checks.

## Why

Most small offices find out whether their backups work on the day they need them. The external disk turns out
to be weeks old, it holds one copy that ransomware has already encrypted, or nobody knows how to get one folder
back. The rule of thumb is **3-2-1**: three copies of your data, on two kinds of storage, one of them away from
the office. `snapback` makes the copies cheap, keeps old versions so you can go back to before the problem
started, and checks they can really be restored.

## Quick start

```sh
pip install git+https://github.com/LEONARD-CCNA/snapback.git

snapback init -r /mnt/backup-disk/office                     # asks for a passphrase twice
snapback backup -r /mnt/backup-disk/office /srv/share --exclude-file examples/excludes.txt
snapback snapshots -r /mnt/backup-disk/office
snapback restore -r /mnt/backup-disk/office latest --target /tmp/restored
```

On Windows the same commands work with Windows paths, for example
`snapback backup -r E:\Backups\office C:\Users\grace\Documents`.

Set `SNAPBACK_REPOSITORY` so you don't need `-r` every time. For scheduled backups, put the passphrase in a
file that only the backup account can read and set `SNAPBACK_PASSWORD_FILE` (on Linux, `snapback` warns if
other users can read it).

**Keep the passphrase in a password manager.** Without it nobody can read the backups, including you.

## Everyday commands

| Command | What it does |
| --- | --- |
| `backup PATH...` | Take a snapshot. `--exclude '*.tmp'` and `--exclude-file` skip things; `--tag` labels it |
| `snapshots` | List snapshots (`--json` for scripts) |
| `ls SNAPSHOT [FOLDER]` | List the files in a snapshot |
| `find PATTERN` | Find a file by name in every snapshot, with each version of it, its size and when it was there |
| `diff OLD NEW` | Show files added, removed and changed between two snapshots |
| `restore SNAPSHOT --target DIR` | Restore everything, or `--include PATH` for part of it |
| `restore SNAPSHOT --from FOLDER --target DIR --overwrite` | Put one folder back where it was |
| `forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune` | Apply a retention policy and free the space |
| `check --read-data` | Decrypt and verify every chunk; `--read-data-percent 10` for a nightly sample |
| `report --html report.html` | Health report: stale machines, skipped files, failed checks |
| `passwd` | Change the passphrase without re-encrypting anything |
| `unlock` | Remove locks left by a backup that was killed |

A snapshot can be named by the start of its id (`3b5e8c4d`) or `latest`.

### Getting files back after ransomware

```sh
snapback snapshots                         # find the last snapshot from before the attack
snapback diff 7d2d49a6 latest              # see what the attack changed
snapback restore 7d2d49a6 --from srv/share/Finance --target /srv/share/Finance --overwrite
```

`restore` puts files back but never deletes anything, so files the attack left behind (ransom notes,
renamed copies) are still there to clean up or keep as evidence.

### Running it every night

Linux, with cron (`crontab -e` as the backup user). Back up at 01:30, apply the retention policy, and verify
a fifth of the data every Thursday so that everything is read about once a month:

```
SNAPBACK_REPOSITORY=/mnt/backup/office
SNAPBACK_PASSWORD_FILE=/etc/snapback.pass
30 1 * * * snapback backup -q /srv/share --exclude-file /etc/snapback-excludes.txt; snapback forget -q --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
0 3 * * 4 snapback check -q --read-data-percent 20
```

Windows, with Task Scheduler. Install Python for all users, then save this as
`C:\ProgramData\snapback\nightly.cmd`:

```bat
set SNAPBACK_REPOSITORY=E:\Backups\office
set SNAPBACK_PASSWORD_FILE=C:\ProgramData\snapback\passphrase.txt
snapback backup -q C:\Users\grace\Documents --exclude-file C:\ProgramData\snapback\excludes.txt
snapback forget -q --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune
```

and from an administrator command prompt, lock down the passphrase file and schedule the script:

```bat
icacls C:\ProgramData\snapback\passphrase.txt /inheritance:r /grant:r SYSTEM:R Administrators:R
schtasks /Create /TN "Nightly backup" /SC DAILY /ST 01:30 /RU SYSTEM /TR C:\ProgramData\snapback\nightly.cmd
```

The exit code tells a scheduler or monitoring tool what happened: **0** done, **1** done but some files were
skipped or couldn't be restored, **2** couldn't run (wrong passphrase, repository in use), **3** `check` found
missing or damaged data.

## How it works

```
repository/
  config            format version and the master key, encrypted with the passphrase
  objects/ab/ab12…  file data, in chunks of up to 1 MiB: compressed, then encrypted
  snapshots/…       one encrypted list of files per backup
  state/last-check  result of the last check, for the report
  locks/            who is using the repository
```

- **Chunks and deduplication.** Files are cut into chunks of up to 1 MiB. Each chunk is named by an HMAC-SHA256
  of its contents, so a chunk that's already stored is never stored twice. The HMAC key is secret, so someone
  with the repository but not the passphrase can't test whether a known file is in it.
- **Incremental by default.** A file whose size, modification time and inode match the previous snapshot of
  the same folders is reused without being read. `--force` reads everything.
- **Encryption.** A random 512-bit master key: half for AES-256-GCM, half for naming chunks. The passphrase
  only unlocks the master key, through scrypt, which makes guessing slow. Every chunk and snapshot is
  authenticated and bound to its own name, so changing, truncating or swapping files in the repository is
  detected.
- **Nothing half-written.** Everything is written to `tmp/`, flushed to disk, then renamed into place. A
  snapshot is only saved after all its chunks, so a backup that is interrupted (power cut, disk unplugged)
  leaves at most some unused chunks, which `prune` removes.
- **Locks.** Several backups can run at once, from different machines, but `forget` and `prune` need the
  repository to themselves. Otherwise prune could delete a chunk a running backup is about to rely on.
  Prune also refuses to run if any snapshot can't be read.

### What restore refuses to do

Restoring is often done as an administrator, so it is careful about where files land:

- It won't overwrite existing files without `--overwrite`, and it checks for clashes before writing anything.
- Paths in a snapshot that are absolute or contain `..` are refused, even though snapshots are authenticated.
- It never writes through a link. Links are restored last, and a file whose folder resolves outside the
  target is refused.
- setuid and setgid bits aren't restored.
- Files go to a temporary name first and are only renamed once their checksum matches.

## Tests

```sh
pip install -e ".[dev]"
pytest
```

73 tests cover encryption and tamper detection, deduplication and incremental backups, exclusions, restores
of every kind (one folder, one file, an older version, in place), forged snapshots that try to escape the
target, retention rules, prune, damage detection, the report and the command line. CI runs them on Ubuntu
with Python 3.11, 3.12 and 3.13, and on Windows, where the six that need Linux links or permissions are
skipped.

[`tools/e2e.py`](tools/e2e.py) also runs on every push, on both **Ubuntu and Windows**. It installs the
command and drives it like a person would against an invented office share:

1. Back up the share, then a day of edits, and check the second backup stored only the changes.
2. Restore yesterday's version and compare every file byte for byte, with its permissions and timestamps.
3. "Encrypt" the Finance folder like ransomware would, and put it back in place with `--from --overwrite`.
4. Check that a lock from another machine and a wrong passphrase both stop it.
5. Apply a retention policy, prune, and restore the remaining snapshot completely.
6. Damage one chunk on disk and check that `check --read-data` finds it and names the file, and that restore
   recovers every other file and writes no corrupt copy.

On Windows it also checks that a folder junction pointing back up the tree is recorded as a link instead of
being followed forever.

## What I practised

| Course | Where it shows up |
| --- | --- |
| Google IT Support: System Administration and IT Infrastructure Services | backup and recovery planning, the 3-2-1 rule, scheduled tasks, testing restores |
| Google IT Support: IT Security | AES, HMAC and password hashing (scrypt), protecting data at rest |
| Google IT Support: Operating Systems | file systems, permissions, links and junctions on Linux and Windows |
| Cisco Network Defense | cryptography, data integrity and recovering from ransomware |
| KCA University: Software Testing | unit tests plus end-to-end runs on real Windows and Linux machines |

## Limitations

- Fixed-size chunks: inserting data in the middle of a big file stores everything after that point again.
  Appending to a file, the common case for mail archives and logs, stores only the new part.
- Files open in another program on Windows (an Outlook `.pst`, a running database) may be skipped or caught
  mid-write, because there's no Volume Shadow Copy support. Close them first, or back up their exports.
- Windows permissions (ACLs), Linux owners and extended attributes aren't saved; file contents, folder
  structure, timestamps and basic permissions are. Symbolic links aren't recreated on Windows.
- The repository has to be a folder: a local disk, USB drive or mounted network share. There's no direct
  upload to cloud storage; for an off-site copy, sync the repository folder, which is encrypted.
- New data is processed at about 35 MB/s in testing (215 MB and 3,000 files took 6 seconds). Later backups
  of unchanged files take seconds.

## License

[MIT](LICENSE) © 2026 Leonard Kiprotich
