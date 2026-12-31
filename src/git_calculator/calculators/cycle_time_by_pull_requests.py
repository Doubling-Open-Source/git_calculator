"""
Cycle time: hours from a change's first commit to its merge into the default branch.

This is the usual meaning of cycle time in engineering metrics tools. Two related measures have their own names:
time between commits (``cycle_time_by_commits_calculator``), and time to release (merge to first release).

- Works for squash and rebase merges, which drop a change's original commits from the default branch's
  history: GitHub keeps them with the pull request.
- Starts at the first commit's author date, which survives a rebase, or at the pull request's opening if
  that's earlier (its commits were rewritten after it was opened).
- Ends at the merge. Only merged pull requests count: open and abandoned work shows up in inventory instead.
- Work done before the first commit isn't recorded anywhere. A change committed once, at the end, looks
  shorter than it was, so each week also reports how many of its changes had a single commit.
- Bots are left out. Changes pushed without a pull request have no recorded start, so they aren't counted.
- Weeks start on Monday, UTC, and a change belongs to the week it was merged.
- Needs the GitHub CLI (``gh``) with read access to the repository; nothing is written to GitHub.
"""

from __future__ import annotations

import csv
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import numpy as np

from git_calculator.calculators.pr_inventory_calculator import PullRequest, _when, fetch_pull_requests, run_gh

COMMITS_COLUMNS = ["number", "first_commit", "commits"]
WEEK_COLUMNS = ["week", "changes", "p50_hours", "p75_hours", "single_commit_changes"]
BATCH = 25  # pull requests per GitHub request


@dataclass
class CycleTime:
    number: int
    started: datetime
    merged: datetime
    commits: int

    @property
    def hours(self) -> float:
        return (self.merged - self.started).total_seconds() / 3600


def _gh_commits(repo: str, numbers: list[int]) -> list[dict]:
    """First commit time and commit count of each pull request, read in batches."""
    owner, name = json.loads(run_gh(["gh", "repo", "view", "--json", "owner,name", "-q", "[.owner.login, .name]"], repo))

    def read(batch: list[int]) -> list[dict]:
        fields = " ".join(
            f"p{n}: pullRequest(number: {n}) {{ number commits(first: 100) {{ totalCount nodes {{ commit {{ authoredDate }} }} }} }}"
            for n in batch
        )
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
        out = run_gh(["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"], repo)
        return [_to_commits_row(it) for it in json.loads(out)["data"]["repository"].values()]

    batches = [numbers[i:i + BATCH] for i in range(0, len(numbers), BATCH)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return [row for rows in pool.map(read, batches) for row in rows]


def _to_commits_row(it: dict) -> dict:
    times = [n["commit"]["authoredDate"] for n in it["commits"]["nodes"]]
    return {"number": it["number"], "first_commit": min(times, key=_when) if times else "", "commits": it["commits"]["totalCount"]}


def cycle_times(prs: list[PullRequest], commits: dict[int, dict]) -> list[CycleTime]:
    """Cycle time of each merged human pull request whose commits are known, oldest merge first."""
    out = []
    for p in prs:
        c = commits.get(p.number)
        if p.bot or not p.merged or not c or not c["first_commit"]:
            continue
        out.append(CycleTime(p.number, min(_when(c["first_commit"]), p.opened), p.merged, int(c["commits"])))
    return sorted(out, key=lambda c: (c.merged, c.number))


def fetch_cycle_times(repo: str, since: datetime | None = None, base: str | None = None,
                      data_dir: str | None = None) -> list[CycleTime]:
    """Read cycle times with the GitHub CLI. Read-only.

    With ``data_dir``, commit times are kept in ``pull_request_commits.csv`` there. A merged pull request's commits
    never change, so later runs ask GitHub only for newly merged ones. No names are stored.
    """
    # Read every pull request, not only those since `since`: the stored file is only ever topped up with newer ones,
    # so a first run limited to recent weeks would hide older ones from every later run.
    prs = fetch_pull_requests(repo, base=base, data_dir=data_dir)
    if since:
        prs = [p for p in prs if p.merged and p.merged >= since]
    path = os.path.join(data_dir, "pull_request_commits.csv") if data_dir else None
    stored: dict[int, dict] = {}
    if path and os.path.exists(path):
        with open(path, newline="") as f:
            stored = {int(r["number"]): r for r in csv.DictReader(f)}
    missing = sorted(p.number for p in prs if p.merged and not p.bot and p.number not in stored)
    if missing:
        stored.update({int(r["number"]): r for r in _gh_commits(repo, missing)})
        if path:
            with open(path, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COMMITS_COLUMNS)
                w.writeheader()
                w.writerows(stored[n] for n in sorted(stored))
    return cycle_times(prs, stored)


def _week(t: datetime) -> date:
    day = t.astimezone(timezone.utc).date()
    return day - timedelta(days=day.weekday())


def by_week(cycles: list[CycleTime]) -> list[dict]:
    """Median and P75 hours for each week with a merged change, with how many changes they rest on."""
    weeks: dict[date, list[CycleTime]] = {}
    for c in cycles:
        weeks.setdefault(_week(c.merged), []).append(c)
    return [{"week": w.isoformat(), "changes": len(cs),
             "p50_hours": round(float(np.percentile([c.hours for c in cs], 50)), 1),
             "p75_hours": round(float(np.percentile([c.hours for c in cs], 75)), 1),
             "single_commit_changes": sum(c.commits == 1 for c in cs)}
            for w, cs in sorted(weeks.items())]


def write_weeks(rows: list[dict], path: str, columns: list[str] = WEEK_COLUMNS) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)
