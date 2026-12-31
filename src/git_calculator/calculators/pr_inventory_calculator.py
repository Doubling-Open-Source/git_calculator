"""
Inventory waiting to merge: lines of code in open pull requests, before they reach the default branch.

It pairs with inventory waiting to release (merged but not yet released): together they show whether work
piles up before merge (review, too much in flight) or after it (releasing).

- Counts every open pull request into the default branch, drafts included: all code pushed for review.
- Lines are the pull request's additions plus deletions. GitHub reports a pull request's current or final
  size, not its size on each past day, so history uses that size for the whole time it was open.
- Bots (logins with "bot", or GitHub Apps such as Dependabot) are left out.
- Deterministic for a given set of pull requests. Reading them needs the GitHub CLI (``gh``) with read
  access to the repository; nothing is written.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from git_calculator.calculators.changed_calculator import week_start

FIELDS = "number,isDraft,additions,deletions,createdAt,mergedAt,closedAt,updatedAt,author,baseRefName"
CSV_COLUMNS = ["number", "opened", "merged", "closed", "updated", "lines_added", "lines_deleted", "draft", "bot", "base"]


@dataclass
class PullRequest:
    number: int
    opened: datetime
    ended: datetime | None  # merged or closed; None while open
    lines: int
    draft: bool
    bot: bool
    merged: datetime | None = None  # None while open, or closed without merging


def _when(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def parse_pull_requests(items: list[dict], base: str | None = None) -> list[PullRequest]:
    """Pull requests from ``gh pr list --json`` output, optionally only those into ``base``."""
    return _from_rows([_to_row(it) for it in items], base)


def run_gh(args: list[str], repo: str) -> str:
    """Output of a read-only GitHub CLI command, run inside the repository's clone."""
    for attempt in range(3):  # GitHub occasionally fails a large read; try again
        run = subprocess.run(args, cwd=repo, capture_output=True, text=True)
        if run.returncode == 0:
            return run.stdout
    raise RuntimeError(f"{' '.join(args[:3])} failed: {run.stderr.strip()}")


def _gh_list(repo: str, search: str | None, limit: int) -> list[dict]:
    args = ["gh", "pr", "list", "--state", "all", "--limit", str(limit), "--json", FIELDS]
    if search:
        args += ["--search", search]
    return json.loads(run_gh(args, repo))


def _default_branch(repo: str) -> str | None:
    run = subprocess.run(["gh", "repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
                         cwd=repo, capture_output=True, text=True)
    return run.stdout.strip() or None


def _to_row(it: dict) -> dict:
    author = it.get("author") or {}
    login = (author.get("login") or "").lower()
    return {"number": it["number"], "opened": it["createdAt"], "merged": it.get("mergedAt") or "",
            "closed": it.get("closedAt") or "", "updated": it.get("updatedAt") or "",
            "lines_added": int(it.get("additions") or 0), "lines_deleted": int(it.get("deletions") or 0),
            "draft": int(bool(it.get("isDraft"))),
            "bot": int(bool(author.get("is_bot")) or "bot" in login or login.startswith("app/")),
            "base": it.get("baseRefName") or ""}


def _from_rows(rows: list[dict], base: str | None) -> list[PullRequest]:
    return [PullRequest(number=int(r["number"]), opened=_when(r["opened"]), ended=_when(r["merged"] or None) or _when(r["closed"] or None),
                        lines=int(r["lines_added"]) + int(r["lines_deleted"]), draft=r["draft"] in (1, "1"), bot=r["bot"] in (1, "1"),
                        merged=_when(r["merged"] or None))
            for r in rows if not base or r["base"] == base]


def fetch_pull_requests(repo: str, since: datetime | None = None, base: str | None = None, limit: int = 5000,
                        data_dir: str | None = None) -> list[PullRequest]:
    """Read pull requests with the GitHub CLI, run inside the repository's clone. Read-only.

    With ``data_dir``, they're kept in ``pull_requests.csv`` there: merged and closed pull requests never change,
    so later runs ask GitHub only for pull requests updated since the last one. No names are stored, only a bot flag.
    """
    path = os.path.join(data_dir, "pull_requests.csv") if data_dir else None
    stored: dict[int, dict] = {}
    if path and os.path.exists(path):
        with open(path, newline="") as f:
            stored = {int(r["number"]): r for r in csv.DictReader(f)}
    if stored:
        last = max(r["updated"] or r["opened"] for r in stored.values())
        search = f"updated:>={(_when(last) - timedelta(days=1)).date().isoformat()}"
    else:
        # Anything still open at `since` was created before it but updated after, so this finds it.
        search = f"updated:>={since.date().isoformat()}" if since else None
    for it in _gh_list(repo, search, limit):
        stored[int(it["number"])] = _to_row(it)
    if path:
        os.makedirs(data_dir, exist_ok=True)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
            w.writeheader()
            for n in sorted(stored):
                w.writerow({k: stored[n][k] for k in CSV_COLUMNS})
    if base is None:
        base = _default_branch(repo)
    return _from_rows(list(stored.values()), base)


def open_lines(prs: list[PullRequest], at: datetime) -> int:
    """Lines in human pull requests open at a moment: opened at or before it, not yet merged or closed."""
    return sum(p.lines for p in prs if not p.bot and p.opened <= at and (p.ended is None or p.ended > at))


def daily_inventory(prs: list[PullRequest], start: datetime, end: datetime) -> list[tuple[datetime, int]]:
    """Open-PR lines read at noon UTC each day from start to end, plus a last reading at end."""
    day = start.astimezone(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    readings = []
    while day <= end:
        readings.append((day, open_lines(prs, day)))
        day += timedelta(days=1)
    if not readings or readings[-1][0] < end:
        readings.append((end, open_lines(prs, end)))
    return readings


def weekly_peaks(readings: list[tuple[datetime, int]]) -> dict[str, int]:
    """Highest reading of each week (its Monday, UTC)."""
    peaks: dict[str, int] = {}
    for at, lines in readings:
        week = week_start(at).date().isoformat()
        peaks[week] = max(lines, peaks.get(week, 0))
    return peaks
