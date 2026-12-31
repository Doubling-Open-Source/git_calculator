"""
Changed, churn, lines throughput and release events, from git alone.

Every number is deterministic: the same repository, branch and settings always give the same result.
Nothing reads commit titles.

Unit of change: each first-parent commit on the branch (a merged pull request or a direct commit).
The first commit (usually an initial import) and bots are left out, and so are lockfiles, package manifests, generated files, snapshots, docs and images.

- Changed: lines of existing code, however old, that a week's changes edited or deleted
  (found with git blame on the parent), as a share of all lines they touched (added plus deleted).
  Deleting code counts; new code doesn't. An edited line counts once out of two (old version deleted,
  new version added), so a week of nothing but edits comes to about 50%.
- Churn: lines written in the ``window_days`` before that a week's changes replaced or deleted, as a share
  of all lines they changed. The recent part of Changed. Backward-looking, so a week's value is final as
  soon as the week ends and never changes afterwards.
- Lines throughput: lines added plus lines deleted per week.
- Release events: release tags per week, with tags made within 10 minutes of each other counted once.
"""

from __future__ import annotations

import csv
import os
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SKIP = re.compile(
    r"(\.pbxproj$|Pods/|\.g\.dart$|generated|\.snap$|lock|CHANGELOG|\.changeset/|"
    r"package\.json$|__snapshots__|\.md$|\.svg$|\.png$|\.jpe?g$|\.gif$|\.pdf$|\.ico$)",
    re.I,
)
BOT_SUBJECT = re.compile(r"^(Version Packages|chore\(release|chore\(deps|build\(deps|Bump )", re.I)
TIERS = ("Agentic", "Elite+", "Elite", "High", "Medium", "Low")
RULES = "1"  # bump when the skip list or blame rules change, so stored data is recomputed


def _git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


@dataclass
class Change:
    sha: str
    when: datetime
    bot: bool
    added: int = 0
    removed: int = 0
    origins: dict[str, int] = field(default_factory=dict)  # commit that wrote each removed line -> lines


def _diff_path(line):
    """Path from a '--- a/x' or '+++ b/x' line: git adds a tab after names with spaces and quotes unusual ones."""
    name = line[4:].rstrip("\t")
    if name == "/dev/null":
        return None
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
    return name[2:] if name[:2] in ("a/", "b/") else name


def blame_change(repo: str, sha: str) -> tuple[int, int, dict[str, int]]:
    """Lines added and removed by one commit (skip list applied), and for every removed line, the commit that wrote it."""
    has_parent = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", sha + "^"], capture_output=True).returncode == 0
    parent = sha + "^" if has_parent else "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # the empty tree, for the first commit
    out = _git(repo, "diff", "-U0", "-M", "--no-color", parent, sha)
    added = removed = 0
    ranges: dict[str, list[tuple[int, int]]] = defaultdict(list)
    old = new = None
    in_header = False  # '---'/'+++' are file headers only between 'diff --git' and the first '@@'
    for line in out.splitlines():
        if line.startswith("diff --git "):
            in_header = True
        elif in_header and line.startswith("--- "):
            old = _diff_path(line)
        elif in_header and line.startswith("+++ "):
            new = _diff_path(line)
        elif line.startswith("@@"):
            in_header = False
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            start, count = int(m[1]), (int(m[2]) if m[2] is not None else 1)
            new_count = int(m[4]) if m[4] is not None else 1
            if new and not SKIP.search(new):
                added += new_count
            if old and count > 0 and not SKIP.search(old):
                ranges[old].append((start, count))
                removed += count
    origins: Counter = Counter()
    for path, spans in ranges.items():
        args = ["blame", "--porcelain"]
        for start, count in spans:
            args += ["-L", f"{start},+{count}"]
        for line in _git(repo, *args, sha + "^", "--", path).splitlines():
            m = re.match(r"^([0-9a-f]{40}) \d+ \d+ (\d+)$", line)
            if m:
                origins[m[1]] += int(m[2])
    return added, removed, dict(origins)


def _read_store(data_dir: str) -> dict[str, tuple[int, int, dict[str, int]]]:
    """Stored blame results: sha -> (lines added, lines removed, origins). Empty when missing or made by other rules."""
    changes_csv, origins_csv = os.path.join(data_dir, "changes.csv"), os.path.join(data_dir, "line_origins.csv")
    if not (os.path.exists(changes_csv) and os.path.exists(origins_csv)):
        return {}
    store: dict[str, tuple[int, int, dict[str, int]]] = {}
    with open(changes_csv, newline="") as f:
        for row in csv.DictReader(f):
            if row.get("rules") != RULES:
                return {}
            store[row["commit"]] = (int(row["lines_added"]), int(row["lines_deleted"]), {})
    with open(origins_csv, newline="") as f:
        for row in csv.DictReader(f):
            if row["commit"] in store:
                store[row["commit"]][2][row["origin"]] = int(row["lines"])
    return store


def _write_store(data_dir: str, changes: list[Change]) -> None:
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "changes.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["commit", "time", "bot", "lines_added", "lines_deleted", "rules"])
        for c in changes:
            w.writerow([c.sha, c.when.strftime("%Y-%m-%dT%H:%M:%SZ"), int(c.bot), c.added, c.removed, RULES])
    with open(os.path.join(data_dir, "line_origins.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["commit", "origin", "lines"])
        for c in changes:
            for origin, n in sorted(c.origins.items()):
                w.writerow([c.sha, origin, n])


def fetched_ref(repo: str, branch: str) -> str:
    """The branch as last fetched from GitHub (``origin/<branch>``) when there is one: a local branch may be behind."""
    ref = f"origin/{branch}"
    found = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", f"refs/remotes/{ref}"], capture_output=True)
    return ref if found.returncode == 0 else branch


def load_changes(repo: str, branch: str = "main", exclude: tuple[str, ...] = (), workers: int = 8,
                 data_dir: str | None = None, since: datetime | None = None) -> list[Change]:
    """First-parent changes on the branch after the first commit, oldest first, with their lines and blame origins.

    With ``data_dir``, blame results are kept in ``changes.csv`` and ``line_origins.csv`` there: past commits never
    change, so each run blames only commits it hasn't stored yet. No names are stored, only a bot flag.

    With ``since``, only changes from then on are blamed, which is much faster. Older ones are still listed, because
    churn needs to know when they were made, but their line counts may be 0: use only weeks from ``since`` on.
    """
    log = _git(repo, "log", "--first-parent", "--reverse", "--format=%H\x1f%ct\x1f%an\x1f%ae\x1f%s", branch)
    changes = []
    for row in log.splitlines()[1:]:  # the first commit is usually an initial import, not team work
        sha, ct, an, ae, subject = row.split("\x1f")
        if any(sha.startswith(e) for e in exclude):
            continue
        bot = "bot" in an.lower() or "bot" in ae.lower() or bool(BOT_SUBJECT.search(subject))
        changes.append(Change(sha, datetime.fromtimestamp(int(ct), timezone.utc), bot))
    store = _read_store(data_dir) if data_dir else {}
    todo = [c for c in changes if c.sha not in store and (since is None or c.when >= since)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for c, result in zip(todo, pool.map(lambda c: blame_change(repo, c.sha), todo)):
            store[c.sha] = result
    for c in changes:
        c.added, c.removed, c.origins = store.get(c.sha, (0, 0, {}))
    if data_dir:
        _write_store(data_dir, [c for c in changes if c.sha in store])
    return changes


def release_times(repo: str, tags: str = ".*") -> list[datetime]:
    pattern = re.compile(tags)
    out = _git(repo, "for-each-ref", "--sort=creatordate", "--format=%(creatordate:unix) %(refname:short)", "refs/tags")
    return [datetime.fromtimestamp(int(ts), timezone.utc) for ts, tag in (l.split(" ", 1) for l in out.splitlines()) if pattern.search(tag)]


def week_start(t: datetime) -> datetime:
    return (t - timedelta(days=t.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def weekly_metrics(changes: list[Change], releases: list[datetime] = (), window_days: int = 28) -> list[dict]:
    """One row per week: changes, lines added and deleted, changed, churn, release events."""
    by_sha = {c.sha: c for c in changes}
    human = [c for c in changes if not c.bot]
    if not human:
        return []
    end = max(c.when for c in changes)
    window = timedelta(days=window_days)

    def recent_lines(c: Change) -> int:
        """Lines c replaced or deleted that were written in the window before it."""
        return sum(n for o, n in c.origins.items() if o in by_sha and timedelta(0) < c.when - by_sha[o].when <= window)

    rows, w = [], week_start(human[0].when)
    while w <= week_start(end):
        wc = [c for c in human if week_start(c.when) == w]
        changed = sum(c.added + c.removed for c in wc)
        replaced = sum(sum(c.origins.values()) for c in wc)
        rel = [t for t in releases if week_start(t) == w]
        rows.append(dict(
            week=w.date().isoformat(),
            changes=len(wc),
            lines_added=sum(c.added for c in wc),
            lines_deleted=sum(c.removed for c in wc),
            changed=(100 * replaced / changed) if changed else None,
            churn=(100 * sum(recent_lines(c) for c in wc) / changed) if changed else None,
            release_days=len({t.date() for t in rel}),
            release_events=len({int(t.timestamp() // 600) for t in rel}),
        ))
        w += timedelta(days=7)
    return rows


def tier_for_share(percent: float | None) -> str | None:
    """Tier for changed and churn: 5% or less Elite (and above), 6-10% High, 11-20% Medium, over 20% Low."""
    if percent is None:
        return None
    p = round(percent)
    return "Elite" if p <= 5 else "High" if p <= 10 else "Medium" if p <= 20 else "Low"


def tier_for_hours(hours: float | None) -> str | None:
    """Tier for cycle time and inventory waiting (in hours of work): under 1 h Elite+, 1 day Elite, 1 week High, 1 month Medium."""
    if hours is None:
        return None
    return "Elite+" if hours < 1 else "Elite" if hours < 24 else "High" if hours < 168 else "Medium" if hours < 720 else "Low"
