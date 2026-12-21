"""Landing changes (D48): hub paths commit to main, project paths go to a
goal branch, and the kit decides which by what changed.

The working tree stays on main the whole time. Project commits are built
with a temporary index (read-tree, add, write-tree, commit-tree, update-ref),
so the tree on disk is never switched. Local bookkeeping about what was last
landed per project lives under .git/kit/, never in the repository.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .common import GIT_ENV, KitError, git, kit_state_dir, read_json, run, write_json

PROJECTS = "projects"
DEFAULT_MESSAGE = "Save work from a session"

# Build clutter never lands on a project branch, even where a workspace's
# .gitignore forgot it (a session committed a 3,493-file .venv, 2026-11-25).
# Every other ignored file is left out because .gitignore says so.
CLUTTER = (".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache")


def project_pathspec(prefix: str) -> list[str]:
    """The pathspec that stages `prefix`: the folder minus build clutter."""
    return [prefix, *(f":(exclude,glob){prefix}/**/{name}/**" for name in CLUTTER)]

# Token shapes gitleaks would catch; used only when gitleaks itself is absent,
# so the guard is never fully blind.
_FALLBACK_SECRETS = [
    re.compile(p) for p in (
        r"ghp_[A-Za-z0-9]{36}", r"github_pat_[A-Za-z0-9_]{60,}", r"gho_[A-Za-z0-9]{36}",
        r"sk-[A-Za-z0-9_-]{32,}", r"sk-ant-[A-Za-z0-9_-]{32,}", r"AKIA[0-9A-Z]{16}",
        r"xox[abpr]-[A-Za-z0-9-]{20,}", r"-----BEGIN (RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----",
        r"glpat-[A-Za-z0-9_-]{20}", r"AIza[0-9A-Za-z_-]{35}",
    )
]


# ---------------------------------------------------------------- status

def changed_paths(root: Path) -> list[str]:
    """Paths with any change (tracked or untracked, never ignored)."""
    out = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", timeout=30, check=True)
    paths: list[str] = []
    fields = out.stdout.split("\0")
    i = 0
    while i < len(fields):
        entry = fields[i]
        if not entry:
            i += 1
            continue
        status, path = entry[:2], entry[3:]
        if status.startswith("R") or status.startswith("C"):
            # rename: "R  new\0old"
            paths.append(path)
            i += 1
            if i < len(fields):
                paths.append(fields[i])
        else:
            paths.append(path)
        i += 1
    return sorted(set(p for p in paths if p))


def partition(paths: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    hub: list[str] = []
    projects: dict[str, list[str]] = {}
    for p in paths:
        parts = p.split("/")
        if len(parts) >= 3 and parts[0] == PROJECTS:
            projects.setdefault(parts[1], []).append(p)
        else:
            hub.append(p)
    return hub, projects


def current_branch(root: Path) -> str:
    return git(root, "rev-parse", "--abbrev-ref", "HEAD", timeout=10).stdout.strip()


def ensure_main(root: Path) -> str:
    """Cloud sandboxes clone the workspace at a commit (detached HEAD, seen
    2026-11-09). When HEAD is detached at main's commit, check main out so
    land and sync work as on the desktop. Returns the branch we're on."""
    branch = current_branch(root)
    if branch != "HEAD":
        return branch
    head = git(root, "rev-parse", "HEAD", timeout=10).stdout.strip()
    local_main = git(root, "rev-parse", "--verify", "--quiet", "refs/heads/main", timeout=10).stdout.strip()
    remote_main = git(root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", timeout=10).stdout.strip()
    if local_main == head:
        git(root, "checkout", "-q", "main", timeout=30, check=True)
        return "main"
    # A cached sandbox fetches and checks out the new commit while its local main
    # stays behind (seen 2026-11-09): moving main forward to HEAD is a fast-forward.
    behind = bool(local_main) and git(root, "merge-base", "--is-ancestor", "main", "HEAD", timeout=20).returncode == 0
    if behind or (not local_main and remote_main in (head, "")):
        git(root, "checkout", "-q", "-B", "main", "HEAD", timeout=30, check=True)
        if remote_main:
            git(root, "branch", "-q", "--set-upstream-to=origin/main", "main", timeout=10)
        return "main"
    return branch


def project_meta(root: Path, name: str) -> dict:
    return read_json(root / PROJECTS / name / ".kit.json", {})


def branch_for(root: Path, name: str) -> str:
    meta = project_meta(root, name)
    goal = meta.get("goal")
    return f"goal/{goal}" if goal else f"project/{name}"


# ---------------------------------------------------------------- secrets

def gitleaks_available() -> bool:
    return run(["gitleaks", "version"], timeout=20).returncode == 0


def read_blobs(root: Path, blobs: dict[str, str]) -> dict[str, bytes]:
    """Contents of the given blobs ({path: blob sha}), read in one `git cat-file --batch`."""
    if not blobs:
        return {}
    shas = list(dict.fromkeys(blobs.values()))
    try:
        out = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"], input="".join(f"{s}\n" for s in shas).encode(),
                             capture_output=True, timeout=120, env=GIT_ENV, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise KitError(f"could not read the files to check for secrets: {exc}") from exc
    if out.returncode != 0:
        raise KitError("could not read the files to check for secrets: git cat-file failed")
    data, pos, by_sha = out.stdout, 0, {}
    for sha in shas:
        end = data.find(b"\n", pos)
        if end < 0:
            raise KitError("could not read the files to check for secrets: git cat-file stopped early")
        header = data[pos:end].split()
        pos = end + 1
        if len(header) < 3 or header[1] != b"blob":
            continue
        size = int(header[2])
        by_sha[sha] = data[pos:pos + size]
        pos += size + 1
    return {path: by_sha[sha] for path, sha in blobs.items() if sha in by_sha}


def scan_paths(root: Path, paths: list[str], blobs: dict[str, str] | None = None) -> dict:
    """Scan for secrets: working-tree `paths`, plus `blobs` ({path: blob sha}),
    the exact content a project commit will hold (D85). Returns {ok, tool, findings}."""
    contents: dict[str, bytes] = {}
    for rel in paths:
        f = root / rel
        if f.is_file():
            try:
                contents[rel] = f.read_bytes()
            except OSError:
                continue
    contents.update(read_blobs(root, blobs or {}))
    if not contents:
        return {"ok": True, "tool": "none", "findings": []}
    if gitleaks_available():
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            # Scan a staging copy of just these files so untouched history never slows a checkpoint.
            stage = Path(tmp) / "stage"
            for rel, data in contents.items():
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            out = run(["gitleaks", "dir", str(stage), "--no-banner", "--redact", "--exit-code", "2",
                       "--report-format", "json", "--report-path", str(report)], timeout=120)
            findings = []
            if report.exists():
                try:
                    for item in json.loads(report.read_text(encoding="utf-8") or "[]"):
                        rel = str(Path(item.get("File", "")).resolve().relative_to(stage.resolve())) if item.get("File") else ""
                        findings.append({"file": rel.replace(os.sep, "/"), "rule": item.get("RuleID"),
                                         "line": item.get("StartLine")})
                except (json.JSONDecodeError, ValueError):
                    pass
            if out.returncode == 2 and not findings:
                findings.append({"file": "?", "rule": "gitleaks", "line": None})
            return {"ok": out.returncode == 0, "tool": "gitleaks", "findings": findings}
    findings = []
    for rel, data in contents.items():
        text = data.decode("utf-8", errors="ignore")
        for rx in _FALLBACK_SECRETS:
            m = rx.search(text)
            if m:
                findings.append({"file": rel, "rule": rx.pattern[:24], "line": text.count("\n", 0, m.start()) + 1})
                break
    return {"ok": not findings, "tool": "builtin", "findings": findings}


# ---------------------------------------------------------------- state

def landed_state(root: Path) -> dict:
    return read_json(kit_state_dir(root) / "landed.json", {"projects": {}})


def save_landed(root: Path, state: dict) -> None:
    write_json(kit_state_dir(root) / "landed.json", state)


# ---------------------------------------------------------------- trees

def tree_of_prefix(root: Path, revision: str, prefix: str) -> str | None:
    """Tree sha of `prefix` in `revision`, or None when absent."""
    out = git(root, "rev-parse", "--verify", "--quiet", f"{revision}:{prefix}", timeout=10)
    return out.stdout.strip() or None


def working_tree_of_prefix(root: Path, prefix: str) -> str | None:
    """Tree sha of the working tree's `prefix`, built in a temporary index."""
    folder = root / prefix
    if not folder.exists():
        return None
    with tempfile.TemporaryDirectory() as tmp:
        env = {**GIT_ENV, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(root, "add", "-A", "--", *project_pathspec(prefix), env=env, timeout=60, check=True)
        out = git(root, "write-tree", f"--prefix={prefix}/", env=env, timeout=30)
        return out.stdout.strip() or None


def _rev(root: Path, ref: str) -> str:
    return git(root, "rev-parse", "--verify", "--quiet", ref, timeout=10).stdout.strip()


def _prepare_branch(root: Path, branch: str, names: list[str]) -> dict:
    """Build the tree the branch's next commit would have, without committing
    or moving any ref: every project on the branch (two projects can share a
    goal), on top of the branch tip, else main. Returns the base commit (a
    sha, so a hub commit in between can't move it), the tree, and the blobs
    that differ from the base; land() scans exactly those blobs before
    anything is committed, and _commit_branch commits exactly that tree.

    Staging respects .gitignore (no --force) and leaves CLUTTER out, so an
    ignored .env, key file or .venv never reaches the branch (D85)."""
    prefixes = [f"{PROJECTS}/{name}" for name in names]
    local, remote = _rev(root, f"refs/heads/{branch}"), _rev(root, f"refs/remotes/origin/{branch}")
    tip = local or remote
    base, merged = tip or _rev(root, "HEAD"), False
    if tip and _already_on_main(root, tip):
        # kit pr merge squashes, so a merged branch is never main's ancestor.
        # Its content is on main, though: start the next change from main
        # (origin's copy when it is ahead, since sync lands before it pulls).
        merged = True
        origin_main = _rev(root, "refs/remotes/origin/main")
        ahead = origin_main and git(root, "merge-base", "--is-ancestor", "HEAD", origin_main, timeout=20).returncode == 0
        base = origin_main if ahead else _rev(root, "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**GIT_ENV, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(root, "read-tree", base, env=env, timeout=30, check=True)
        for prefix in prefixes:
            # Drop whatever the base has under the prefix, then add the working tree's version.
            # A file the base tracked that is now ignored (an old .venv commit) drops out too.
            # -f: the temporary index holds the base, not HEAD, so without it git refuses (index only; no file is touched).
            git(root, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", prefix, env=env, timeout=60, check=True)
            git(root, "add", "-A", "--", *project_pathspec(prefix), env=env, timeout=60, check=True)
        tree = git(root, "write-tree", env=env, timeout=30, check=True).stdout.strip()
        raw = git(root, "diff", "--cached", "--raw", "-z", "--no-renames", "--diff-filter=d", "--no-abbrev",
                  base, "--", *prefixes, env=env, timeout=60, check=True).stdout.split("\0")
    blobs: dict[str, str] = {}
    for meta, path in zip(raw[0::2], raw[1::2]):
        fields = meta.split()
        if path and len(fields) >= 4 and fields[1] != "160000":  # a nested repository is a pointer, not content
            blobs[path] = fields[3]
    return {"branch": branch, "projects": names, "local": local, "remote": remote, "merged": merged,
            "base": base, "tree": tree, "blobs": blobs}


def _move_ref(root: Path, branch: str, new: str | None, old: str | None) -> None:
    """Point (or delete, when `new` is None) refs/heads/<branch>, but only if it
    still is `old` (None: doesn't exist yet). Another session that moved the
    branch meanwhile makes this fail instead of losing its commits (D85)."""
    ref = f"refs/heads/{branch}"
    if new is None:
        out = git(root, "update-ref", "-d", ref, old or "", timeout=10)
    else:
        out = git(root, "update-ref", ref, new, old or "0" * len(new), timeout=10)
    if out.returncode != 0:
        raise KitError(f"{branch} changed while this was being saved (another session?); nothing was lost. Run it again.")


def _commit_branch(root: Path, prep: dict, message: str) -> list[dict]:
    """Commit a prepared tree onto its branch without touching the checkout,
    and only now move refs (D85): a refused scan leaves every branch as it was."""
    branch, base, tree, names = prep["branch"], prep["base"], prep["tree"], prep["projects"]
    if tree == git(root, "rev-parse", f"{base}^{{tree}}", timeout=10).stdout.strip():
        if prep["merged"]:
            if prep["local"]:
                _move_ref(root, branch, None, prep["local"])
        elif not prep["local"] and prep["remote"]:
            _move_ref(root, branch, prep["remote"], None)
        return [{"project": n, "branch": branch, "committed": False, "reason": "no change since the branch tip"} for n in names]
    commit = git(root, "commit-tree", tree, "-p", base, "-m", message, timeout=30, check=True).stdout.strip()
    _move_ref(root, branch, commit, prep["local"] or None)
    state = landed_state(root)
    for name in names:
        state["projects"][name] = {"branch": branch, "tree": tree_of_prefix(root, commit, f"{PROJECTS}/{name}"), "commit": commit}
    save_landed(root, state)
    return [{"project": n, "branch": branch, "committed": True, "commit": commit[:12]} for n in names]


# ---------------------------------------------------------------- land

def _already_on_main(root: Path, tip: str, main_ref: str | None = None) -> bool:
    """True when every project the branch changed has the same tree on main
    and the branch isn't main's ancestor: the pull request was merged (by
    squash, so the ancestor test fails) and nothing new was landed since.
    Judged for the whole branch, never one project of a shared goal."""
    main_ref = main_ref or ("origin/main" if _rev(root, "refs/remotes/origin/main") else "HEAD")
    if git(root, "merge-base", "--is-ancestor", tip, main_ref, timeout=20).returncode == 0:
        return False
    fork = git(root, "merge-base", tip, main_ref, timeout=20).stdout.strip()
    if not fork:
        return False
    touched = git(root, "diff", "--name-only", "-z", fork, tip, "--", PROJECTS, timeout=30).stdout.split("\0")
    names = {p.split("/")[1] for p in touched if p.count("/") >= 2}
    return bool(names) and all(tree_of_prefix(root, tip, f"{PROJECTS}/{n}") == tree_of_prefix(root, main_ref, f"{PROJECTS}/{n}")
                               for n in names)


def land(root: Path, message: str | None = None, allow_secrets: bool = False) -> dict:
    branch = ensure_main(root)
    if branch != "main":
        raise KitError(f"the workspace is on '{branch}', not main; landing only works from main")
    message = (message or DEFAULT_MESSAGE).strip()
    paths = changed_paths(root)
    if not paths:
        return {"landed": False, "reason": "nothing changed", "hub": [], "projects": []}
    hub, projects = partition(paths)
    by_branch: dict[str, list[str]] = {}
    for name in sorted(projects):
        by_branch.setdefault(branch_for(root, name), []).append(name)
    prepared = [_prepare_branch(root, b, names) for b, names in sorted(by_branch.items())]

    # Scan what will be committed: the hub paths, and each project branch's exact blobs.
    scan = scan_paths(root, hub, blobs={p: sha for prep in prepared for p, sha in prep["blobs"].items()})
    if not scan["ok"] and not allow_secrets:
        names = ", ".join(sorted({f["file"] for f in scan["findings"]}))
        raise KitError("a file looks like it holds a secret, so nothing was saved: "
                       f"{names}. Move the secret to 1Password (op://...) and remove it from the file.")

    result: dict = {"landed": True, "message": message, "secrets": scan, "hub": [], "projects": []}
    if any(p.startswith("docs/") and p.endswith(".md") and not p.endswith(("/log.md", "/index.md")) for p in hub):
        from . import okf
        okf.log_append(root / "docs", f"**Update** {message}")
        okf.write_indexes(root)
        hub = sorted(set(hub) | {p for p in changed_paths(root) if p.startswith("docs/")})
    if hub:
        # Project files never go to main through the real index, even if something staged one there.
        git(root, "reset", "-q", "--", f"{PROJECTS}/", timeout=60)
        git(root, "add", "-A", "--", *hub, timeout=60, check=True)
        staged = git(root, "diff", "--cached", "--quiet", timeout=30).returncode == 1
        if staged:
            git(root, "commit", "-q", "-m", message, timeout=60, check=True)
            result["hub"] = hub
            result["hub_commit"] = git(root, "rev-parse", "--short", "HEAD", timeout=10).stdout.strip()
    for prep in prepared:
        result["projects"].extend(_commit_branch(root, prep, message))
    result["projects"].sort(key=lambda r: r["project"])
    return result


# ---------------------------------------------------------------- sync

def has_origin(root: Path) -> bool:
    return git(root, "remote", "get-url", "origin", timeout=10).returncode == 0


def unpushed(root: Path, branch: str) -> int:
    remote = git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}", timeout=10)
    if remote.returncode != 0:
        return int(git(root, "rev-list", "--count", branch, timeout=20).stdout.strip() or 0)
    return int(git(root, "rev-list", "--count", f"origin/{branch}..{branch}", timeout=20).stdout.strip() or 0)


Ignored = tuple[set[str], tuple[str, ...]]


def ignored(root: Path, prefix: str) -> Ignored:
    """Ignored files and folders under `prefix` (as git sees them now), as a
    set of file paths and a tuple of folder prefixes ending in '/'."""
    out = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory",
              "--", prefix, timeout=60, check=True)  # an empty answer would mean "delete them all"
    entries = [e for e in out.stdout.split("\0") if e]
    return {e for e in entries if not e.endswith("/")}, tuple(e for e in entries if e.endswith("/"))


def ignored_snapshot(root: Path, names) -> dict[str, Ignored]:
    """What each project folder ignores, taken once before any folder is put
    back to another version: putting a folder back to main's can remove the
    project's own .gitignore, and with it the rule that kept a file (D85)."""
    return {name: ignored(root, f"{PROJECTS}/{name}") for name in names}


def _materialize(root: Path, prefix: str, revision: str | None, keep: Ignored | None = None) -> None:
    """Make the working tree's `prefix` equal to `revision`'s (or empty).
    Files git ignores (.venv, node_modules, a local .env) are never in a
    branch, so they stay where they are instead of being deleted (D85).
    `keep` is the ignored set from before the first put-back of this run."""
    folder = root / prefix
    wanted: set[str] = set()
    if revision and tree_of_prefix(root, revision, prefix):
        out = git(root, "ls-tree", "-r", "--name-only", revision, "--", prefix, timeout=30, check=True)
        wanted = {line for line in out.stdout.splitlines() if line}
    if _is_link(folder) or (folder / ".git").exists():
        # A linked folder points outside the workspace, and a folder that is its own
        # repository holds history git here can't see: never delete anything in either.
        return
    protect: list[str] = []
    if folder.exists():
        ignored_files, ignored_dirs = keep if keep is not None else ignored(root, prefix)
        # An ignored local file the revision also tracks keeps the local copy, even
        # deep inside an ignored folder the walk below never enters.
        protect = sorted(w for w in wanted if (w in ignored_files or w.startswith(ignored_dirs)) and (root / w).exists())
        dirs: list[Path] = []
        for here, subdirs, files in os.walk(folder):
            rel_here = str(Path(here).relative_to(root)).replace(os.sep, "/")
            subdirs[:] = [d for d in subdirs if d not in CLUTTER and f"{rel_here}/{d}/" not in ignored_dirs
                          and not _is_link(Path(here) / d) and not (Path(here) / d / ".git").exists()]
            dirs.extend(Path(here) / d for d in subdirs)
            for f in files:
                rel = f"{rel_here}/{f}"
                if rel not in wanted and f != ".git" and rel not in ignored_files and not rel.startswith(ignored_dirs):
                    (Path(here) / f).unlink()
        for d in sorted(dirs, key=lambda d: len(d.parts), reverse=True):
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    if wanted - set(protect):
        specs = [prefix, *(f":(exclude,literal){r}" for r in protect)]
        out = run(["git", "-C", str(root), "checkout", revision, "--pathspec-from-file=-", "--pathspec-file-nul"],
                  input_text="\0".join(specs), timeout=60)
        if out.returncode != 0:
            raise KitError(f"could not put {prefix} back: {(out.stderr or out.stdout).strip()[-200:]}")
    # Reflect the result in the index so `git status` matches the tree on disk.
    git(root, "reset", "-q", "--", prefix, timeout=30)


def _is_link(path: Path) -> bool:
    """A symlink, or a Windows directory junction."""
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


PREFER = {"here": "ours", "github": "theirs"}


def _merge_tree(root: Path, local: str, remote: str, prefer: str | None) -> str | None:
    """The tree that joins two commits, or None on a conflict. `prefer` ("here"
    or "github") settles conflicting lines in favor of that side and keeps
    every change that doesn't conflict from both. A conflict `-X` can't settle
    (one side deleted a file the other changed, a rename on both sides) takes
    that whole path, present or absent, from the preferred side."""
    extra = ["-X", PREFER[prefer]] if prefer else []
    out = git(root, "merge-tree", "--write-tree", "-z", "--name-only", *extra, local, remote, timeout=60)
    fields = out.stdout.split("\0")
    if out.returncode == 0 and fields[0].strip():
        return fields[0].strip()
    if not prefer or out.returncode != 1 or not fields[0].strip():
        return None
    conflicted: list[str] = []
    for f in fields[1:]:
        if not f:
            break
        conflicted.append(f)
    side = local if prefer == "here" else remote
    with tempfile.TemporaryDirectory() as tmp:
        env = {**GIT_ENV, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        if git(root, "read-tree", fields[0].strip(), env=env, timeout=30).returncode != 0:
            return None
        for path in dict.fromkeys(conflicted):
            entry = git(root, "ls-tree", "-z", side, "--", path, timeout=10).stdout.split("\0")[0]
            if entry:
                mode, kind, sha = entry.split("\t", 1)[0].split()
                if kind != "blob":
                    return None
                step = git(root, "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}", env=env, timeout=10)
            else:
                step = git(root, "update-index", "--force-remove", "--", path, env=env, timeout=10)
            if step.returncode != 0:
                return None
        out = git(root, "write-tree", env=env, timeout=30)
    return out.stdout.strip() if out.returncode == 0 else None


def _is_conflict(item: dict, ref: str, title: str) -> bool:
    """An open conflict item for `ref` (a branch, or "main"); items from before
    refs were stored match by title."""
    return item.get("kind") == "conflict" and (item.get("ref") == ref if "ref" in item else item.get("title") == title)


def _ask_conflict(root: Path, ref: str, title: str, brief: str) -> None:
    from . import needs_you
    try:
        if not any(_is_conflict(i, ref, title) for i in needs_you.load(root)["open"]):
            needs_you.add(root, title, brief, source="kit sync", kind="conflict", ref=ref)
    except KitError:
        pass


def _resolve_conflict_item(root: Path, ref: str, title: str, prefer: str) -> None:
    from . import needs_you
    side = "this computer's" if prefer == "here" else "GitHub's"
    try:
        for item in needs_you.load(root)["open"]:
            if _is_conflict(item, ref, title):
                needs_you.resolve(root, item["id"], f"Kept {side} version where the two disagreed; everything else from both.")
    except KitError:
        pass


def _reconcile(root: Path, names: list[str], branch: str, local_sha: str, remote_sha: str, prefer: str | None = None) -> str:
    """Both this computer and the caretaker added commits to the branch. Merge
    them without touching the checkout (git merge-tree, git 2.38+). A real
    conflict becomes a NEEDS-YOU item in plain words (D69); `kit sync --prefer`
    settles it once the user has picked (D85). One merge, one item, per
    branch: projects that share a goal branch are settled together."""
    name = " and ".join(names)
    title = f"Two versions of {name} need your pick"
    tree = _merge_tree(root, local_sha, remote_sha, prefer)
    if tree:
        commit = git(root, "commit-tree", tree, "-p", local_sha, "-p", remote_sha,
                     "-m", f"Bring together this computer's and the caretaker's work on {name}", timeout=30, check=True).stdout.strip()
        git(root, "update-ref", f"refs/heads/{branch}", commit, timeout=10, check=True)
        if prefer:
            _resolve_conflict_item(root, f"branch:{branch}", title, prefer)
        return f"brought together two versions of {name}"
    from . import needs_you
    brief = (f"**What I'm deciding.** Your work on {name} and the caretaker's fix changed the same lines, and I can't tell which "
             f"version you want.\n\n**Your options.**\n- Keep your version\n- Keep the caretaker's version\n- Look at both together with me\n\n"
             f"**What each costs you.**\n- Your version: the caretaker's fix is redone later\n- The caretaker's: your last edit to those lines is redone\n"
             f"- Both: ten minutes with me\n\n**What I recommend, and why.** Look at both together; it's usually one or two lines.\n\n"
             f"**What you'd have to do.** Say which, and I'll do the rest.\n\n"
             f"(For Claude: run `kit land` first, then `kit sync --on projects/{names[0]} --prefer here` for your version or "
             f"`kit sync --on projects/{names[0]} --prefer github` for the caretaker's; to combine them, edit the file here first.)")
    _ask_conflict(root, f"branch:{branch}", title, brief)
    return f"conflict in {name}: both this computer and the caretaker changed it; asked in NEEDS-YOU"


MAIN_CONFLICT = "Your workspace on main and on GitHub need your pick"
UNSAVED_IN_THE_WAY = ("main on GitHub has new changes, but files here that aren't saved (or that git ignores) "
                      "are in the way; left as is so nothing is overwritten")


def _catch_up_main(root: Path, prefer: str | None = None) -> str:
    """Bring origin/main into main. A fast-forward when only GitHub moved.
    When both moved (this computer landed hub files while GitHub merged a
    Dependabot pull request, seen 2026-11-23), join the two with a merge
    commit built off to the side (git merge-tree, as _reconcile does), then
    fast-forward the checkout to it; main is never rewritten, so the push
    that follows is a plain fast-forward on GitHub too (D85). A real conflict
    leaves main as it is and asks in NEEDS-YOU; `kit sync --prefer` settles it."""
    if not git(root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", timeout=10).stdout.strip():
        return ""
    if git(root, "merge", "--ff-only", "--quiet", "--no-overwrite-ignore", "origin/main", timeout=60).returncode == 0:
        return ""
    local = git(root, "rev-parse", "HEAD", timeout=10).stdout.strip()
    remote = git(root, "rev-parse", "origin/main", timeout=10).stdout.strip()
    if git(root, "merge-base", "--is-ancestor", local, remote, timeout=20).returncode == 0:
        # Only GitHub moved, but the fast-forward was refused: a file changed on
        # this computer and not yet saved is in the way.
        return UNSAVED_IN_THE_WAY
    tree = _merge_tree(root, local, remote, prefer)
    if tree:
        commit = git(root, "commit-tree", tree, "-p", local, "-p", remote,
                     "-m", "Bring in the changes made on GitHub", timeout=30, check=True).stdout.strip()
        if git(root, "merge", "--ff-only", "--quiet", "--no-overwrite-ignore", commit, timeout=60).returncode == 0:
            if prefer:
                _resolve_conflict_item(root, "main", MAIN_CONFLICT, prefer)
            return "brought in the changes made to main on GitHub"
        return UNSAVED_IN_THE_WAY
    from . import needs_you
    brief = ("**What I'm deciding.** A file in your workspace was changed both on this computer and on GitHub "
             "(often by an automatic update), and the two changes touch the same lines. Until they're brought "
             "together, your work here isn't backed up to GitHub.\n\n"
             "**Your options.**\n- Keep this computer's version\n- Keep GitHub's version\n- Look at both together with me\n\n"
             "**What each costs you.**\n- This computer's: GitHub's change is redone later\n"
             "- GitHub's: your last edit to those lines is redone\n- Both: ten minutes with me\n\n"
             "**What I recommend, and why.** Look at both together; it's usually one or two lines.\n\n"
             "**What you'd have to do.** Say which, and I'll do the rest.\n\n"
             "(For Claude: run `kit land` first, then `kit sync --on main --prefer here` for this computer's version or "
             "`kit sync --on main --prefer github` for GitHub's; to combine them, edit the file here first.)")
    _ask_conflict(root, "main", MAIN_CONFLICT, brief)
    return "conflict on main: this computer and GitHub changed the same lines; asked in NEEDS-YOU"


def sync(root: Path, at: str = "start", open_pr=None, prefer: str | None = None, on: str | None = None) -> dict:
    """Reconcile project branches, pull main, push everything.

    `prefer` ("here" or "github") is the user's pick for the one conflict
    named by `on` ("main", or a project as "projects/<name>" or "<name>")
    that sync asked about in NEEDS-YOU. Every other conflict is left as is
    and asked about (D85).

    `open_pr(root, branch, project)` is called for a pushed branch with no PR;
    it comes from the pr module so this one stays free of GitHub calls.
    """
    if (prefer is None) != (on is None):
        raise KitError("--prefer and --on go together: say which side to keep, and for main or which project")
    report: dict = {"at": at, "notes": [], "pushed": [], "prs": []}
    if ensure_main(root) != "main":
        report["notes"].append("not on main; sync skipped")
        return report
    state = landed_state(root)
    on_main, on_project = False, None
    if on:
        if on.startswith(f"{PROJECTS}/"):
            on_project = on.split("/", 1)[1].strip("/")
        elif on == "main":
            on_main = True  # always the workspace's main; a project called main is projects/main
        else:
            on_project = on
        if on_project is not None and on_project not in state.get("projects", {}):
            raise KitError(f"no open project branch for '{on_project}'; --on takes main or a project with work in progress")

    online = has_origin(root)
    if online:
        fetch = git(root, "fetch", "--prune", "--quiet", "origin", timeout=90)
        if fetch.returncode != 0:
            report["notes"].append("could not reach GitHub; working offline")
            online = False

    # 1. Unsaved project edits from a session that ended badly: land them first
    #    (after the fetch, so a squash-merged branch is recognized as landed).
    for name in sorted(state.get("projects", {})):
        prefix = f"{PROJECTS}/{name}"
        working = working_tree_of_prefix(root, prefix)
        if working and working != state["projects"][name].get("tree"):
            report["notes"].append(f"saved unfinished work in {name}")
            land(root, "Save unfinished work from an earlier session")
            state = landed_state(root)

    # 2. Put each project folder back to main's version so main can move.
    keep = ignored_snapshot(root, state.get("projects", {}))
    for name in sorted(state.get("projects", {})):
        _materialize(root, f"{PROJECTS}/{name}", "HEAD", keep.get(name))

    # 3. Bring main up to date.
    if online:
        note = _catch_up_main(root, prefer if on_main else None)
        if note:
            report["notes"].append(note)

    # 4. Per branch (projects can share a goal branch): reconcile with GitHub's
    #    copy once, drop it when merged, else put its folders back.
    by_branch: dict[str, list[str]] = {}
    for name in sorted(state.get("projects", {})):
        by_branch.setdefault(state["projects"][name]["branch"], []).append(name)
    waiting: set[str] = set()
    for branch, names in sorted(by_branch.items()):
        conflict = False
        if online:
            remote_sha = _rev(root, f"refs/remotes/origin/{branch}")
            if remote_sha:
                local_sha = _rev(root, f"refs/heads/{branch}")
                if local_sha and local_sha != remote_sha:
                    behind = git(root, "merge-base", "--is-ancestor", local_sha, remote_sha, timeout=20).returncode == 0
                    ahead = git(root, "merge-base", "--is-ancestor", remote_sha, local_sha, timeout=20).returncode == 0
                    if behind:
                        git(root, "update-ref", f"refs/heads/{branch}", remote_sha, timeout=10)
                    elif not ahead:
                        outcome = _reconcile(root, names, branch, local_sha, remote_sha,
                                             prefer if on_project in names else None)
                        report["notes"].append(outcome)
                        if outcome.startswith("conflict"):
                            report.setdefault("conflicts", []).extend(names)
                            waiting.add(branch)
                            conflict = True
                elif not local_sha:
                    git(root, "update-ref", f"refs/heads/{branch}", remote_sha, timeout=10)
        if not conflict:
            tip = _rev(root, f"refs/heads/{branch}")
            merged = not tip or git(root, "merge-base", "--is-ancestor", tip, "HEAD", timeout=20).returncode == 0 \
                or _already_on_main(root, tip, "HEAD")
            if merged:
                for name in names:
                    report["notes"].append(f"{name} landed on main")
                    del state["projects"][name]
                if tip:
                    git(root, "branch", "-D", "-q", branch, timeout=20)
                continue
        # A branch waiting on the user's pick keeps this computer's version in the folder.
        for name in names:
            prefix = f"{PROJECTS}/{name}"
            _materialize(root, prefix, branch, keep.get(name))
            state["projects"][name]["tree"] = tree_of_prefix(root, branch, prefix)
            state["projects"][name]["commit"] = _rev(root, f"refs/heads/{branch}")
    save_landed(root, state)

    # 5. Push.
    if online:
        if unpushed(root, "main") > 0:
            push = git(root, "push", "--quiet", "origin", "main", timeout=90)
            report["pushed"].append({"branch": "main", "ok": push.returncode == 0,
                                     "error": (push.stderr.strip().splitlines() or [""])[-1] if push.returncode else ""})
        for name, info in sorted(state.get("projects", {}).items()):
            branch = info["branch"]
            if branch in waiting:
                continue  # GitHub's copy differs; it waits for the user's pick (NEEDS-YOU)
            if unpushed(root, branch) > 0 and not any(r["branch"] == branch for r in report["pushed"]):
                push = git(root, "push", "--quiet", "-u", "origin", branch, timeout=90)
                report["pushed"].append({"branch": branch, "ok": push.returncode == 0,
                                         "error": (push.stderr.strip().splitlines() or [""])[-1] if push.returncode else ""})
            if open_pr is not None:
                try:
                    pr = open_pr(root, branch, name)
                    if pr:
                        report["prs"].append(pr)
                except KitError as exc:
                    report["notes"].append(f"could not open the pull request for {name}: {exc}")
    else:
        report["notes"].append("no GitHub copy reachable; nothing pushed")
    return report
