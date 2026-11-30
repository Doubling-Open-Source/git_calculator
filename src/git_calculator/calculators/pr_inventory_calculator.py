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

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

FIELDS = "number,isDraft,additions,deletions,createdAt,mergedAt,closedAt,author,baseRefName"


@dataclass
class PullRequest:
    number: int
    opened: datetime
    ended: datetime | None  # merged or closed; None while open
    lines: int
    draft: bool
    bot: bool


def _when(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def parse_pull_requests(items: list[dict], base: str | None = None) -> list[PullRequest]:
    """Pull requests from ``gh pr list --json`` output, optionally only those into ``base``."""
    prs = []
    for it in items:
        if base and it.get("baseRefName") != base:
            continue
        author = it.get("author") or {}
        login = (author.get("login") or "").lower()
        prs.append(PullRequest(
            number=it["number"],
            opened=_when(it["createdAt"]),
            ended=_when(it.get("mergedAt")) or _when(it.get("closedAt")),
            lines=int(it.get("additions") or 0) + int(it.get("deletions") or 0),
            draft=bool(it.get("isDraft")),
            bot=bool(author.get("is_bot")) or "bot" in login or login.startswith("app/"),
        ))
    return prs


def fetch_pull_requests(repo: str, since: datetime | None = None, base: str | None = None, limit: int = 5000) -> list[PullRequest]:
    """Read pull requests with the GitHub CLI, run inside the repository's clone. Read-only."""
    args = ["gh", "pr", "list", "--state", "all", "--limit", str(limit), "--json", FIELDS]
    if since:
        # Anything still open at `since` was created before it, so look back far enough to include it.
        args += ["--search", f"updated:>={since.date().isoformat()}"]
    for attempt in range(3):  # GitHub occasionally fails a large read; try again
        run = subprocess.run(args, cwd=repo, capture_output=True, text=True)
        if run.returncode == 0:
            break
    else:
        raise RuntimeError(f"gh pr list failed: {run.stderr.strip()}")
    out = run.stdout
    if base is None:
        base = subprocess.run(["gh", "repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name"],
                              cwd=repo, capture_output=True, text=True, check=True).stdout.strip() or None
    return parse_pull_requests(json.loads(out), base)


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
