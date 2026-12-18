"""A status report: is everything being backed up, and could it be restored?"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from html import escape

from . import __version__
from .repo import Repository
from .retention import Policy, apply, group_key
from .util import ago, plural, size, when


@dataclass
class Group:
    host: str
    paths: list[str]
    snapshots: list[dict]  # newest first
    reasons: dict[str, list[str]] = field(default_factory=dict)
    removable: set[str] = field(default_factory=set)
    stale: bool = False

    @property
    def latest(self) -> dict:
        return self.snapshots[0]


@dataclass
class Status:
    groups: list[Group]
    problems: list[str]
    notes: list[str]
    last_check: dict | None
    repo_size: int
    logical_size: int
    unreadable: list[str]
    policy: Policy | None
    generated: datetime

    @property
    def healthy(self) -> bool:
        return not self.problems


def gather(repo: Repository, policy: Policy | None = None, max_age_hours: float = 26,
           now: datetime | None = None) -> Status:
    now = now or datetime.now().astimezone()
    snaps, unreadable = repo.load_snapshots()
    by_group: dict[tuple, list[dict]] = {}
    for s in snaps:
        by_group.setdefault(group_key(s), []).append(s)

    decisions = {d.snapshot["id"]: d for d in apply(snaps, policy)} if policy and snaps else {}
    groups = []
    for key in sorted(by_group):
        g = Group(key[0], list(key[1]), sorted(by_group[key], key=lambda s: s["time_utc"], reverse=True))
        for s in g.snapshots:
            d = decisions.get(s["id"])
            if d:
                g.reasons[s["id"]] = d.reasons
                if not d.keep:
                    g.removable.add(s["id"])
        age = (now - datetime.fromisoformat(g.latest["time"])).total_seconds() / 3600
        g.stale = age > max_age_hours
        groups.append(g)

    problems, notes = [], []
    if not snaps:
        problems.append("There are no backups in this repository yet.")
    for g in groups:
        where = f"{g.host} ({', '.join(g.paths)})"
        if g.stale:
            problems.append(f"No backup of {where} since {when(g.latest['time'])}, {ago(g.latest['time'], now)}.")
        if g.latest.get("warnings"):
            notes.append(f"The last backup of {where} skipped or flagged "
                         f"{plural(len(g.latest['warnings']), 'file')}; see below.")
    for u in unreadable:
        problems.append(f"Can't read: {u}.")

    last_check = repo.load_state("last-check")
    if last_check is None:
        notes.append("The repository has never been checked. Run `snapback check --read-data`.")
    elif not last_check["ok"]:
        problems.append(
            f"The last check, {ago(last_check['time'], now)}, found "
            f"{plural(last_check['missing'], 'missing chunk')} and {plural(last_check['damaged'], 'damaged chunk')}, "
            f"affecting {plural(last_check['affected_files'], 'file')}."
        )
    else:
        check_age = (now - datetime.fromisoformat(last_check["time"])).days
        if check_age > 31:
            notes.append(f"The last check was {check_age} days ago.")
        if not last_check["read_data"]:
            notes.append("The last check didn't read the data itself. Add --read-data to find damaged files.")

    return Status(
        groups=groups,
        problems=problems,
        notes=notes,
        last_check=last_check,
        repo_size=repo.size_on_disk(),
        logical_size=sum(s["stats"]["size"] for s in snaps),
        unreadable=unreadable,
        policy=policy,
        generated=now,
    )


def _sources(groups: list[Group]) -> str:
    hosts = {g.host for g in groups}
    if len(hosts) == len(groups):
        return "from " + plural(len(hosts), "machine")
    return f"of {plural(len(groups), 'folder set')} on {plural(len(hosts), 'machine')}"


def headline(st: Status) -> str:
    if not st.groups:
        return "No backups yet"
    return "Backups are healthy" if st.healthy else "Backups need attention"


def check_sentence(c: dict | None, now: datetime) -> str:
    if c is None:
        return "Never checked."
    how = (f"read {c['percent']:g}% of the data" if c["read_data"] and c["percent"] < 100
           else "read all the data" if c["read_data"] else "checked the structure only")
    result = "found no problems" if c["ok"] else "found problems"
    return f"Last check {ago(c['time'], now)} ({when(c['time'])}) {how} and {result}."


def to_text(st: Status) -> str:
    out = [headline(st)]
    out += [f"  PROBLEM: {p}" for p in st.problems]
    out += [f"  note: {n}" for n in st.notes]
    out.append("")
    out.append(f"{size(st.logical_size)} of files across all snapshots, stored in {size(st.repo_size)}.")
    out.append(check_sentence(st.last_check, st.generated))
    for g in st.groups:
        out.append("")
        out.append(f"{g.host}: {', '.join(g.paths)}")
        for s in g.snapshots:
            mark = "remove" if s["id"] in g.removable else "keep  " if st.policy else ""
            reasons = ", ".join(g.reasons.get(s["id"], []))
            out.append(f"  {s['id'][:8]}  {when(s['time'])}  {plural(s['stats']['files'], 'file'):>12}  "
                       f"{size(s['stats']['size']):>9}  +{size(s['stats']['new_stored']):>9}  {mark} {reasons}".rstrip())
    return "\n".join(out) + "\n"


CSS = """
:root{--ink:#1b2430;--muted:#5b6675;--line:#dfe3e8;--band:#f4f6f8;--good:#067647;--bad:#b42318;--warn:#9a4a00;--info:#175cd3}
*{box-sizing:border-box}
body{margin:0;font:15px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--band)}
main{max-width:1000px;margin:0 auto;padding:40px 24px 64px}
h1{font-size:28px;margin:0 0 6px;letter-spacing:-.01em}
h2{font-size:18px;margin:36px 0 4px}
h2+p.paths{margin:0 0 12px;color:var(--muted)}
p{margin:0 0 12px}
.lede{color:var(--muted);margin-bottom:24px}
.status{border-left:4px solid;padding:14px 18px;margin:0 0 16px;background:#fff}
.status.good{border-color:var(--good)}.status.bad{border-color:var(--bad)}
.status b{display:block;font-size:17px;margin-bottom:4px}
.status ul{margin:6px 0 0;padding-left:18px}
.status li.note{color:var(--muted)}
.figures{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:1px;background:var(--line);border:1px solid var(--line);margin:0 0 12px}
.figures div{background:#fff;padding:14px 16px}
.figures strong{display:block;font-size:22px;letter-spacing:-.01em}
.figures span{color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line);table-layout:fixed}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th{font-size:12px;font-weight:600;color:var(--muted);background:#fafbfc}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
tr.gone td{color:var(--muted)}
tr.gone td:first-child{text-decoration:line-through}
.id{display:block;color:var(--muted);font:12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.keep{color:var(--good)}.why{white-space:nowrap}.drop{color:var(--bad);font-weight:600}
.warn{color:var(--warn)}
ul.list{background:#fff;border:1px solid var(--line);margin:0;padding:10px 12px 10px 30px}
code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
footer{margin-top:32px;color:var(--muted);font-size:13px}
@media (max-width:700px){
 main{padding:24px 14px 48px}
 .snaps colgroup,.snaps thead{display:none}
 .snaps td{display:block;border:0;padding:2px 12px;text-align:left}
 .snaps td.n{display:inline-block;padding-right:10px}
 .snaps td.n[data-after]::after{content:attr(data-after)}
 .snaps tr{display:block;border-bottom:1px solid var(--line);padding:10px 0}
}
"""


def to_html(st: Status, title: str = "Backup report") -> str:
    now = st.generated
    body = [f"<h1>{escape(title)}</h1>",
            f'<p class="lede">{escape("Generated " + now.strftime("%d %b %Y at %H:%M"))}'
            f'{escape(". Retention policy: " + st.policy.describe()) if st.policy else ""}.</p>']

    items = "".join(f"<li>{escape(p)}</li>" for p in st.problems)
    items += "".join(f'<li class="note">{escape(n)}</li>' for n in st.notes)
    body.append(f'<div class="status {"good" if st.healthy else "bad"}"><b>{escape(headline(st))}</b>'
                + (f"<ul>{items}</ul>" if items else "")
                + "</div>")

    latest_total = sum(g.latest["stats"]["size"] for g in st.groups)
    saved = 1 - st.repo_size / st.logical_size if st.logical_size else 0
    snaps = sum(len(g.snapshots) for g in st.groups)
    figures = [
        (size(latest_total), "of files protected now"),
        (plural(snaps, "snapshot"), _sources(st.groups)),
        (size(st.repo_size), f"on disk for {size(st.logical_size)} of snapshots"
                             + (f", {saved:.0%} less" if saved > 0 else "")),
    ]
    body.append('<div class="figures">' + "".join(
        f"<div><strong>{escape(a)}</strong><span>{escape(b)}</span></div>" for a, b in figures) + "</div>")
    body.append(f"<p>{escape(check_sentence(st.last_check, now))}</p>")

    for g in st.groups:
        body.append(f"<h2>{escape(g.host)}</h2>")
        body.append(f'<p class="paths">{escape(", ".join(g.paths))}. '
                    f"Last backup {escape(ago(g.latest['time'], now))}.</p>")
        policy_col = st.policy is not None
        body.append('<table class="snaps"><colgroup><col style="width:26%"><col style="width:13%">'
                    '<col style="width:13%"><col style="width:14%"><col></colgroup><thead><tr>'
                    '<th>Snapshot</th><th class="n">Files</th><th class="n">Size</th><th class="n">Added</th>'
                    f'<th>{"Retention" if policy_col else "Notes"}</th></tr></thead><tbody>')
        for s in g.snapshots:
            gone = s["id"] in g.removable
            if policy_col:
                why = ('<span class="drop">Removed by policy</span>' if gone
                       else '<span class="keep">Kept: </span>'
                       + ", ".join(f'<span class="why">{escape(r)}</span>' for r in g.reasons.get(s["id"], [])))
            else:
                why = ""
            if s.get("warnings"):
                why += f'<span class="warn" style="display:block">{escape(plural(len(s["warnings"]), "warning"))}</span>'
            body.append(
                f'<tr class="{"gone" if gone else ""}"><td>{escape(when(s["time"]))}'
                f'<span class="id">{escape(s["id"][:8])}</span></td>'
                f'<td class="n" data-after=" files">{s["stats"]["files"]:,}</td>'
                f'<td class="n">{escape(size(s["stats"]["size"]))}</td>'
                f'<td class="n" data-after=" added">{escape(size(s["stats"]["new_stored"]))}</td><td>{why}</td></tr>')
        body.append("</tbody></table>")
        if g.latest.get("warnings"):
            body.append("<p style=\"margin-top:12px\">The last backup reported:</p>")
            body.append('<ul class="list">' + "".join(f"<li>{escape(w)}</li>" for w in g.latest["warnings"][:50])
                        + "</ul>")

    body.append(f"<footer>snapback {escape(__version__)}. Built from the encrypted snapshots: it shows folder "
                "names and sizes, never the contents of a file.</footer>")
    return (
        "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
        f"<title>{escape(title)}</title>\n<style>{CSS}</style></head>\n<body><main>\n"
        + "\n".join(body) + "\n</main></body></html>\n"
    )
