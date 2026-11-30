"""Inventory waiting to be merged to main, from pull request records with known answers."""

from datetime import datetime, timezone

from git_calculator.calculators.pr_inventory_calculator import daily_inventory, open_lines, parse_pull_requests

ITEMS = [
    # opened Mon, merged Wed: 100 + 20 lines
    {"number": 1, "isDraft": False, "additions": 100, "deletions": 20, "createdAt": "2024-01-01T09:00:00Z",
     "mergedAt": "2024-01-03T09:00:00Z", "closedAt": "2024-01-03T09:00:00Z", "updatedAt": "2024-01-03T09:00:00Z", "author": {"login": "dev"}, "baseRefName": "main"},
    # a draft, opened Tue and still open: counts
    {"number": 2, "isDraft": True, "additions": 50, "deletions": 0, "createdAt": "2024-01-02T09:00:00Z",
     "mergedAt": None, "closedAt": None, "author": {"login": "dev2"}, "baseRefName": "main"},
    # closed without merging on Tue
    {"number": 3, "isDraft": False, "additions": 7, "deletions": 3, "createdAt": "2024-01-01T10:00:00Z",
     "mergedAt": None, "closedAt": "2024-01-02T10:00:00Z", "author": {"login": "dev"}, "baseRefName": "main"},
    # a bot's pull requests: left out (GitHub App, or flagged as a bot)
    {"number": 4, "isDraft": False, "additions": 900, "deletions": 900, "createdAt": "2024-01-01T09:00:00Z",
     "mergedAt": None, "closedAt": None, "author": {"login": "app/dependabot"}, "baseRefName": "main"},
    {"number": 6, "isDraft": False, "additions": 70, "deletions": 0, "createdAt": "2024-01-01T09:00:00Z",
     "mergedAt": None, "closedAt": None, "author": {"login": "release-helper", "is_bot": True}, "baseRefName": "main"},
    # into another branch: left out when the base is main
    {"number": 5, "isDraft": False, "additions": 40, "deletions": 0, "createdAt": "2024-01-01T09:00:00Z",
     "mergedAt": None, "closedAt": None, "author": {"login": "dev"}, "baseRefName": "release"},
]


def at(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def test_open_lines_counts_drafts_and_leaves_out_bots_and_other_branches():
    prs = parse_pull_requests(ITEMS, base="main")
    assert open_lines(prs, at("2024-01-01T12:00:00")) == 120 + 10        # PR 1 and PR 3
    assert open_lines(prs, at("2024-01-02T12:00:00")) == 120 + 50         # PR 3 closed, draft PR 2 opened
    assert open_lines(prs, at("2024-01-03T12:00:00")) == 50               # PR 1 merged
    assert open_lines(prs, at("2023-12-31T12:00:00")) == 0


def test_without_a_base_every_branch_counts():
    prs = parse_pull_requests(ITEMS)
    assert open_lines(prs, at("2024-01-03T12:00:00")) == 50 + 40


def test_daily_readings_end_with_a_reading_at_the_end():
    prs = parse_pull_requests(ITEMS, base="main")
    readings = daily_inventory(prs, at("2024-01-01T00:00:00"), at("2024-01-03T18:00:00"))
    assert [v for _, v in readings] == [130, 170, 50, 50]
    assert readings[-1][0] == at("2024-01-03T18:00:00")


def test_stored_pull_requests_are_updated_incrementally(monkeypatch, tmp_path):
    import git_calculator.calculators.pr_inventory_calculator as pc
    searches = []
    batches = [ITEMS, [dict(ITEMS[1], mergedAt="2024-01-05T09:00:00Z", closedAt="2024-01-05T09:00:00Z", updatedAt="2024-01-05T09:00:00Z")]]
    monkeypatch.setattr(pc, "_gh_list", lambda repo, search, limit: searches.append(search) or batches[len(searches) - 1])
    first = pc.fetch_pull_requests("repo", base="main", data_dir=str(tmp_path))
    assert open_lines(first, at("2024-01-06T12:00:00")) == 50       # the draft is still open
    second = pc.fetch_pull_requests("repo", base="main", data_dir=str(tmp_path))
    assert searches[1] is not None and searches[1].startswith("updated:>=")   # only recent updates asked for
    assert open_lines(second, at("2024-01-06T12:00:00")) == 0       # stored rows merged with the update
    assert len(second) == len(first)
