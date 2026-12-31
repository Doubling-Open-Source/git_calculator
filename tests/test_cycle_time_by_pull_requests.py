"""Cycle time from first commit to merge, from pull request records with known answers."""

import csv
import json
from datetime import datetime, timezone

import pytest

import git_calculator.calculators.cycle_time_by_pull_requests as ct
import git_calculator.calculators.pr_inventory_calculator as pc
from git_calculator import cli


def pr(number, opened, merged=None, closed=None, login="dev", base="main"):
    return {"number": number, "isDraft": False, "additions": 1, "deletions": 0, "createdAt": opened, "mergedAt": merged,
            "closedAt": merged or closed, "updatedAt": merged or closed or opened, "author": {"login": login}, "baseRefName": base}


ITEMS = [
    pr(1, "2024-01-02T09:00:00Z", merged="2024-01-03T09:00:00Z"),                          # started 48 h before merging
    pr(2, "2024-01-03T09:00:00Z", merged="2024-01-03T19:00:00Z"),                          # commits rewritten after opening
    pr(3, "2024-01-01T09:00:00Z", closed="2024-01-04T09:00:00Z"),                          # abandoned
    pr(4, "2024-01-01T09:00:00Z"),                                                         # still open
    pr(5, "2024-01-01T09:00:00Z", merged="2024-01-04T09:00:00Z", login="app/dependabot"),  # bot
    pr(6, "2024-01-01T09:00:00Z", merged="2024-01-04T09:00:00Z", base="release"),          # another branch
    pr(7, "2024-01-08T00:30:00Z", merged="2024-01-08T01:00:00Z"),                          # Monday: the next week
]
COMMITS = {
    1: {"number": 1, "first_commit": "2024-01-01T09:00:00Z", "commits": 3},
    2: {"number": 2, "first_commit": "2024-01-03T18:00:00Z", "commits": 1},
    7: {"number": 7, "first_commit": "2024-01-08T00:00:00Z", "commits": 1},
}


@pytest.fixture
def github(monkeypatch):
    """GitHub with ITEMS and COMMITS; records which pull requests' commits were asked for."""
    asked = []
    monkeypatch.setattr(pc, "_gh_list", lambda repo, search, limit: ITEMS)
    monkeypatch.setattr(pc, "_default_branch", lambda repo: "main")
    monkeypatch.setattr(ct, "_gh_commits", lambda repo, numbers: asked.append(numbers) or [COMMITS[n] for n in numbers])
    return asked


def test_runs_from_first_commit_to_merge(github):
    hours = {c.number: c.hours for c in ct.fetch_cycle_times("repo")}
    assert hours[1] == 48
    assert hours[2] == 10  # the opening, because the first remaining commit is later


def test_only_merged_human_pull_requests_into_the_base_count(github):
    assert [c.number for c in ct.fetch_cycle_times("repo")] == [1, 2, 7]
    assert github == [[1, 2, 7]]  # commits of the others aren't even read


def test_weeks_start_on_monday_and_show_single_commit_changes(github):
    assert ct.by_week(ct.fetch_cycle_times("repo")) == [
        {"week": "2024-01-01", "changes": 2, "p50_hours": 29.0, "p75_hours": 38.5, "single_commit_changes": 1},
        {"week": "2024-01-08", "changes": 1, "p50_hours": 1.0, "p75_hours": 1.0, "single_commit_changes": 1},
    ]


def test_since_keeps_only_later_merges(github):
    since = datetime(2024, 1, 5, tzinfo=timezone.utc)
    assert [c.number for c in ct.fetch_cycle_times("repo", since=since)] == [7]


def test_a_recent_first_run_does_not_hide_older_changes_later(monkeypatch, github, tmp_path):
    def gh_list(repo, search, limit):  # GitHub applies the "updated" search
        day = search.split(">=")[1] if search else ""
        return [it for it in ITEMS if it["updatedAt"] >= day]

    monkeypatch.setattr(pc, "_gh_list", gh_list)
    ct.fetch_cycle_times("repo", since=datetime(2024, 1, 5, tzinfo=timezone.utc), data_dir=str(tmp_path))
    assert [c.number for c in ct.fetch_cycle_times("repo", data_dir=str(tmp_path))] == [1, 2, 7]


def test_stored_commits_are_not_read_again(github, tmp_path):
    first = ct.fetch_cycle_times("repo", data_dir=str(tmp_path))
    second = ct.fetch_cycle_times("repo", data_dir=str(tmp_path))
    assert second == first
    assert github == [[1, 2, 7]]


def test_reads_github_in_batches_and_takes_the_earliest_commit(monkeypatch):
    queries = []

    def gh(args, repo):
        if args[1] == "repo":
            return '["acme", "app"]'
        queries.append(args)
        numbers = [n for n in range(1, 61) if f"p{n}:" in args[4]]
        nodes = [{"commit": {"authoredDate": t}} for t in ("2024-01-02T00:00:00+02:00", "2024-01-01T23:00:00Z")]
        return json.dumps({"data": {"repository": {f"p{n}": {"number": n, "commits": {"totalCount": 2, "nodes": nodes}} for n in numbers}}})

    monkeypatch.setattr(ct, "run_gh", gh)
    rows = ct._gh_commits("repo", list(range(1, 61)))
    assert [r["number"] for r in rows] == list(range(1, 61))
    assert len(queries) == 3
    assert rows[0] == {"number": 1, "first_commit": "2024-01-02T00:00:00+02:00", "commits": 2}  # 22:00 UTC, the earlier one


def test_command_saves_a_row_per_week(github, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("sys.argv", ["git-calculator", "cycle-time", "repo", "--output", str(tmp_path)])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 0
    with open(tmp_path / "repo" / "cycle_time_by_week.csv", newline="") as f:
        assert [(r["week"], r["p75_hours"]) for r in csv.DictReader(f)] == [("2024-01-01", "38.5"), ("2024-01-08", "1.0")]
    assert "2024-01-01" in capsys.readouterr().out


def test_command_fails_when_github_cannot_be_read(monkeypatch, tmp_path):
    def fail(repo, search, limit):
        raise RuntimeError("no access")

    monkeypatch.setattr(pc, "_gh_list", fail)
    monkeypatch.setattr("sys.argv", ["git-calculator", "cycle-time", "repo", "--output", str(tmp_path)])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 1


def test_two_repositories_measured_into_one_folder_stay_apart(github, monkeypatch, tmp_path):
    def weeks(repo):
        monkeypatch.setattr("sys.argv", ["git-calculator", "cycle-time", repo, "--output", str(tmp_path)])
        with pytest.raises(SystemExit) as done:
            cli.main()
        assert done.value.code == 0
        with open(next(tmp_path.rglob(f"{repo}/cycle_time_by_week.csv"), tmp_path / "cycle_time_by_week.csv"), newline="") as f:
            return [r["week"] for r in csv.DictReader(f)]

    weeks("first")
    monkeypatch.setattr(pc, "_gh_list", lambda repo, search, limit: [ITEMS[6]])
    assert weeks("second") == ["2024-01-08"]
