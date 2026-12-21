# /// script
# requires-python = ">=3.11"
# dependencies = ["pytest>=8"]
# ///
"""Landing (D48): hub paths to main, projects/ to a goal branch, one tree.
Run: uv run --script plugins/kit/tests/test_landing.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from kitlib import landing, undo  # noqa: E402
from kitlib.common import KitError, git  # noqa: E402

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@x", "GIT_TERMINAL_PROMPT": "0"}


def sh(*argv: str, cwd: Path) -> str:
    out = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, env=ENV, check=True)
    return out.stdout.strip()


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    sh("git", "init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=ws)
    sh("git", "config", "user.name", "t", cwd=ws)
    sh("git", "config", "user.email", "t@x", cwd=ws)
    (ws / "README.md").write_text("# ws\n")
    (ws / "projects").mkdir()
    (ws / "projects" / "README.md").write_text("projects\n")
    sh("git", "add", "-A", cwd=ws)
    sh("git", "commit", "-q", "-m", "Start", cwd=ws)
    sh("git", "remote", "add", "origin", str(origin), cwd=ws)
    sh("git", "push", "-q", "-u", "origin", "main", cwd=ws)
    return ws, origin


def write(ws: Path, rel: str, text: str) -> None:
    p = ws / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_hub_only_lands_on_main(repos):
    ws, _ = repos
    write(ws, "docs/note.md", "hello\n")
    result = landing.land(ws, "Add a note")
    assert result["landed"] and "docs/note.md" in result["hub"] and not result["projects"]
    # A docs change also lands the OKF log and index the kit keeps (D60).
    assert {"docs/log.md", "docs/index.md"} <= set(result["hub"])
    assert sh("git", "log", "-1", "--format=%s", cwd=ws) == "Add a note"
    assert sh("git", "status", "--porcelain", cwd=ws) == ""


def test_project_lands_on_branch_not_main(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", '{"goal": "ship-app"}\n')
    write(ws, "projects/app/main.py", "print('hi')\n")
    write(ws, "goals/ship-app/README.md", "goal\n")
    head_before = sh("git", "rev-parse", "HEAD", cwd=ws)
    result = landing.land(ws, "First cut of the app")
    assert result["hub"] == ["goals/ship-app/README.md"]
    assert result["projects"][0]["branch"] == "goal/ship-app" and result["projects"][0]["committed"]
    # main moved only for the hub file; the branch holds the project files.
    assert "projects/app/main.py" not in sh("git", "ls-tree", "-r", "--name-only", "HEAD", cwd=ws)
    assert "projects/app/main.py" in sh("git", "ls-tree", "-r", "--name-only", "goal/ship-app", cwd=ws)
    assert sh("git", "rev-parse", "HEAD", cwd=ws) != head_before
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=ws) == "main"
    # Working tree still has the project file; a second land is a no-op for it.
    assert (ws / "projects/app/main.py").exists()
    again = landing.land(ws, "Nothing new")
    assert again["landed"] is False or not again["projects"] or again["projects"][0]["committed"] is False


def test_second_land_adds_a_commit_on_the_branch(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "one")
    write(ws, "projects/app/a.py", "2\n")
    write(ws, "projects/app/b.py", "b\n")
    landing.land(ws, "two")
    log = sh("git", "log", "--format=%s", "project/app", cwd=ws).splitlines()
    assert log[:2] == ["two", "one"]
    assert sh("git", "show", "project/app:projects/app/a.py", cwd=ws) == "2"


def test_deleted_project_file_is_removed_on_branch(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/a.py", "1\n")
    write(ws, "projects/app/old.py", "old\n")
    landing.land(ws, "one")
    (ws / "projects/app/old.py").unlink()
    landing.land(ws, "drop old")
    assert "projects/app/old.py" not in sh("git", "ls-tree", "-r", "--name-only", "project/app", cwd=ws)


def test_secret_blocks_everything(repos):
    ws, _ = repos
    write(ws, "docs/ok.md", "fine\n")
    write(ws, "projects/app/config.py", 'TOKEN = "ghp_Zq8vL2mN4pR7sT1uW9xA3bC5dE6fG0hJkLmN"\n')
    with pytest.raises(KitError) as exc:
        landing.land(ws, "oops")
    assert "secret" in str(exc.value)
    assert sh("git", "log", "--format=%s", cwd=ws).splitlines() == ["Start"]
    assert sh("git", "branch", "--list", "project/app", cwd=ws) == ""


def test_sync_end_pushes_main_and_branch_and_opens_pr(repos):
    ws, origin = repos
    write(ws, "docs/n.md", "n\n")
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    opened = []

    def fake_open_pr(root, branch, project):
        opened.append((branch, project))
        return {"number": 7, "opened": True}

    report = landing.sync(ws, "end", open_pr=fake_open_pr)
    pushed = {p["branch"]: p["ok"] for p in report["pushed"]}
    assert pushed == {"main": True, "goal/g": True}
    assert opened == [("goal/g", "app")]
    assert sh("git", "rev-parse", "goal/g", cwd=ws) == sh("git", "--git-dir", str(origin), "rev-parse", "goal/g", cwd=ws)


def test_sync_start_after_remote_merge_lands_project_on_main(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    # The caretaker (another clone) fixes a file on the branch and merges it into main.
    other = tmp_path / "other"
    sh("git", "clone", "-q", str(origin), str(other), cwd=tmp_path)
    sh("git", "config", "user.name", "c", cwd=other); sh("git", "config", "user.email", "c@x", cwd=other)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/a.py").write_text("1  # fixed by caretaker\n")
    sh("git", "commit", "-q", "-am", "Fix lint", cwd=other)
    sh("git", "checkout", "-q", "main", cwd=other)
    sh("git", "merge", "-q", "--no-ff", "-m", "Merge goal/g", "goal/g", cwd=other)
    sh("git", "push", "-q", "origin", "main", ":goal/g", cwd=other)

    report = landing.sync(ws, "start", open_pr=None)
    assert any("landed on main" in n for n in report["notes"])
    assert (ws / "projects/app/a.py").read_text() == "1  # fixed by caretaker\n"
    assert sh("git", "status", "--porcelain", cwd=ws) == ""
    assert landing.landed_state(ws)["projects"] == {}
    assert sh("git", "branch", "--list", "goal/g", cwd=ws) == ""


def test_sync_start_picks_up_caretaker_commit_on_open_branch(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = tmp_path / "other"
    sh("git", "clone", "-q", str(origin), str(other), cwd=tmp_path)
    sh("git", "config", "user.name", "c", cwd=other); sh("git", "config", "user.email", "c@x", cwd=other)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/a.py").write_text("2\n")
    sh("git", "commit", "-q", "-am", "Fix", cwd=other)
    sh("git", "push", "-q", "origin", "goal/g", cwd=other)

    landing.sync(ws, "start", open_pr=None)
    assert (ws / "projects/app/a.py").read_text() == "2\n"
    assert sh("git", "rev-parse", "goal/g", cwd=ws) == sh("git", "rev-parse", "origin/goal/g", cwd=ws)
    # And a further local edit lands on top of the caretaker's commit, not over it.
    (ws / "projects/app/a.py").write_text("3\n")
    landing.land(ws, "more")
    assert sh("git", "log", "--format=%s", "goal/g", cwd=ws).splitlines()[:3] == ["more", "Fix", "work"]


def _caretaker_clone(tmp_path, origin):
    other = tmp_path / "other"
    sh("git", "clone", "-q", str(origin), str(other), cwd=tmp_path)
    sh("git", "config", "user.name", "c", cwd=other); sh("git", "config", "user.email", "c@x", cwd=other)
    return other


def test_sync_merges_diverged_branch_when_lines_differ(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "line1\nline2\nline3\n")
    write(ws, "projects/app/b.py", "b\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/b.py").write_text("b fixed by caretaker\n")
    sh("git", "commit", "-q", "-am", "Fix b", cwd=other)
    sh("git", "push", "-q", "origin", "goal/g", cwd=other)
    # Meanwhile this computer edited a.py and landed it (a session that ended before the next sync).
    write(ws, "projects/app/a.py", "line1\nline2 edited here\nline3\n")
    landing.land(ws, "local edit")
    report = landing.sync(ws, "start", open_pr=None)
    assert any("brought together" in n for n in report["notes"])
    assert (ws / "projects/app/a.py").read_text() == "line1\nline2 edited here\nline3\n"
    assert (ws / "projects/app/b.py").read_text() == "b fixed by caretaker\n"
    # The branch is still open, so the folder sits in the tree as the branch's version, fully landed.
    assert landing.working_tree_of_prefix(ws, "projects/app") == landing.tree_of_prefix(ws, "goal/g", "projects/app")
    assert len(sh("git", "rev-list", "--parents", "-1", "goal/g", cwd=ws).split()) == 3  # a merge commit


def test_sync_conflict_becomes_needs_you_item(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "same line\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/a.py").write_text("caretaker version\n")
    sh("git", "commit", "-q", "-am", "Fix a", cwd=other)
    sh("git", "push", "-q", "origin", "goal/g", cwd=other)
    write(ws, "projects/app/a.py", "my version\n")
    landing.land(ws, "local edit")
    report = landing.sync(ws, "start", open_pr=None)
    assert report.get("conflicts") == ["app"]
    needs = (ws / "NEEDS-YOU.md").read_text()
    assert "Two versions of app need your pick" in needs and "rebase" not in needs.lower()
    # The folder keeps this computer's version while it waits, and the branch isn't pushed over GitHub's.
    assert (ws / "projects/app/a.py").read_text() == "my version\n"
    assert not any(r["branch"] == "goal/g" for r in report["pushed"])
    # Nothing was lost: both versions still exist as commits.
    assert sh("git", "show", "goal/g:projects/app/a.py", cwd=ws) == "my version"
    assert sh("git", "show", "origin/goal/g:projects/app/a.py", cwd=ws) == "caretaker version"


def test_sync_after_squash_merge_then_new_edit_starts_from_main(repos, tmp_path):
    """kit pr merge squashes: the merged branch is never main's ancestor."""
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "checkout", "-q", "main", cwd=other)
    sh("git", "merge", "-q", "--squash", "origin/goal/g", cwd=other)
    sh("git", "commit", "-q", "-m", "Update app (#1)", cwd=other)
    sh("git", "push", "-q", "origin", "main", ":goal/g", cwd=other)
    # Session two: an unsaved edit sits in the tree before sync (the 2026-11-09 cloud case).
    write(ws, "projects/app/a.py", "2\n")
    report = landing.sync(ws, "start", open_pr=None)
    assert "Update app (#1)" in sh("git", "log", "--format=%s", "-3", cwd=ws)
    assert (ws / "projects/app/a.py").read_text() == "2\n"
    # sync landed the unsaved edit on a fresh branch based on the squash-merged main,
    # so the next pull request has no conflict; a further land finds nothing new.
    assert sh("git", "merge-base", "--is-ancestor", "main", "goal/g", cwd=ws) == ""
    assert sh("git", "log", "--format=%s", "-2", "goal/g", cwd=ws).splitlines() == \
        ["Save unfinished work from an earlier session", "Update app (#1)"]
    again = landing.land(ws, "second edit")
    assert again["landed"] is False or not again["projects"][0]["committed"]


def test_land_from_detached_head_at_main(repos):
    ws, _ = repos
    sh("git", "checkout", "-q", "--detach", cwd=ws)
    write(ws, "docs/cloud.md", "from the cloud\n")
    result = landing.land(ws, "Caretaker: note")
    assert result["landed"]
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=ws) == "main"


def test_land_from_detached_head_ahead_of_stale_main(repos, tmp_path):
    """A cached sandbox checks out the new commit while local main stays behind."""
    ws, origin = repos
    other = _caretaker_clone(tmp_path, origin)
    (other / "docs").mkdir(exist_ok=True)
    (other / "docs" / "n.md").write_text("---\ntype: how-to\n---\nn\n")
    sh("git", "add", "-A", cwd=other); sh("git", "commit", "-q", "-m", "Remote change", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    sh("git", "fetch", "-q", "origin", cwd=ws)
    sh("git", "checkout", "-q", "--detach", "origin/main", cwd=ws)  # local main is now behind HEAD
    write(ws, "docs/cloud.md", "---\ntype: how-to\n---\nfrom the cloud\n")
    result = landing.land(ws, "Caretaker: note")
    assert result["landed"]
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=ws) == "main"
    assert sh("git", "log", "--format=%s", "-2", cwd=ws).splitlines() == ["Caretaker: note", "Remote change"]


def test_land_refuses_off_main(repos):
    ws, _ = repos
    sh("git", "checkout", "-q", "-b", "side", cwd=ws)
    write(ws, "x.md", "x\n")
    with pytest.raises(KitError):
        landing.land(ws, "x")


# ---------------------------------------------------------------- undo (D80)

def _safe_point(ws: Path, origin: Path, date: str) -> str:
    sha = sh("git", "rev-parse", "HEAD", cwd=ws)
    sh("git", "update-ref", f"refs/tags/safe/{date}", sha, cwd=origin)
    return sha


def test_undo_restores_main_as_a_new_commit(repos):
    ws, origin = repos
    good = _safe_point(ws, origin, "2026-11-08")
    write(ws, "docs/note.md", "a mistake\n")
    landing.land(ws, "Oops")
    sh("git", "push", "-q", "origin", "main", cwd=ws)
    bad = sh("git", "rev-parse", "HEAD", cwd=ws)
    listed = undo.list_points(ws)
    assert [p["tag"] for p in listed["points"]] == ["safe/2026-11-08"] and listed["main_is_at"] == []
    result = undo.undo(ws, "safe/2026-11-08")
    assert result["undone"] and result["via"] == "main"
    head = sh("git", "rev-parse", "HEAD", cwd=ws)
    assert sh("git", "rev-parse", "HEAD^{tree}", cwd=ws) == sh("git", "rev-parse", f"{good}^{{tree}}", cwd=ws)
    assert sh("git", "rev-parse", "HEAD^", cwd=ws) == bad  # history kept: the mistake is the parent
    assert sh("git", "rev-parse", "main", cwd=origin) == head  # pushed, fast-forward
    assert not (ws / "docs" / "note.md").exists()
    assert undo.list_points(ws)["main_is_at"] == ["safe/2026-11-08"]  # same content, newer commit
    assert undo.undo(ws, "safe/2026-11-08")["reason"].startswith("main already matches")


def test_undo_keeps_open_project_branches(repos):
    ws, origin = repos
    write(ws, "projects/lister/README.md", "lister\n")
    write(ws, "projects/lister/.kit.json", '{"goal": "sell"}\n')
    landing.land(ws, "Start the lister")  # goes to goal/sell, main untouched
    _safe_point(ws, origin, "2026-11-08")
    write(ws, "README.md", "a mistake\n")
    landing.land(ws, "Oops")
    sh("git", "push", "-q", "origin", "main", cwd=ws)
    write(ws, "projects/lister/README.md", "lister, unsaved edit\n")  # unsaved work in the open branch
    result = undo.undo(ws, "safe/2026-11-08")
    assert result["undone"]
    assert (ws / "README.md").read_text() == "# ws\n"
    # the project folder is the branch's, with the unsaved edit landed on the branch first
    assert (ws / "projects" / "lister" / "README.md").read_text() == "lister, unsaved edit\n"
    assert "unsaved edit" in sh("git", "show", "goal/sell:projects/lister/README.md", cwd=ws)
    assert not sh("git", "ls-tree", "main", "projects/lister", cwd=ws)  # still not on main


def test_undo_refuses_unsaved_work_and_unknown_points(repos):
    ws, origin = repos
    _safe_point(ws, origin, "2026-11-08")
    write(ws, "README.md", "edited\n")
    with pytest.raises(KitError, match="unsaved"):
        undo.undo(ws, "safe/2026-11-08")
    sh("git", "checkout", "-q", "--", "README.md", cwd=ws)
    with pytest.raises(KitError, match="no safe point"):
        undo.undo(ws, "safe/2020-01-01")
    with pytest.raises(KitError, match="which safe point"):
        undo.undo(ws, "yesterday")


def test_undo_goes_through_a_pull_request_when_main_refuses(repos):
    ws, origin = repos
    good = _safe_point(ws, origin, "2026-11-08")
    write(ws, "docs/note.md", "a mistake\n")
    landing.land(ws, "Oops")
    sh("git", "push", "-q", "origin", "main", cwd=ws)
    before = sh("git", "rev-parse", "main", cwd=origin)
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nwhile read old new ref; do [ \"$ref\" = refs/heads/main ] && { echo 'GH013: rule violations'; exit 1; }; done; exit 0\n")
    hook.chmod(0o755)
    opened = {}

    def fake_open_pr(slug, branch, title, body, base="main", review=None):
        opened.update({"slug": slug, "branch": branch, "title": title})
        return {"number": 9, "sha": sh("git", "rev-parse", branch, cwd=ws), "opened": True}
    import kitlib.github as gh
    statuses = []
    gh_post = gh.post_review_status
    gh.post_review_status = lambda slug, sha, state, desc, target_url="": statuses.append((sha, state, desc)) or {}
    gh.repo_slug = lambda root: "o/r"
    try:
        result = undo.undo(ws, "safe/2026-11-08", open_pr=fake_open_pr)
    finally:
        gh.post_review_status = gh_post
    assert result["via"] == "pull_request" and result["pr"]["number"] == 9
    assert opened["branch"] == "undo/2026-11-08" and statuses and statuses[0][1] == "success"
    assert sh("git", "rev-parse", "main", cwd=origin) == before  # main untouched
    assert sh("git", "rev-parse", "main", cwd=ws) == before  # local main put back
    assert sh("git", "rev-parse", "undo/2026-11-08^{tree}", cwd=origin) == sh("git", "rev-parse", f"{good}^{{tree}}", cwd=ws)
    assert (ws / "docs" / "note.md").exists()  # the working tree is main's again


TOKEN = "ghp_Zq8vL2mN4pR7sT1uW9xA3bC5dE6fG0hJkLmN"


def _gitignore(ws: Path, *lines: str) -> None:
    write(ws, ".gitignore", "\n".join(lines) + "\n")
    sh("git", "add", ".gitignore", cwd=ws)
    sh("git", "commit", "-q", "-m", "Ignore", cwd=ws)
    sh("git", "push", "-q", "origin", "main", cwd=ws)


def _open_items(ws: Path) -> list[str]:
    return [i["title"] for i in json.loads((ws / ".kit/needs-you.json").read_text())["open"]]


def _files(ws: Path, rev: str) -> list[str]:
    return sh("git", "ls-tree", "-r", "--name-only", rev, cwd=ws).splitlines()


def test_land_leaves_ignored_files_off_the_branch_and_sync_keeps_them(repos):
    """Issue #5, notes 2 and 3: land staged project folders with --force, so a
    .venv and an ignored .env reached the branch without being scanned."""
    ws, _ = repos
    _gitignore(ws, ".env", "secrets/", "__pycache__/", "*.log")
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/main.py", "print('hi')\n")
    write(ws, "projects/app/.env", f"GITHUB_TOKEN={TOKEN}\n")
    write(ws, "projects/app/secrets/key.txt", f"{TOKEN}\n")
    write(ws, "projects/app/__pycache__/main.cpython-313.pyc", "x")
    write(ws, "projects/app/run.log", "log\n")
    # Build clutter stays out even where .gitignore forgot it.
    write(ws, "projects/app/.venv/lib/site.py", "venv\n")
    write(ws, "projects/app/web/node_modules/pkg/index.js", "nm\n")
    result = landing.land(ws, "work")  # the ignored secrets don't block: they're never staged
    assert result["projects"][0]["committed"]
    assert [f for f in _files(ws, "goal/g") if f.startswith("projects/app/")] == ["projects/app/.kit.json", "projects/app/main.py"]
    # A full sync round puts the folder back to main's version and then the branch's:
    # files git ignores are never deleted on the way, and nothing new is landed.
    for at in ("end", "start"):
        report = landing.sync(ws, at, open_pr=None)
        assert not any("unfinished" in n for n in report["notes"]), report
    for rel in (".env", "secrets/key.txt", "__pycache__/main.cpython-313.pyc", "run.log", ".venv/lib/site.py",
                "web/node_modules/pkg/index.js", "main.py"):
        assert (ws / "projects/app" / rel).exists(), rel
    assert landing.working_tree_of_prefix(ws, "projects/app") == landing.tree_of_prefix(ws, "goal/g", "projects/app")


def test_land_scans_the_project_files_it_stages(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/deep/dir/config.py", f'TOKEN = "{TOKEN}"\n')
    with pytest.raises(KitError) as exc:
        landing.land(ws, "oops")
    assert "projects/app/deep/dir/config.py" in str(exc.value)
    assert sh("git", "branch", "--list", "project/app", cwd=ws) == ""


def test_land_drops_files_a_branch_tracked_before_they_were_ignored(repos):
    """Branches that already hold a .venv (or any now-ignored file) shed it on the next land."""
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/a.py", "1\n")
    write(ws, "projects/app/build.log", "old\n")
    landing.land(ws, "one")
    assert "projects/app/build.log" in _files(ws, "project/app")
    _gitignore(ws, "*.log")
    write(ws, "projects/app/a.py", "2\n")
    landing.land(ws, "two")
    assert "projects/app/build.log" not in _files(ws, "project/app")
    assert (ws / "projects/app/build.log").exists()


def test_sync_brings_in_github_changes_when_main_diverged(repos, tmp_path):
    """Issue #5, note 1: a Dependabot merge on GitHub plus a hub commit here
    left main unable to push, every session."""
    ws, origin = repos
    other = _caretaker_clone(tmp_path, origin)
    (other / ".github").mkdir()
    (other / ".github/dependabot.yml").write_text("version: 2\n")
    sh("git", "add", "-A", cwd=other); sh("git", "commit", "-q", "-m", "Bump setup-uv (#1)", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    write(ws, ".gitleaksignore", "fingerprint\n")
    landing.land(ws, "Add gitleaksignore")
    report = landing.sync(ws, "start", open_pr=None)
    assert "brought in the changes made to main on GitHub" in report["notes"]
    assert report["pushed"] == [{"branch": "main", "ok": True, "error": ""}]
    assert sh("git", "rev-parse", "main", cwd=ws) == sh("git", "--git-dir", str(origin), "rev-parse", "main", cwd=ws)
    assert (ws / ".github/dependabot.yml").exists() and (ws / ".gitleaksignore").exists()
    assert sh("git", "status", "--porcelain", cwd=ws) == ""
    # main was joined, not rewritten: both sides are ancestors of the new tip.
    log = sh("git", "log", "--format=%s", "main", cwd=ws).splitlines()
    assert log[0] == "Bring in the changes made on GitHub" and {"Bump setup-uv (#1)", "Add gitleaksignore"} <= set(log)


def test_sync_main_conflict_asks_then_prefer_settles(repos, tmp_path):
    ws, origin = repos
    other = _caretaker_clone(tmp_path, origin)
    (other / "README.md").write_text("# from GitHub\n")
    sh("git", "commit", "-q", "-am", "Edit on GitHub", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    write(ws, "README.md", "# from here\n")
    landing.land(ws, "Edit here")
    here = sh("git", "rev-parse", "main", cwd=ws)
    report = landing.sync(ws, "start", open_pr=None)
    assert any(n.startswith("conflict on main") for n in report["notes"])
    assert sh("git", "rev-parse", "main", cwd=ws) == here  # left as is
    assert "on main and on GitHub need your pick" in (ws / "NEEDS-YOU.md").read_text()
    # The user picks this computer's version: land the NEEDS-YOU note, then settle.
    landing.land(ws, "Ask about main")
    report = landing.sync(ws, "start", open_pr=None, prefer="here", on="main")
    assert "brought in the changes made to main on GitHub" in report["notes"]
    assert (ws / "README.md").read_text() == "# from here\n"
    assert sh("git", "merge-base", "--is-ancestor", "origin/main", "main", cwd=ws) == ""
    assert _open_items(ws) == []


def test_sync_project_conflict_settled_by_prefer(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "same line\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/a.py").write_text("caretaker version\n")
    sh("git", "commit", "-q", "-am", "Fix a", cwd=other)
    sh("git", "push", "-q", "origin", "goal/g", cwd=other)
    write(ws, "projects/app/a.py", "my version\n")
    landing.land(ws, "local edit")
    assert landing.sync(ws, "start", open_pr=None).get("conflicts") == ["app"]
    report = landing.sync(ws, "start", open_pr=None, prefer="github", on="app")
    assert not report.get("conflicts")
    assert (ws / "projects/app/a.py").read_text() == "caretaker version\n"
    assert _open_items(ws) == []


def test_new_project_branch_never_reverts_a_hub_change_landed_with_it(repos):
    ws, _ = repos
    write(ws, "README.md", "# ws, edited\n")
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/a.py", "1\n")
    before = sh("git", "rev-parse", "HEAD", cwd=ws)
    landing.land(ws, "both")
    # The branch starts from main as it was; its pull request carries only the project.
    assert sh("git", "rev-parse", "project/app^", cwd=ws) == before
    assert sh("git", "diff", "--name-only", "main...project/app", cwd=ws).splitlines() == \
        ["projects/app/.kit.json", "projects/app/a.py"]


def test_two_projects_on_one_goal_branch_both_land(repos):
    ws, _ = repos
    for name in ("api", "web"):
        write(ws, f"projects/{name}/.kit.json", '{"goal": "g"}\n')
        write(ws, f"projects/{name}/main.py", f"{name}\n")
    result = landing.land(ws, "both projects")
    assert [r["project"] for r in result["projects"]] == ["api", "web"]
    files = _files(ws, "goal/g")
    assert "projects/api/main.py" in files and "projects/web/main.py" in files
    write(ws, "projects/web/main.py", "web 2\n")
    landing.land(ws, "web only")
    assert sh("git", "show", "goal/g:projects/api/main.py", cwd=ws) == "api"
    assert sh("git", "show", "goal/g:projects/web/main.py", cwd=ws) == "web 2"


def test_land_scans_the_snapshot_it_commits(repos, monkeypatch):
    """The scan reads the prepared blobs: a file cleaned after staging can't hide the token that would be committed."""
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/config.py", f'TOKEN = "{TOKEN}"\n')
    real = landing._prepare_branch

    def prepare_then_edit(root, branch, names):
        prep = real(root, branch, names)
        write(ws, "projects/app/config.py", "TOKEN = None\n")
        return prep

    monkeypatch.setattr(landing, "_prepare_branch", prepare_then_edit)
    with pytest.raises(KitError):
        landing.land(ws, "oops")
    assert sh("git", "branch", "--list", "project/app", cwd=ws) == ""


def test_refused_land_leaves_a_merged_branch_in_place(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "merge", "-q", "--squash", "origin/goal/g", cwd=other)
    sh("git", "commit", "-q", "-m", "Update app (#1)", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    sh("git", "fetch", "-q", "origin", cwd=ws)
    tip = sh("git", "rev-parse", "goal/g", cwd=ws)
    write(ws, "projects/app/config.py", f'TOKEN = "{TOKEN}"\n')
    with pytest.raises(KitError):
        landing.land(ws, "oops")
    assert sh("git", "rev-parse", "goal/g", cwd=ws) == tip


def test_sync_keeps_files_only_the_projects_own_gitignore_ignores(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/.gitignore", "local_settings.json\n")
    write(ws, "projects/app/local_settings.json", "{}\n")
    landing.land(ws, "work")
    assert "projects/app/local_settings.json" not in _files(ws, "goal/g")
    for at in ("end", "start"):
        landing.sync(ws, at, open_pr=None)
    assert (ws / "projects/app/local_settings.json").exists()
    assert (ws / "projects/app/.gitignore").exists()


def test_prefer_settles_a_file_deleted_on_one_side_and_changed_on_the_other(repos, tmp_path):
    ws, origin = repos
    write(ws, "notes.md", "one\n")
    landing.land(ws, "notes")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "rm", "-q", "notes.md", cwd=other); sh("git", "commit", "-q", "-m", "Drop notes", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    write(ws, "notes.md", "two\n")
    landing.land(ws, "Edit notes")
    assert any(n.startswith("conflict on main") for n in landing.sync(ws, "start", open_pr=None)["notes"])
    landing.land(ws, "Ask about main")
    report = landing.sync(ws, "start", open_pr=None, prefer="github", on="main")
    assert "brought in the changes made to main on GitHub" in report["notes"]
    assert not (ws / "notes.md").exists()
    assert _open_items(ws) == []


def test_prefer_settles_only_the_conflict_it_names(repos, tmp_path):
    ws, origin = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "same line\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    (other / "README.md").write_text("# from GitHub\n")
    sh("git", "commit", "-q", "-am", "Edit on GitHub", cwd=other)
    sh("git", "checkout", "-q", "goal/g", cwd=other)
    (other / "projects/app/a.py").write_text("caretaker version\n")
    sh("git", "commit", "-q", "-am", "Fix a", cwd=other)
    sh("git", "push", "-q", "origin", "main", "goal/g", cwd=other)
    write(ws, "README.md", "# from here\n")
    write(ws, "projects/app/a.py", "my version\n")
    landing.land(ws, "local edits")
    landing.sync(ws, "start", open_pr=None)
    assert sorted(_open_items(ws)) == ["Two versions of app need your pick", landing.MAIN_CONFLICT]
    landing.land(ws, "Ask")
    report = landing.sync(ws, "start", open_pr=None, prefer="github", on="app")
    assert (ws / "projects/app/a.py").read_text() == "caretaker version\n"
    assert (ws / "README.md").read_text() == "# from here\n"  # main's conflict is still the user's to settle
    assert any(n.startswith("conflict on main") for n in report["notes"])
    assert _open_items(ws) == [landing.MAIN_CONFLICT]
    with pytest.raises(KitError):
        landing.sync(ws, "start", open_pr=None, prefer="here")
    with pytest.raises(KitError):
        landing.sync(ws, "start", open_pr=None, prefer="here", on="nope")


def test_hub_commit_never_carries_a_project_file_staged_by_hand(repos):
    ws, _ = repos
    _gitignore(ws, ".env")
    write(ws, "projects/app/.env", f"GITHUB_TOKEN={TOKEN}\n")
    sh("git", "add", "-f", "projects/app/.env", cwd=ws)
    write(ws, "notes.md", "hub\n")
    landing.land(ws, "hub only")
    assert "projects/app/.env" not in _files(ws, "main")


def test_sync_never_deletes_inside_a_nested_repository_or_a_linked_folder(repos, tmp_path):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/main.py", "1\n")
    nested = ws / "projects/app/vendor/lib"
    nested.mkdir(parents=True)
    sh("git", "init", "-q", cwd=nested)
    (nested / "work.py").write_text("unpushed work\n")
    sh("git", "add", "-A", cwd=nested); sh("git", "commit", "-q", "-m", "nested", cwd=nested)
    (nested / "draft.py").write_text("not even committed\n")
    outside = tmp_path / "outside"
    write(outside, "keep.txt", "outside the workspace\n")
    (ws / "projects/linked").symlink_to(outside, target_is_directory=True)
    landing.land(ws, "work")
    for at in ("end", "start"):
        landing.sync(ws, at, open_pr=None)
    assert (nested / "work.py").exists() and (nested / "draft.py").exists() and (nested / ".git").is_dir()
    assert (outside / "keep.txt").exists()
    landing._materialize(ws, "projects/linked", "HEAD")
    assert (outside / "keep.txt").exists()


def test_put_back_never_overwrites_an_ignored_local_file(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/build.log", "committed\n")
    landing.land(ws, "one")  # the branch tracks build.log
    _gitignore(ws, "*.log")
    write(ws, "projects/app/build.log", "local\n")
    landing._materialize(ws, "projects/app", "project/app")
    assert (ws / "projects/app/build.log").read_text() == "local\n"


def test_sync_keeps_a_shared_goal_branch_while_any_project_on_it_is_unmerged(repos, tmp_path):
    ws, origin = repos
    for name in ("api", "web"):
        write(ws, f"projects/{name}/.kit.json", '{"goal": "g"}\n')
        write(ws, f"projects/{name}/main.py", f"{name}\n")
    landing.land(ws, "both")
    landing.sync(ws, "end", open_pr=None)
    other = _caretaker_clone(tmp_path, origin)
    sh("git", "checkout", "-q", "origin/goal/g", "--", "projects/api", cwd=other)  # api alone reaches main
    sh("git", "commit", "-q", "-m", "api only", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    report = landing.sync(ws, "start", open_pr=None)
    assert not any("landed on main" in n for n in report["notes"])
    assert sh("git", "branch", "--list", "goal/g", cwd=ws).strip()
    assert (ws / "projects/web/main.py").read_text() == "web\n"


def test_on_main_always_means_the_workspace_and_projects_main_the_project(repos):
    ws, _ = repos
    write(ws, "projects/main/.kit.json", "{}\n")
    write(ws, "projects/main/a.py", "1\n")
    landing.land(ws, "a project called main")
    landing.sync(ws, "start", open_pr=None, prefer="here", on="main")
    landing.sync(ws, "start", open_pr=None, prefer="here", on="projects/main")
    with pytest.raises(KitError, match="no open project branch"):
        landing.sync(ws, "start", open_pr=None, prefer="here", on="projects/nope")


def test_failed_undo_puts_the_project_folders_back(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", '{"goal": "g"}\n')
    write(ws, "projects/app/a.py", "1\n")
    landing.land(ws, "work")
    landing.sync(ws, "end", open_pr=None)
    with pytest.raises(KitError, match="no safe point"):
        undo.undo(ws, "safe/2020-01-01")
    assert (ws / "projects/app/a.py").read_text() == "1\n"
    assert (ws / "projects/app/.kit.json").exists()


def test_put_back_keeps_ignored_files_inside_an_ignored_folder(repos):
    ws, _ = repos
    write(ws, "projects/app/.kit.json", "{}\n")
    write(ws, "projects/app/data/file.txt", "committed\n")
    landing.land(ws, "one")
    _gitignore(ws, "data/")
    write(ws, "projects/app/data/file.txt", "local\n")
    landing._materialize(ws, "projects/app", "project/app")
    assert (ws / "projects/app/data/file.txt").read_text() == "local\n"


def test_put_back_when_every_tracked_file_is_ignored_here(repos):
    ws, _ = repos
    write(ws, "projects/app/build.log", "committed\n")
    landing.land(ws, "only a log")
    _gitignore(ws, "*.log")
    write(ws, "projects/app/build.log", "local\n")
    landing._materialize(ws, "projects/app", "project/app")  # no checkout left to do; no error
    assert (ws / "projects/app/build.log").read_text() == "local\n"


def test_conflict_item_follows_its_branch_when_the_title_changes(repos):
    ws, _ = repos
    landing._ask_conflict(ws, "branch:goal/g", "Two versions of app need your pick", "brief")
    landing._ask_conflict(ws, "branch:goal/g", "Two versions of app and web need your pick", "brief")
    assert _open_items(ws) == ["Two versions of app need your pick"]
    landing._resolve_conflict_item(ws, "branch:goal/g", "Two versions of app and web need your pick", "here")
    assert _open_items(ws) == []


def test_bringing_in_main_never_overwrites_a_file_git_ignores(repos, tmp_path):
    ws, origin = repos
    other = _caretaker_clone(tmp_path, origin)
    (other / "local.cfg").write_text("from GitHub\n")
    sh("git", "add", "-A", cwd=other); sh("git", "commit", "-q", "-m", "Track local.cfg", cwd=other)
    sh("git", "push", "-q", "origin", "main", cwd=other)
    write(ws, ".gitignore", "local.cfg\n")
    write(ws, "local.cfg", "mine\n")
    landing.land(ws, "Ignore local.cfg")
    report = landing.sync(ws, "start", open_pr=None)
    assert landing.UNSAVED_IN_THE_WAY in report["notes"]
    assert (ws / "local.cfg").read_text() == "mine\n"


def test_partition():
    hub, projects = landing.partition(["README.md", "projects/README.md", "projects/app/a.py", "projects/app/sub/b.py",
                                       "projects/other/c.py", "goals/g/README.md"])
    assert hub == ["README.md", "projects/README.md", "goals/g/README.md"]
    assert projects == {"app": ["projects/app/a.py", "projects/app/sub/b.py"], "other": ["projects/other/c.py"]}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
