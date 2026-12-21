"""The recovery net's other half (D80): `kit undo` puts main back to a safe
point, as a new commit on top of history. Never a force-push, never a
deletion: the old commits stay, so an undo can itself be undone.

Where the owner's token may push main (the free layer, or the enforced layer
with the owner's bypass), the restoring commit goes straight to main. Where a
rule refuses the push, the same commit goes up on an `undo/<date>` branch
with a pull request and the kit/review status; the caretaker merges it when
the checks are green.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import github, landing
from .common import GIT_ENV, KitError, git

SAFE_RE = re.compile(r"^safe/\d{4}-\d{2}-\d{2}$")


def list_points(root: Path) -> dict:
    """Safe points on origin, oldest first, plus whether main matches one."""
    out = git(root, "ls-remote", "--tags", "origin", "refs/tags/safe/*", timeout=60)
    if out.returncode != 0:
        raise KitError(f"could not read the safe points on GitHub: {out.stderr.strip()[-200:]}")
    points = []
    for line in out.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.endswith("^{}"):
            continue
        points.append({"tag": ref.removeprefix("refs/tags/"), "sha": sha})
    points.sort(key=lambda p: p["tag"])
    head = git(root, "rev-parse", "HEAD", timeout=10).stdout.strip()
    # "At" means the same content, not the same commit: an undo lands a new
    # commit whose tree is the safe point's.
    if points:
        git(root, "fetch", "-q", "origin", *[f"+refs/tags/{p['tag']}:refs/tags/{p['tag']}" for p in points], timeout=120)
    head_tree = git(root, "rev-parse", "HEAD^{tree}", timeout=10).stdout.strip()
    at = []
    for p in points:
        tree = git(root, "rev-parse", "--verify", "--quiet", f"{p['tag']}^{{tree}}", timeout=10).stdout.strip()
        if p["sha"] == head or (tree and tree == head_tree):
            at.append(p["tag"])
    return {"points": points, "main": head[:12], "main_is_at": at}


def undo(root: Path, to: str, open_pr=None) -> dict:
    if not SAFE_RE.match(to):
        raise KitError("say which safe point, like safe/2026-11-09 (kit undo list shows them)")
    branch = landing.ensure_main(root)
    if branch != "main":
        raise KitError(f"the workspace is on '{branch}', not main")
    hub, projects = landing.partition(landing.changed_paths(root))
    if hub:
        raise KitError("there are unsaved changes; run `kit land` first so nothing is lost, then undo")
    state = landing.landed_state(root)
    if projects:
        # Open project branches keep their folders different from main's; that
        # is normal. Anything unsaved in them goes to its branch first.
        unsaved = [n for n in projects if landing.working_tree_of_prefix(root, f"{landing.PROJECTS}/{n}")
                   != state.get("projects", {}).get(n, {}).get("tree")]
        if unsaved:
            landing.land(root, "Save unfinished work before the undo")
            state = landing.landed_state(root)
    keep = landing.ignored_snapshot(root, state.get("projects", {}))
    for name in sorted(state.get("projects", {})):
        landing._materialize(root, f"{landing.PROJECTS}/{name}", "HEAD", keep.get(name))
    try:
        fetch = git(root, "fetch", "-q", "origin", "main", f"+refs/tags/{to}:refs/tags/{to}", timeout=120)
        if fetch.returncode != 0:
            raise KitError(f"no safe point called {to} on GitHub ({fetch.stderr.strip()[-160:]})")
        local = git(root, "rev-parse", "main", timeout=10).stdout.strip()
        remote = git(root, "rev-parse", "origin/main", timeout=10).stdout.strip()
        if local != remote:
            raise KitError("main here differs from GitHub's copy; run `kit sync` first, then undo")
        target_tree = git(root, "rev-parse", f"{to}^{{tree}}", timeout=10, check=True).stdout.strip()
        if git(root, "rev-parse", "main^{tree}", timeout=10).stdout.strip() == target_tree:
            _reapply_branches(root, state, keep)
            return {"undone": False, "to": to, "reason": f"main already matches {to}"}
        message = f"Undo: main as it was at {to}"
        commit = git(root, "commit-tree", target_tree, "-p", local, "-m", message, env=GIT_ENV, timeout=30, check=True).stdout.strip()
    except KitError:
        _reapply_branches(root, state, keep)  # nothing changed: put the project folders back
        raise

    git(root, "update-ref", "refs/heads/main", commit, local, timeout=10, check=True)
    git(root, "reset", "-q", "--hard", "main", timeout=60, check=True)  # the tree was clean; this only refreshes it
    push = git(root, "push", "-q", "origin", "main", timeout=120)
    if push.returncode == 0:
        _reapply_branches(root, state, keep)
        return {"undone": True, "to": to, "commit": commit[:12], "via": "main",
                "previous": local[:12], "note": f"history kept; `kit undo --to <a later safe point>` reverses this"}

    # A rule refused the push (someone without the owner's bypass): go through a pull request.
    git(root, "update-ref", "refs/heads/main", local, commit, timeout=10, check=True)
    git(root, "reset", "-q", "--hard", "main", timeout=60, check=True)
    _reapply_branches(root, state, keep)
    slug = github.repo_slug(root)
    undo_branch = f"undo/{to.removeprefix('safe/')}"
    git(root, "update-ref", f"refs/heads/{undo_branch}", commit, timeout=10, check=True)
    pushed = git(root, "push", "-q", "-u", "origin", undo_branch, timeout=120)
    if pushed.returncode != 0:
        raise KitError(f"GitHub refused both main and {undo_branch}: {pushed.stderr.strip()[-200:]}")
    body = (f"Restores `main` to the safe point `{to}` as a new commit; nothing in the history is removed. "
            "Opened by `kit undo` because a rule on main refused a direct push.")
    pr = (open_pr or github.open_pr)(slug, undo_branch, message, body)
    github.post_review_status(slug, pr["sha"], "success", f"restores main to {to}; no new code to review")
    return {"undone": False, "to": to, "commit": commit[:12], "via": "pull_request", "pr": pr,
            "note": "main's rule asked for a pull request; it merges when the checks are green (the caretaker does that)"}


def _reapply_branches(root: Path, state: dict, keep: dict) -> None:
    """Put each open project branch's folder back, as sync does (D48)."""
    for name in sorted(state.get("projects", {})):
        branch = state["projects"][name]["branch"]
        if git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", timeout=10).returncode == 0:
            landing._materialize(root, f"{landing.PROJECTS}/{name}", branch, keep.get(name))
