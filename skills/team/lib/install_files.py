"""Track files in the installer's private package store."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path


PACKAGE = ("skills", "rules", "LICENSE")
MANIFEST = ".installed-files"
# Before the fork there was only an installation marker. The original Git
# trees let a full checkout recognize files from those packages on upgrade.
UPSTREAM_INSTALLS = (
    "09a9ab7c4c54e26f83ec1a4f157d014dfd8d0ecc",
    "ba14bead8116c4f23ca424e87731a4e21d448efd",
    "c6643febc2737edf813a4278508dbb245d98f699",
)


def signature(path: Path) -> str:
    info = path.lstat()
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        return f"link:{os.readlink(path)}"
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        blob = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(64 * 1024), b""):
                blob.update(block)
        return f"file:{blob.hexdigest()}:{int(bool(mode & stat.S_IXUSR))}"
    return "special"


def package_files(root: Path) -> dict[str, str]:
    files = {}
    pending = [root / name for name in PACKAGE]
    while pending:
        path = pending.pop()
        if not path.exists() and not path.is_symlink():
            continue
        if path.name in {"__pycache__", ".pytest_cache", ".ruff_cache", ".DS_Store"} or path.name.endswith(
            (".pyc", ".pyo", ".pyd", ".egg-info")
        ):
            continue
        key = path.relative_to(root).as_posix()
        files[key] = signature(path)
        if files[key] == "directory":
            pending.extend(path.iterdir())
    return files


def previous_files(store: Path, source: Path, installed: dict[str, str]) -> dict[str, set[str]]:
    manifest = store / MANIFEST
    if manifest.is_file():
        return {key: {value} for key, value in json.loads(manifest.read_text()).items()}

    previous: dict[str, set[str]] = {}
    for rev in UPSTREAM_INSTALLS:
        tree = subprocess.run(
            ["git", "-C", str(source), "ls-tree", "-r", "-t", "-z", rev, "--", *PACKAGE],
            capture_output=True, check=False,
        )
        if tree.returncode:
            continue
        for entry in tree.stdout.split(b"\0"):
            if not entry:
                continue
            data, filename = entry.split(b"\t", 1)
            mode, kind, object_id = data.decode().split()
            if kind == "tree":
                value = "directory"
            elif mode in {"100644", "100755"}:
                value = f"file:{object_id}:{int(mode == '100755')}"
            else:
                continue
            previous.setdefault(os.fsdecode(filename), set()).add(value)
    for key in PACKAGE:
        value = installed.get(key, "")
        target = Path(value.removeprefix("link:"))
        if value.startswith("link:") and target.is_absolute() and target.name == key:
            previous.setdefault(key, set()).add(value)
    return previous


def owned_bytecode(directory: Path, previous: dict[str, set[str]], store: Path) -> list[Path]:
    cache = directory / "__pycache__"
    if not cache.is_dir() or cache.is_symlink():
        return []
    relative = directory.relative_to(store)
    return [
        path for path in cache.iterdir()
        if path.is_file() and not path.is_symlink() and path.suffix == ".pyc"
        and (relative / (path.name.partition(".")[0] + ".py")).as_posix() in previous
    ]


def main() -> int:
    operation, store_path, source_path = sys.argv[1:]
    store = Path(store_path)
    installed = package_files(store)
    if operation == "record":
        (store / MANIFEST).write_text(json.dumps(installed, sort_keys=True) + "\n")
        return 0

    previous = previous_files(store, Path(source_path), installed)
    unowned = [key for key, value in installed.items() if value not in previous.get(key, set())]
    if operation == "verify":
        for key in sorted(unowned):
            print(f"Preserved local entry: {store / key}", file=sys.stderr)
        if unowned:
            print("Package store has local files or edits. Use a new AGENT_ORCHESTRATION_HOME to install separately.", file=sys.stderr)
            return 2
        return 0

    for key, value in sorted(installed.items(), reverse=True):
        path = store / key
        if value not in previous.get(key, set()):
            print(f"  Preserved local entry: {path}")
            continue
        if value == "directory":
            bytecode = owned_bytecode(path, previous, store)
            for entry in bytecode:
                print(f"  Remove: {entry}")
                if operation == "uninstall":
                    entry.unlink()
            if operation == "uninstall":
                if bytecode and not any(bytecode[0].parent.iterdir()):
                    bytecode[0].parent.rmdir()
                if not any(path.iterdir()):
                    path.rmdir()
        else:
            print(f"  Remove: {path}")
            if operation == "uninstall":
                path.unlink()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, TypeError) as exc:
        print(f"Could not manage package files: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
