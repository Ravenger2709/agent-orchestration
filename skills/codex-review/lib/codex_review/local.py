"""Reviews outside git: a plain folder becomes a throwaway repository with a before and an after commit.

"Before" is what Claude Code's file checkpoints kept of each file ahead of the session's first edit
(~/.claude/file-history/<session>/<backup>); a file the session created, or one it never checkpointed,
counts as new. The copy is the whole folder when it is small enough, otherwise just the reviewed files.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .common import CLAUDE_HOME, HOME, ReviewError, git
from .scope import SNAPSHOT_IDENTITY, Repo, Scope, split_z
from .transcript import Session

# Heavy or generated folders never copied; the tooling among them is linked so the copy can still run.
SKIPPED = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    ".cache",
    ".DS_Store",
}
LINKED = ("node_modules", ".venv", "venv")
COPY_MAX_FILES = 20_000
COPY_MAX_BYTES = 300 * 1024 * 1024


def inside_git(path: Path) -> bool:
    return bool(git(str(path), "rev-parse", "--show-toplevel", check=False).strip())


def skipped(directory: str, name: str) -> bool:
    """Heavy folders, and codex-review's own data: a review of ~/.claude must not copy its own copies."""
    return name in SKIPPED or os.path.join(directory, name) == str(HOME)


def small_enough(root: Path) -> bool:
    """Whether the folder fits a full copy, walking no further than the limits."""
    files = size = 0
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not skipped(current, d)]
        for name in names:
            files += 1
            try:
                size += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                continue
            if files > COPY_MAX_FILES or size > COPY_MAX_BYTES:
                return False
    return True


def originals(session: Session) -> dict[str, Path | None]:
    """Absolute path → its content before the session's first edit; None for a file the session created."""
    if session.path is None:
        return {}
    backups = CLAUDE_HOME / "file-history" / session.path.stem
    return {str(Path(path).resolve()): (backups / name if name else None) for path, name in session.originals.items()}


def session_files(root: Path, session: Session) -> list[str]:
    found = []
    for path in session.written:
        try:
            found.append(str(Path(path).resolve().relative_to(root)))
        except ValueError:
            continue
    return sorted(set(found))


def commit(dest: Path, message: str, paths: list[str]) -> str:
    git(str(dest), "add", "-A", env=SNAPSHOT_IDENTITY)
    if paths:  # a reviewed file the folder's own .gitignore names still belongs to the review
        present = [p for p in paths if (dest / p).exists()]
        if present:
            git(str(dest), "add", "-A", "-f", "--", *present, env=SNAPSHOT_IDENTITY)
    # A user's commit.gpgsign would sign these throwaway commits, and fail them where no signer is at hand.
    git(str(dest), "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "--no-verify", "-m", message, env=SNAPSHOT_IDENTITY)
    return git(str(dest), "rev-parse", "HEAD").strip()


def place(dest: Path, rel: str, source: Path | None, mode_of: Path) -> None:
    """Puts `source` (None: nothing) at `rel` in the copy, with the file mode the original has now."""
    target = dest / rel
    # A path through a linked tooling folder would write into the user's own files.
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    if not parent.resolve().is_relative_to(dest.resolve()):
        raise ReviewError(f"{rel} лежит за ссылкой из копии наружу: такой файл в ревью не подготовить", 1)
    if source is None:
        if target.exists() or target.is_symlink():
            target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():  # copying onto a link would write wherever it points
        target.unlink()
    shutil.copyfile(source, target)
    if mode_of.exists():
        shutil.copymode(mode_of, target)


def copy_folder(root: Path, dest: Path, paths: list[str]) -> None:
    """The folder without heavy and generated folders; tooling folders anywhere come back as links to the
    original, except one holding a reviewed file, which would otherwise be written through."""
    tooling: list[Path] = []

    def ignore(directory: str, names: list[str]) -> list[str]:
        dropped = [n for n in names if skipped(directory, n)]
        tooling.extend(Path(directory, n) for n in dropped if n in LINKED)
        return dropped

    shutil.copytree(root, dest, dirs_exist_ok=True, symlinks=True, ignore=ignore)
    reviewed = [root / p for p in paths]
    for source in tooling:
        if any(path.is_relative_to(source) for path in reviewed):
            continue
        link = dest / source.relative_to(root)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(source)


def prepare(root: Path, files: list[str] | None, session: Session, dest: Path) -> tuple[Repo, Scope, str]:
    """Builds the throwaway repository at `dest` and returns it with the scope and a note on what the copy holds."""
    root = root.resolve()
    paths = sorted(set(files)) if files is not None else session_files(root, session)
    if not paths:
        raise ReviewError(f"{root} не в git, и в этой сессии файлы в ней не правились: укажи --files", 2)
    befores = originals(session)
    # A checkpoint Claude Code has already cleaned up hides the version before: such a file reads as new.
    lost = [p for p in paths if (backup := befores.get(str(root / p))) is not None and not backup.exists()]
    notes = []
    dest.mkdir(parents=True)
    if small_enough(root):
        copy_folder(root, dest, paths)
    else:
        notes.append(f"Исключение: папка большая, поэтому в копии только проверяемые файлы; остальное читай в `{root}`, ничего там не меняя.")
    if not befores:
        notes.append(
            "Версии файлов до правок не сохранены (в этой сессии нет чекпойнтов): файлы показаны целиком как новые, удалённые строки в диффе не видны."
        )
    elif lost:
        notes.append(f"Версия до правок не сохранилась для {', '.join(lost)}: они показаны целиком как новые.")
    git(str(dest), "init", "-q")
    for rel in paths:
        before = befores.get(str(root / rel))
        place(dest, rel, before if before is not None and before.exists() else None, root / rel)
    base = commit(dest, "до правок сессии", paths)
    for rel in paths:
        current = root / rel
        place(dest, rel, current if current.exists() else None, current)
    target = commit(dest, "правки сессии", paths)
    changed = split_z(git(str(dest), "diff", "--name-only", "-z", "--no-renames", base, target, "--", *paths))
    repo = Repo(str(dest), str(dest / ".git"), str(root))
    return repo, Scope(base, "до правок сессии", target, changed, "local"), " ".join(notes)
