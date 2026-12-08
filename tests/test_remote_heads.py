"""Refresh asks GitHub for branch heads in batches and fetches only repos
that moved, instead of running `git fetch` in every repo."""
import json

from src.core.repo_scanner import (
    RepoStatus, github_slug, heads_query, needs_fetch, parse_heads,
)
from tests.test_inferred_upstream import (
    commit, git, other_clone_pushes, scan,
)
from tests.test_matches_remote import tracked_clone


def test_github_slug_forms():
    assert github_slug("https://github.com/o/r") == "o/r"
    assert github_slug("https://github.com/o/r.git\n") == "o/r"
    assert github_slug("https://user@github.com/o/my.repo/") == "o/my.repo"
    assert github_slug("git@github.com:o/r.git") == "o/r"
    assert github_slug("ssh://git@github.com/o/r") == "o/r"
    assert github_slug("https://gitlab.com/o/r") == ""
    assert github_slug("C:/repos/r.git") == ""
    assert github_slug("https://github.com.evil.example/o/r") == ""


def test_heads_query_quotes_names():
    q = heads_query(["o/r", 'x/we"ird'])
    assert 'r0: repository(owner: "o", name: "r")' in q
    assert json.dumps('we"ird') in q


def test_parse_heads_drops_missing_and_paged_repos():
    data = {
        "r0": {"refs": {"pageInfo": {"hasNextPage": False},
                        "nodes": [{"name": "main", "target": {"oid": "a"}}]}},
        "r1": None,  # not found / no access
        "r2": {"refs": {"pageInfo": {"hasNextPage": True}, "nodes": []}},
    }
    assert parse_heads(["o/a", "o/b", "o/c"], data) == {"o/a": {"main": "a"}}


def st(**kw):
    return RepoStatus(path="p", label="p", **kw)


def test_needs_fetch_decisions():
    heads = {"o/r": {"main": "a", "dev": "b"}}
    same = st(github_slug="o/r", origin_refs={"main": "a", "dev": "b"})
    assert not needs_fetch(same, heads)
    # A local-only stale remote branch (deleted on GitHub) needs nothing.
    extra = st(github_slug="o/r",
               origin_refs={"main": "a", "dev": "b", "old": "c"})
    assert not needs_fetch(extra, heads)
    assert needs_fetch(st(github_slug="o/r", origin_refs={"main": "a"}), heads)
    assert needs_fetch(st(github_slug="o/r",
                          origin_refs={"main": "z", "dev": "b"}), heads)
    assert needs_fetch(st(github_slug="o/unknown"), heads)
    assert needs_fetch(st(), heads)  # not on GitHub: fetch as before
    assert not needs_fetch(st(no_remote=True), heads)


def test_scan_records_origin_heads(tmp_path):
    remote, local = tracked_clone(tmp_path)
    git(local, "remote", "set-url", "origin", "https://github.com/o/r.git")
    s = scan(local)
    assert s.github_slug == "o/r"
    assert s.origin_refs == {"main": git(local, "rev-parse", "HEAD")}


def test_new_commit_on_github_is_detected(tmp_path):
    remote, local = tracked_clone(tmp_path)
    other_clone_pushes(tmp_path, remote, "b")
    git(local, "remote", "set-url", "origin", "https://github.com/o/r.git")
    s = scan(local)
    # Stand-in for GitHub's answer: the bare remote's real heads.
    heads = {"o/r": {"main": git(remote, "rev-parse", "main")}}
    assert needs_fetch(s, heads)
    git(local, "remote", "set-url", "origin", str(remote))
    git(local, "fetch", "-q")
    git(local, "remote", "set-url", "origin", "https://github.com/o/r.git")
    assert not needs_fetch(scan(local), heads)
