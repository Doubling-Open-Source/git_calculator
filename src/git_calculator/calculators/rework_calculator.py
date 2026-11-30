"""
Rework rate, fix cascade, lines throughput and release events, from git alone.

Every number is deterministic: the same repository, branch and settings always give the same result.
Nothing reads commit titles.

Unit of change: each first-parent commit on the branch (a merged pull request or a direct commit).
The first commit (usually an initial import) and bots are left out, and so are lockfiles, package manifests, generated files, snapshots, docs and images.

- Rework rate: lines of existing code, however old, that a week's changes replaced or deleted
  (found with git blame on the parent), as a share of all lines they changed (added plus deleted).
- Fix cascade: share of the lines a week's changes added that later changes replaced or deleted within
  ``window_days``. Line-weighted, so a large change with a few lines touched later scores low. A week is
  settled once all its changes are ``window_days`` old; the early reading looks at the changes of the last
  ``window_days`` as of the week's end, counting only rewrites made by then.
- Lines throughput: lines added plus lines deleted per week.
- Release events: release tags per week, with tags made within 10 minutes of each other counted once.
"""

from __future__ import annotations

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
    for line in out.splitlines():
        if line.startswith("--- "):
            old = _diff_path(line)
        elif line.startswith("+++ "):
            new = _diff_path(line)
        elif line.startswith("@@"):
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


def load_changes(repo: str, branch: str = "main", exclude: tuple[str, ...] = (), workers: int = 8) -> list[Change]:
    """First-parent changes on the branch after the first commit, oldest first, with their lines and blame origins."""
    log = _git(repo, "log", "--first-parent", "--reverse", "--format=%H\x1f%ct\x1f%an\x1f%ae\x1f%s", branch)
    changes = []
    for row in log.splitlines()[1:]:  # the first commit is usually an initial import, not team work
        sha, ct, an, ae, subject = row.split("\x1f")
        if any(sha.startswith(e) for e in exclude):
            continue
        bot = "bot" in an.lower() or "bot" in ae.lower() or bool(BOT_SUBJECT.search(subject))
        changes.append(Change(sha, datetime.fromtimestamp(int(ct), timezone.utc), bot))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for c, (a, r, o) in zip(changes, pool.map(lambda c: blame_change(repo, c.sha), changes)):
            c.added, c.removed, c.origins = a, r, o
    return changes


def release_times(repo: str, tags: str = ".*") -> list[datetime]:
    pattern = re.compile(tags)
    out = _git(repo, "for-each-ref", "--sort=creatordate", "--format=%(creatordate:unix) %(refname:short)", "refs/tags")
    return [datetime.fromtimestamp(int(ts), timezone.utc) for ts, tag in (l.split(" ", 1) for l in out.splitlines()) if pattern.search(tag)]


def week_start(t: datetime) -> datetime:
    return (t - timedelta(days=t.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def weekly_metrics(changes: list[Change], releases: list[datetime] = (), window_days: int = 28) -> list[dict]:
    """One row per week: changes, lines added and deleted, rework rate, fix cascade (settled and early), release events."""
    by_sha = {c.sha: c for c in changes}
    human = [c for c in changes if not c.bot]
    if not human:
        return []
    end = max(c.when for c in changes)
    window = timedelta(days=window_days)
    rewrites: dict[str, list[tuple[datetime, int]]] = defaultdict(list)  # origin -> (when rewritten, lines)
    for c in changes:
        for origin, n in c.origins.items():
            if origin in by_sha:
                rewrites[origin].append((c.when, n))

    def rewritten(c: Change, asof: datetime | None = None) -> int:
        n = sum(k for t, k in rewrites[c.sha] if timedelta(0) < t - c.when <= window and (asof is None or t <= asof))
        return min(n, c.added)

    def share(cs: list[Change], asof: datetime | None = None) -> float | None:
        added = sum(c.added for c in cs)
        return 100 * sum(rewritten(c, asof) for c in cs) / added if added else None

    rows, w = [], week_start(human[0].when)
    while w <= week_start(end):
        wc = [c for c in human if week_start(c.when) == w]
        changed = sum(c.added + c.removed for c in wc)
        replaced = sum(sum(c.origins.values()) for c in wc)
        settled = [c for c in wc if c.added + c.removed > 0]
        asof = w + timedelta(days=7)
        recent = [c for c in human if c.added > 0 and asof - window <= c.when < asof]
        rel = [t for t in releases if week_start(t) == w]
        rows.append(dict(
            week=w.date().isoformat(),
            changes=len(wc),
            lines_added=sum(c.added for c in wc),
            lines_deleted=sum(c.removed for c in wc),
            rework_rate=(100 * replaced / changed) if changed else None,
            fix_cascade=share(settled) if settled and all(c.when + window <= end for c in settled) else None,
            fix_cascade_now=share(recent, asof),
            release_days=len({t.date() for t in rel}),
            release_events=len({int(t.timestamp() // 600) for t in rel}),
        ))
        w += timedelta(days=7)
    return rows


def tier_for_share(percent: float | None) -> str | None:
    """Tier for rework rate and fix cascade: 5% or less Elite (and above), 6-10% High, 11-20% Medium, over 20% Low."""
    if percent is None:
        return None
    p = round(percent)
    return "Elite" if p <= 5 else "High" if p <= 10 else "Medium" if p <= 20 else "Low"


def tier_for_hours(hours: float | None) -> str | None:
    """Tier for cycle time and inventory waiting (in hours of work): under 1 h Elite+, 1 day Elite, 1 week High, 1 month Medium."""
    if hours is None:
        return None
    return "Elite+" if hours < 1 else "Elite" if hours < 24 else "High" if hours < 168 else "Medium" if hours < 720 else "Low"
