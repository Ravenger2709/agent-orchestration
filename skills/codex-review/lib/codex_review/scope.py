"""What a review covers: a base commit, the paths and an immutable snapshot of them."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .common import GitError, ReviewError, git, git_ok

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SNAPSHOT_IDENTITY = {
    "GIT_AUTHOR_NAME": "codex-review",
    "GIT_AUTHOR_EMAIL": "codex-review@localhost",
    "GIT_COMMITTER_NAME": "codex-review",
    "GIT_COMMITTER_EMAIL": "codex-review@localhost",
}
# An untracked file bigger than this stays out of the snapshot: a stray video or dump would only bloat .git.
UNTRACKED_MAX_BYTES = 5 * 1024 * 1024


@dataclass
class Repo:
    root: str  # this worktree's top level
    git_dir: str  # this worktree's own git dir, where its review index lives
    main_root: str  # the main checkout, which settings are keyed by


@dataclass
class Scope:
    base: str
    base_label: str
    target: str  # a commit: a snapshot of the working tree, or the pushed commit itself
    paths: list[str]
    mode: str  # "worktree" | "commits" | "picked"
    # Commits reviewed one by one rather than as base..target, newest first.
    picked: list[str] = field(default_factory=list)


def open_repo(cwd: str) -> Repo:
    try:
        root = git(cwd, "rev-parse", "--show-toplevel").strip()
    except GitError:
        raise ReviewError(f"{cwd}: не git-репозиторий", 2) from None
    git_dir = git(root, "rev-parse", "--absolute-git-dir").strip()
    common = Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    main_root = str(common.parent if common.name == ".git" else common)
    return Repo(root, git_dir, main_root)


def has_head(repo: Repo) -> bool:
    return git_ok(repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")


def resolve_base(repo: Repo, branch: str | None = None) -> tuple[str, str]:
    """The commit the change grows from: the merge base with the branch it will land on."""
    if not has_head(repo):
        return EMPTY_TREE, "пустой репозиторий"
    candidates = [f"origin/{branch}", branch] if branch else []
    if not branch:
        upstream = git(repo.root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False).strip()
        # A linked worktree's branch has no upstream; its work lands where the main checkout stands (debug, say),
        # and origin/HEAD (main) would sweep other sessions' commits into the review.
        landing = git(repo.main_root, "branch", "--show-current", check=False).strip()
        origin_head = git(repo.root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False)
        candidates += [upstream, f"origin/{landing}" if landing else "", origin_head.strip(), "origin/main", "origin/master"]
    for ref in filter(None, candidates):
        if git_ok(repo.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"):
            base = git(repo.root, "merge-base", "HEAD", ref, check=False).strip()
            if base:
                return base, ref
    return git(repo.root, "rev-parse", "HEAD").strip(), "HEAD"


def split_z(out: str) -> list[str]:
    return [p for p in out.split("\0") if p]


def changed_paths(repo: Repo, base: str) -> list[str]:
    """Tracked paths whose working-tree content differs from base, committed or not."""
    return split_z(git(repo.root, "diff", "--name-only", "-z", "--no-renames", base))


def untracked_paths(repo: Repo) -> set[str]:
    return set(split_z(git(repo.root, "ls-files", "--others", "--exclude-standard", "-z")))


def head_paths(repo: Repo, paths: list[str]) -> set[str]:
    if not paths or not has_head(repo):
        return set()
    return set(split_z(git(repo.root, "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", *paths)))


def relative(repo: Repo, path: str, cwd: str | None = None) -> str | None:
    """A repository-relative spelling of `path`, None when it lies outside the worktree."""
    absolute = Path(path) if os.path.isabs(path) else Path(cwd or repo.root) / path
    try:
        return str(absolute.resolve().relative_to(Path(repo.root).resolve()))
    except ValueError:
        return None


def dirty_paths(repo: Repo) -> set[str]:
    """Whatever makes the working tree differ from HEAD: tracked changes, assume-unchanged files that `git diff`
    would hide, and untracked files outside .gitignore except nested repositories and files too big to be code."""
    tracked = set(changed_paths(repo, "HEAD") if has_head(repo) else split_z(git(repo.root, "ls-files", "-z")))
    # `ls-files -v` tags an assume-unchanged entry in lower case; "s" is skip-worktree too, absent from disk by design.
    tracked |= {entry[2:] for entry in split_z(git(repo.root, "ls-files", "-v", "-z")) if entry[0].islower() and entry[0] != "s"}
    untracked = set()
    for path in untracked_paths(repo):
        try:
            if not path.endswith("/") and os.lstat(os.path.join(repo.root, path)).st_size <= UNTRACKED_MAX_BYTES:
                untracked.add(path)
        except OSError:
            continue
    return tracked | untracked


def snapshot(repo: Repo, paths: list[str]) -> str:
    """A commit of the whole working tree as it is on disk now (HEAD plus dirty_paths), with `paths` in it even
    where .gitignore names them: the reviewer gets the full code, not just the reviewed files. The index and the
    files stay untouched."""
    with tempfile.TemporaryDirectory(prefix="codex-review-") as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index"), **SNAPSHOT_IDENTITY}
        parents: list[str] = []
        if has_head(repo):
            git(repo.root, "read-tree", "HEAD", env=env)
            parents = ["-p", "HEAD"]
        wanted = dirty_paths(repo) | set(paths)
        # A pathspec matching nothing fails `git add`: a path gone from disk that HEAD never had.
        gone = [p for p in wanted if not os.path.lexists(os.path.join(repo.root, p))]
        present = sorted((wanted - set(gone)) | head_paths(repo, gone))
        for start in range(0, len(present), 500):
            # Literal: a file named `:x` or `a*.py` is a name, not pathspec magic or a glob over ignored files.
            git(repo.root, "--literal-pathspecs", "add", "-A", "-f", "--", *present[start : start + 500], env=env)
        tree = git(repo.root, "write-tree", env=env).strip()
    return git(repo.root, "commit-tree", "--no-gpg-sign", tree, *parents, "-m", "codex-review snapshot", env=SNAPSHOT_IDENTITY).strip()


def worktree_scope(
    repo: Repo,
    paths: list[str] | None = None,
    branch: str | None = None,
    session_files: set[str] | None = None,
    base: str | None = None,
) -> Scope:
    """The working tree against the base. The paths under review are the given ones (None: every tracked change
    plus files this session wrote, or all small untracked files inside a linked worktree when called standalone),
    together with whatever local commits past the base touched; the snapshot holds the whole working tree regardless."""
    if base:
        base_sha, label = git(repo.root, "rev-parse", "--verify", f"{base}^{{commit}}").strip(), base
    else:
        base_sha, label = resolve_base(repo, branch)
    if paths is not None:
        chosen = set(paths)
    else:
        if repo.root != repo.main_root or not session_files:
            extra_untracked = {
                path
                for path in untracked_paths(repo)
                if not path.endswith("/")
                and os.path.lexists(os.path.join(repo.root, path))
                and os.lstat(os.path.join(repo.root, path)).st_size <= UNTRACKED_MAX_BYTES
            }
        else:
            extra_untracked = untracked_paths(repo) & session_files
        chosen = set(changed_paths(repo, base_sha)) | extra_untracked
    ordered = sorted(chosen)
    target = snapshot(repo, ordered) if ordered else base_sha
    return Scope(base_sha, label, target, ordered, "worktree")


def commits_scope(repo: Repo, ref: str) -> Scope | None:
    """The commits of `ref` that no remote-tracking branch has yet, None when there are none."""
    target = git(repo.root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False).strip()
    if not target:
        return None
    fresh = git(repo.root, "rev-list", "--topo-order", target, "--not", "--remotes").split()
    if not fresh:
        return None
    base = git(repo.root, "rev-parse", "--verify", "--quiet", f"{fresh[-1]}^", check=False).strip() or EMPTY_TREE
    paths = split_z(git(repo.root, "diff", "--name-only", "-z", "--no-renames", base, target))
    return Scope(base, f"{len(fresh)} неотправленных коммитов", target, sorted(paths), "commits")


def parent_of(repo: Repo, sha: str) -> str:
    return git(repo.root, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False).strip() or EMPTY_TREE


def commit_paths(repo: Repo, sha: str) -> list[str]:
    return split_z(git(repo.root, "diff", "--name-only", "-z", "--no-renames", parent_of(repo, sha), sha))


def picked_scope(repo: Repo, revisions: list[str]) -> Scope:
    """Separate commits, possibly far apart: each is read as its own diff, the code as of the newest."""
    shas = []
    for revision in revisions:
        sha = git(repo.root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}", check=False).strip()
        if not sha:
            raise ReviewError(f"нет коммита {revision}", 2)
        shas.append(sha)
    ordered = git(repo.root, "rev-list", "--no-walk=sorted", *shas).split()
    paths = sorted({path for sha in ordered for path in commit_paths(repo, sha)})
    return Scope(parent_of(repo, ordered[-1]), f"{len(ordered)} выбранных коммитов", ordered[0], paths, "picked", ordered)


def diff(repo: Repo, a: str, b: str, paths: list[str], *options: str) -> str:
    if not paths:
        return ""
    return git(repo.root, "diff", "--no-color", "--no-ext-diff", *options, a, b, "--", *(f":(literal){p}" for p in paths))
