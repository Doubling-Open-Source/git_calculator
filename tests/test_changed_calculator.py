"""Changed, churn and lines throughput on a small repository with known answers."""

import csv
import os
import subprocess
import tempfile
from datetime import datetime, timezone

import pytest

import git_calculator.calculators.changed_calculator as chg
import git_calculator.calculators.pr_inventory_calculator as pc
from git_calculator import cli
from git_calculator.calculators.changed_calculator import (
    load_changes,
    release_times,
    tier_for_hours,
    tier_for_share,
    weekly_metrics,
)


def _commit(repo, when, author="Dev", message="change"):
    env = dict(os.environ, GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when,
               GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL=f"{author.lower()}@example.com",
               GIT_COMMITTER_NAME=author, GIT_COMMITTER_EMAIL=f"{author.lower()}@example.com")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(["git", "-C", repo, "commit", "-q", "-m", message], check=True, env=env)


def _write(repo, name, lines):
    with open(os.path.join(repo, name), "w") as f:
        f.write("".join(f"{l}\n" for l in lines))


@pytest.fixture()
def repo():
    """
    2023-12-20: an initial import, left out like every first commit.
    Week of 2024-01-01:
      c1 (Mon) adds a.py, 10 lines.
      c2 (Tue) rewrites 2 of c1's lines (lines 1-2).
      bot (Wed) edits a.py too, and must be left out.
    Week of 2024-01-15:
      c3 deletes 3 more of c1's lines (lines 8-10) and adds b.py, 5 lines.
      README.md changes are skipped.
    Week of 2024-03-04:
      c4 adds c.py, 4 lines.
    A release tag on 2024-01-02, two tags within 10 minutes on 2024-01-16.
    """
    d = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
    _write(d, "init.txt", ["initial import"]); _commit(d, "2023-12-20T10:00:00Z")  # the first commit is left out
    _write(d, "a.py", [f"a{i}" for i in range(1, 11)]); _commit(d, "2024-01-01T10:00:00Z")
    _write(d, "a.py", ["A1", "A2"] + [f"a{i}" for i in range(3, 11)]); _commit(d, "2024-01-02T10:00:00Z")
    subprocess.run(["git", "-C", d, "tag", "v1"], check=True,
                   env=dict(os.environ, GIT_COMMITTER_DATE="2024-01-02T12:00:00Z"))
    _write(d, "a.py", ["A1", "A2"] + [f"a{i}" for i in range(3, 11)] + ["bot line"])
    _commit(d, "2024-01-03T10:00:00Z", author="release-bot", message="Version Packages")
    _write(d, "a.py", ["A1", "A2"] + [f"a{i}" for i in range(3, 8)] + ["bot line"])
    _write(d, "b.py", [f"b{i}" for i in range(1, 6)])
    _write(d, "README.md", ["docs"])
    _commit(d, "2024-01-16T10:00:00Z")
    for tag, when in (("v2", "2024-01-16T12:00:00Z"), ("v2-web", "2024-01-16T12:05:00Z")):
        subprocess.run(["git", "-C", d, "tag", "-a", tag, "-m", tag], check=True,
                       env=dict(os.environ, GIT_COMMITTER_DATE=when))
    _write(d, "c.py", [f"c{i}" for i in range(1, 5)]); _commit(d, "2024-03-04T10:00:00Z")
    yield d
    subprocess.run(["rm", "-rf", d])


def test_lines_and_changed(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    jan1 = rows["2024-01-01"]
    assert jan1["changes"] == 2                      # the bot change is left out
    assert (jan1["lines_added"], jan1["lines_deleted"]) == (12, 2)
    assert jan1["changed"] == pytest.approx(100 * 2 / 14)   # c2 replaced 2 existing lines of 14 changed
    jan15 = rows["2024-01-15"]
    assert (jan15["lines_added"], jan15["lines_deleted"]) == (5, 3)  # README.md skipped
    assert jan15["changed"] == pytest.approx(100 * 3 / 8)


def test_churn_counts_rewrites_of_recent_code(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    # c2 rewrote 2 lines c1 wrote a day earlier: 2 of the 14 lines changed that week.
    assert rows["2024-01-01"]["churn"] == pytest.approx(100 * 2 / 14)
    # c3 deleted 3 lines c1 wrote 15 days earlier: 3 of the 8 lines changed that week.
    assert rows["2024-01-15"]["churn"] == pytest.approx(100 * 3 / 8)
    # Churn is part of Changed, never more.
    assert all(r["churn"] <= r["changed"] for r in rows.values() if r["churn"] is not None)


def test_churn_window_limits_what_counts_as_recent(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo), window_days=7)}
    # With a 7-day window, c1's lines were 15 days old when c3 deleted them: changed, but not churn.
    assert rows["2024-01-15"]["churn"] == 0
    assert rows["2024-01-15"]["changed"] == pytest.approx(100 * 3 / 8)


def test_release_events_merge_tags_within_ten_minutes(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo), release_times(repo))}
    assert (rows["2024-01-01"]["release_days"], rows["2024-01-01"]["release_events"]) == (1, 1)
    assert (rows["2024-01-15"]["release_days"], rows["2024-01-15"]["release_events"]) == (1, 1)


def test_first_and_excluded_commits_are_left_out(repo):
    shas = subprocess.run(["git", "-C", repo, "rev-list", "--reverse", "HEAD"], capture_output=True, text=True).stdout.split()
    assert shas[0] not in {c.sha for c in load_changes(repo)}
    changes = load_changes(repo, exclude=(shas[1][:8],))
    assert shas[1] not in {c.sha for c in changes}


def test_tiers():
    assert [tier_for_share(v) for v in (0, 5, 6, 10, 11, 20, 21)] == ["Elite", "Elite", "High", "High", "Medium", "Medium", "Low"]
    assert [tier_for_hours(h) for h in (0.5, 2, 30, 200, 1000)] == ["Elite+", "Elite", "High", "Medium", "Low"]
    assert tier_for_share(None) is None


def test_removed_lines_that_look_like_headers_and_paths_with_spaces():
    """A deleted SQL comment ('-- x') shows as '--- x' in a diff; it must not be read as a file header."""
    d = tempfile.mkdtemp()
    try:
        subprocess.run(["git", "init", "-q", "-b", "main", d], check=True)
        _write(d, "init.txt", ["initial import"]); _commit(d, "2024-01-01T10:00:00Z")
        _write(d, "q one.sql", ["select 1;", "-- keep in sync", "select 2;"]); _commit(d, "2024-01-02T10:00:00Z")
        _write(d, "q one.sql", ["select 1;", "select 2;"]); _commit(d, "2024-01-03T10:00:00Z")
        last = load_changes(d)[-1]
        assert (last.added, last.removed, sum(last.origins.values())) == (0, 1, 1)
    finally:
        subprocess.run(["rm", "-rf", d])


def test_stored_blame_results_match_and_are_reused(repo, monkeypatch):
    import git_calculator.calculators.changed_calculator as rc
    data = tempfile.mkdtemp()
    first = weekly_metrics(load_changes(repo, data_dir=data))
    assert os.path.exists(os.path.join(data, "changes.csv")) and os.path.exists(os.path.join(data, "line_origins.csv"))
    calls = []
    real = rc.blame_change
    monkeypatch.setattr(rc, "blame_change", lambda r, s: calls.append(s) or real(r, s))
    second = weekly_metrics(load_changes(repo, data_dir=data))
    assert second == first and calls == []          # nothing blamed again, same answers
    subprocess.run(["rm", "-rf", data])


def test_since_traces_only_later_changes_with_the_same_results(repo, monkeypatch):
    full = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    traced, real = [], chg.blame_change
    monkeypatch.setattr(chg, "blame_change", lambda r, s: traced.append(s) or real(r, s))
    late = {r["week"]: r for r in weekly_metrics(load_changes(repo, since=datetime(2024, 1, 15, tzinfo=timezone.utc)))}
    assert len(traced) == 2
    # Churn still sees that the lines c3 deleted were written 15 days earlier, before `since`.
    assert late["2024-01-15"] == full["2024-01-15"]
    assert late["2024-03-04"] == full["2024-03-04"]


def test_a_recent_first_run_does_not_store_empty_older_changes(repo, tmp_path):
    load_changes(repo, since=datetime(2024, 1, 15, tzinfo=timezone.utc), data_dir=str(tmp_path))
    assert load_changes(repo, data_dir=str(tmp_path)) == load_changes(repo)


def _pr(number, opened, merged, lines):
    return {"number": number, "isDraft": False, "additions": lines, "deletions": 0, "createdAt": opened, "mergedAt": merged,
            "closedAt": merged, "updatedAt": merged, "author": {"login": "dev"}, "baseRefName": "main"}


def _run_weekly(monkeypatch, repo, output, *args):
    monkeypatch.setattr("sys.argv", ["git-calculator", "weekly", repo, "--output", str(output), *args])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 0
    with open(output / os.path.basename(repo) / "weekly.csv", newline="") as f:
        return {r["week"]: r for r in csv.DictReader(f)}


def test_weekly_command_shows_inventory_changed_and_churn(repo, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(pc, "_default_branch", lambda r: "main")
    monkeypatch.setattr(pc, "_gh_list", lambda r, search, limit: [
        _pr(1, "2024-01-02T09:00:00Z", "2024-01-04T09:00:00Z", 100),
        _pr(2, "2024-01-03T09:00:00Z", "2024-01-09T09:00:00Z", 30),
    ])
    rows = _run_weekly(monkeypatch, repo, tmp_path)
    # Both pull requests were open at noon on 3 January; only the second at the start of the next week.
    assert rows["2024-01-01"] == {"week": "2024-01-01", "inventory_peak_lines": "130", "changed_percent": "14.3", "churn_percent": "14.3"}
    # A week without changes still shows its inventory, with no percentages.
    assert rows["2024-01-08"] == {"week": "2024-01-08", "inventory_peak_lines": "30", "changed_percent": "", "churn_percent": ""}
    assert rows["2024-01-15"]["changed_percent"] == "37.5"
    assert "2024-01-15" in capsys.readouterr().out
    since = _run_weekly(monkeypatch, repo, tmp_path, "--since", "2024-01-17")  # a Wednesday: the whole week is shown
    assert min(since) == "2024-01-15"
    assert since["2024-01-15"] == rows["2024-01-15"]


def test_weekly_command_reads_the_fetched_branch_not_a_stale_local_one(repo, monkeypatch, tmp_path):
    clone = str(tmp_path / "clone")
    subprocess.run(["git", "clone", "-q", repo, clone], check=True)
    subprocess.run(["git", "-C", clone, "reset", "-q", "--hard", "HEAD~1"], check=True)  # main without c4
    monkeypatch.setattr(pc, "_default_branch", lambda r: "main")
    monkeypatch.setattr(pc, "_gh_list", lambda r, search, limit: [])
    assert _run_weekly(monkeypatch, clone, tmp_path)["2024-03-04"]["changed_percent"] == "0.0"


def test_weekly_command_fails_when_github_cannot_be_read(repo, monkeypatch, tmp_path):
    def fail(r, search, limit):
        raise RuntimeError("no access")

    monkeypatch.setattr(pc, "_default_branch", lambda r: "main")
    monkeypatch.setattr(pc, "_gh_list", fail)
    monkeypatch.setattr("sys.argv", ["git-calculator", "weekly", repo, "--output", str(tmp_path)])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 1
