"""Rework rate, fix cascade and lines throughput on a small repository with known answers."""

import os
import subprocess
import tempfile
from datetime import datetime, timezone

import pytest

from git_calculator.calculators.rework_calculator import (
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
      c4 adds c.py, 4 lines, so the January weeks are older than 28 days and settle.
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


def test_lines_and_rework_rate(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    jan1 = rows["2024-01-01"]
    assert jan1["changes"] == 2                      # the bot change is left out
    assert (jan1["lines_added"], jan1["lines_deleted"]) == (12, 2)
    assert jan1["rework_rate"] == pytest.approx(100 * 2 / 14)   # c2 replaced 2 existing lines of 14 changed
    jan15 = rows["2024-01-15"]
    assert (jan15["lines_added"], jan15["lines_deleted"]) == (5, 3)  # README.md skipped
    assert jan15["rework_rate"] == pytest.approx(100 * 3 / 8)


def test_fix_cascade_is_line_weighted_and_settles(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    # c1's 10 lines: 2 rewritten by c2 and 3 deleted by c3, within 28 days; c2's 2 lines: none.
    assert rows["2024-01-01"]["fix_cascade"] == pytest.approx(100 * 5 / 12)
    # c4 is the newest change, so its week can't be settled yet.
    assert rows["2024-03-04"]["fix_cascade"] is None


def test_fix_cascade_early_reading_counts_only_rewrites_made_so_far(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo))}
    # As of the end of the first week only c2's 2-line rewrite had happened.
    assert rows["2024-01-01"]["fix_cascade_now"] == pytest.approx(100 * 2 / 12)


def test_window_limits_what_counts(repo):
    rows = {r["week"]: r for r in weekly_metrics(load_changes(repo), window_days=7)}
    # With a 7-day window, c3's deletion (15 days after c1) no longer counts.
    assert rows["2024-01-01"]["fix_cascade"] == pytest.approx(100 * 2 / 12)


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
