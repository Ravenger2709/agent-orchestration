"""Whether a change is worth a Codex review.

A change needs one when it alters logic: enough meaningful lines, or a few lines of conditions, awaits,
handlers and calls, or any logic in risky code (money, access, data, concurrency). Renames, docs, styles,
assets, generated bundles and prose inside string literals (prompts, docstrings) barely count.
"""

from __future__ import annotations

import difflib
import io
import re
import tokenize
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any

from .common import git
from .scope import EMPTY_TREE, Repo, Scope, commit_paths, parent_of

DOC_EXT = {".md", ".mdx", ".rst", ".txt", ".adoc", ".org"}
ASSET_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico", ".icns", ".heic", ".psd",
    ".mp3", ".mp4", ".mov", ".m4a", ".wav", ".ogg", ".opus", ".webm", ".flac",
    ".ttf", ".otf", ".woff", ".woff2", ".pdf", ".zip", ".gz", ".tgz", ".lottie", ".tgs",
    ".glb", ".gltf", ".fbx", ".blend", ".obj", ".usdz", ".bin", ".onnx",
}  # fmt: skip
STYLE_EXT = {".css", ".scss", ".sass", ".less", ".styl"}
CONFIG_EXT = {".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties", ".plist", ".xml", ".service"}
LOCKFILES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb", "poetry.lock", "uv.lock",
    "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock", "Pipfile.lock", "Podfile.lock", "flake.lock",
}  # fmt: skip
GENERATED = re.compile(r"(^|/)(dist|build|vendor|node_modules|__generated__|generated)/|\.min\.(js|css)$|\.map$|\.snap$")
LOCALE = re.compile(r"(^|/)(locales?|i18n|translations|lang)/|\.(po|pot|strings|stringsdict|arb|xliff)$")
TEST = re.compile(r"(^|/)(tests?|__tests__|spec|specs)/|(^|/)test_[^/]+\.py$|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$")
WEIGHT = {"code": 1.0, "test": 0.5, "config": 0.5, "style": 0.25}
PROSE_WEIGHT = 0.2

HASH_COMMENT = {
    ".py",
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".rb",
    ".pl",
    ".r",
    ".yaml",
    ".yml",
    ".toml",
    ".cfg",
    ".conf",
    ".mk",
    ".tf",
    ".nix",
    ".ps1",
    ".env",
    ".service",
}
SLASH_COMMENT = {
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".go", ".java", ".kt", ".kts", ".swift",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".mm", ".cs", ".rs", ".scala", ".dart", ".php", ".css",
    ".scss", ".less", ".groovy", ".gradle", ".proto", ".zig", ".jsonc",
}  # fmt: skip
DASH_COMMENT = {".sql", ".lua", ".hs", ".elm"}

RISK = re.compile(
    r"payment|billing|invoice|ledger|balance|wallet|refund|charge|pric(e|ing)|subscri(be|ption)|payout|withdraw"
    r"|deposit|money|currenc|stripe|yookassa|robokassa|telegram_?stars|\bxtr\b|passw(or)?d|secret|api_?key"
    r"|access_?token|oauth|permission|is_admin|authori[sz]|authenticat|\bsql\b|migrat|transaction|rollback"
    r"|drop\s+table|delete\s+from|truncate|insert\s+into|update\s+\w+\s+set|alter\s+table|shell\s*=\s*true"
    r"|subprocess|\beval\(|\bexec\(|pickle|yaml\.load|innerhtml|dangerouslysetinnerhtml|hmac|signature"
    r"|encrypt|decrypt|chmod|umask|asyncio\.lock|semaphore|weakref|weakvaluedictionary|threading|mutex"
    r"|\block\b|atomic|idempoten|spend|\bcredits?\b|\bgrant(s|ed)?\b|reserv(e|ation)|settle",
    re.IGNORECASE,
)
# Lines that steer control flow, define behaviour or compare: a few of these are already a real change.
LOGIC = re.compile(
    r"\b(if|elif|else|for|while|try|except|finally|with|await|async|return|raise|yield|lambda|and|or|not|is"
    r"|break|continue|case|match|switch|catch|throw|def|class|function|del|assert|nonlocal|global)\b"
    r"|==|!=|<=|>=|&&|\|\||\?\?|=>|\?\."
)
STRING_LITERAL = re.compile(r"""[rbuf]{0,2}("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)""", re.IGNORECASE)
JS_PROSE = re.compile(r"""^\s*[+]?\s*(["'`])(?:\\.|(?!\1).)*\1\s*[,;+)]*\s*$""")
STRING_TOKENS = {"STRING", "FSTRING_START", "FSTRING_MIDDLE", "FSTRING_END", "TSTRING_START", "TSTRING_MIDDLE", "TSTRING_END"}
LAYOUT_TOKENS = {"NL", "NEWLINE", "COMMENT", "INDENT", "DEDENT", "ENDMARKER", "ENCODING"}
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TOKEN = re.compile(r"\w+|[^\w\s]")
# A substitution of these is a change of behaviour, never a rename.
KEYWORDS = {
    "True", "False", "None", "true", "false", "null", "undefined", "nil", "and", "or", "not", "is", "in",
    "if", "else", "elif", "return", "await", "async", "yield", "break", "continue", "pass", "raise", "try",
    "except", "finally", "with", "for", "while", "def", "class", "lambda", "import", "from", "as", "del",
    "global", "nonlocal", "let", "const", "var", "function", "new", "delete", "typeof", "instanceof",
    "this", "self", "super", "static", "public", "private", "protected", "throw", "catch", "switch", "case",
    "default", "do", "void", "int", "float", "str", "bool", "list", "dict", "set", "tuple", "min", "max",
}  # fmt: skip
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass
class Hunk:
    old_start: int
    new_start: int
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


@dataclass
class Assessment:
    needs_review: bool
    reason: str
    files: int = 0
    added: int = 0
    deleted: int = 0
    lines: float = 0.0  # weighted meaningful lines
    logic: int = 0  # changed lines of logic in code
    risky: list[str] = field(default_factory=list)
    renames: list[str] = field(default_factory=list)
    kinds: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        risk = f"; риск: {', '.join(self.risky[:4])}" if self.risky else ""
        return f"{self.files} файл(ов), +{self.added} −{self.deleted}, ~{round(self.lines)} значимых строк, логики {self.logic}{risk}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def kind_of(path: str) -> str:
    p = PurePosixPath(path)
    ext = p.suffix.lower()
    if p.name in LOCKFILES:
        return "lock"
    if GENERATED.search(path):
        return "generated"
    if ext in ASSET_EXT:
        return "asset"
    if ext in DOC_EXT or path.startswith("docs/") or "/docs/" in path:
        return "doc"
    if LOCALE.search(path):
        return "locale"
    if TEST.search(path):
        return "test"
    if ext in STYLE_EXT:
        return "style"
    if ext in CONFIG_EXT:
        return "config"
    return "code"


def is_comment(stripped: str, ext: str) -> bool:
    if ext in HASH_COMMENT and stripped.startswith("#"):
        return True
    if ext in SLASH_COMMENT and stripped.startswith(("//", "/*", "*", "*/")):
        return True
    if ext in DASH_COMMENT and stripped.startswith("--"):
        return True
    return ext in {".html", ".vue", ".svelte", ".xml"} and stripped.startswith("<!--")


def python_prose(source: str) -> set[int]:
    """Line numbers of Python source holding nothing but string literal text: prompts, docstrings, messages."""
    strings: set[int] = set()
    code: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            name = tokenize.tok_name.get(token.type, "")
            span = range(token.start[0], token.end[0] + 1)
            if name in STRING_TOKENS:
                strings.update(span)
            elif name not in LAYOUT_TOKENS:
                code.update(span)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return set()
    return strings - code


def _decode_git_path(raw: str, prefix: str) -> str | None:
    raw = raw.split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        buf = bytearray()
        idx, inner = 0, raw[1:-1]
        escapes = {"n": 10, "t": 9, "r": 13, '"': 34, "\\": 92, "a": 7, "b": 8, "f": 12, "v": 11}
        while idx < len(inner):
            ch = inner[idx]
            if ch == "\\" and idx + 1 < len(inner):
                nxt = inner[idx + 1]
                if nxt in "01234567" and idx + 3 < len(inner) and all(c in "01234567" for c in inner[idx + 1 : idx + 4]):
                    buf.append(int(inner[idx + 1 : idx + 4], 8))
                    idx += 4
                    continue
                if nxt in escapes:
                    buf.append(escapes[nxt])
                    idx += 2
                    continue
            buf.extend(ch.encode("utf-8"))
            idx += 1
        raw = buf.decode("utf-8", errors="replace")
    return raw.removeprefix(prefix)


def parse_hunks(text: str) -> dict[str, list[Hunk]]:
    """Per new path (old path for a deletion): its -U0 hunks with their line numbers."""
    files: dict[str, list[Hunk]] = {}
    lines = text.split("\n")
    i, path, old_path = 0, None, None
    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            path = old_path = None
        elif line.startswith("--- ") and path is None:
            old_path = _decode_git_path(line[4:], "a/")
        elif line.startswith("+++ ") and path is None:
            path = _decode_git_path(line[4:], "b/") or old_path
            files.setdefault(path or "", [])
        elif path is not None and (match := HUNK.match(line)):
            removed_n = int(match.group(2)) if match.group(2) is not None else 1
            added_n = int(match.group(4)) if match.group(4) is not None else 1
            hunk = Hunk(int(match.group(1)), int(match.group(3)))
            i += 1
            while (len(hunk.removed) < removed_n or len(hunk.added) < added_n) and i < len(lines):
                body = lines[i]
                if body.startswith("-"):
                    hunk.removed.append(body[1:])
                elif body.startswith("+"):
                    hunk.added.append(body[1:])
                elif not body.startswith("\\"):  # "\ No newline at end of file"
                    break
                i += 1
            files[path].append(hunk)
            continue
        i += 1
    return files


def substitutions(old: str, new: str) -> list[tuple[str, str]] | None:
    """Identifier-for-identifier replacements turning `old` into `new`, None for anything else."""
    a, b = TOKEN.findall(old), TOKEN.findall(new)
    found = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        olds, news = a[i1:i2], b[j1:j2]
        if tag != "replace" or len(olds) != len(news):
            return None
        for x, y in zip(olds, news):
            if not (IDENT.match(x) and IDENT.match(y)) or x in KEYWORDS or y in KEYWORDS:
                return None
            found.append((x, y))
    return found


def mechanical_renames(hunks: list[Hunk]) -> list[tuple[str, str]] | None:
    """The renames when every changed line is the same line with a few identifiers swapped."""
    pairs: set[tuple[str, str]] = set()
    for hunk in hunks:
        if len(hunk.removed) != len(hunk.added):
            return None
        for old, new in zip(hunk.removed, hunk.added):
            subs = substitutions(old, new)
            if subs is None:
                return None
            pairs.update(subs)
    return sorted(pairs) if len(pairs) <= 3 else None


def numstat(repo: Repo, a: str, b: str, paths: list[str]) -> list[tuple[str, int, int, bool]]:
    if not paths:
        return []
    out = git(repo.root, "diff", "--numstat", "-z", "--no-renames", a, b, "--", *paths)
    rows = []
    for record in out.split("\0"):
        if not record:
            continue
        added, deleted, path = record.split("\t", 2)
        binary = added == "-"
        rows.append((path, 0 if binary else int(added), 0 if binary else int(deleted), binary))
    return rows


def blob(repo: Repo, rev: str, path: str) -> str:
    if rev == EMPTY_TREE:
        return ""
    return git(repo.root, "show", f"{rev}:{path}", check=False)


def needs(result: Assessment, config: dict[str, Any], delta: bool) -> tuple[bool, str]:
    risky = bool(result.risky)
    prefix = "risky_" if risky else ""
    stage = "delta_" if delta else "trivial_"
    lines_limit = float(config.get(f"{prefix}{stage}lines", DEFAULT_LIMITS[f"{prefix}{stage}lines"]))
    logic_limit = int(config.get(f"{prefix}{stage}logic", DEFAULT_LIMITS[f"{prefix}{stage}logic"]))
    if result.logic >= logic_limit:
        return True, f"строк логики {result.logic} (порог {logic_limit})"
    if result.lines >= lines_limit:
        return True, f"~{round(result.lines)} значимых строк (порог {round(lines_limit)})"
    return False, f"мелкая правка: ~{round(result.lines)} значимых строк, логики {result.logic} (пороги {round(lines_limit)}/{logic_limit})"


DEFAULT_LIMITS = {
    "trivial_lines": 12, "trivial_logic": 3, "risky_trivial_lines": 2, "risky_trivial_logic": 1,
    "delta_lines": 40, "delta_logic": 6, "risky_delta_lines": 15, "risky_delta_logic": 3,
}  # fmt: skip


def assess(repo: Repo, a: str, b: str, paths: list[str], config: dict[str, Any], *, delta: bool = False) -> Assessment:
    """Decides whether the diff a..b over `paths` needs a review (`delta`: fixes made after a review)."""
    rows = numstat(repo, a, b, paths)
    result = Assessment(needs_review=False, reason="", files=len(rows))
    if not rows:
        result.reason = "нет изменений"
        return result
    extra = [re.compile(p, re.IGNORECASE) for p in config.get("risk_patterns") or []]
    textual: list[str] = []
    for path, added, deleted, binary in rows:
        kind = "asset" if binary else kind_of(path)
        result.kinds[kind] = result.kinds.get(kind, 0) + 1
        result.added += added
        result.deleted += deleted
        if kind in WEIGHT:
            textual.append(path)
    if not textual:
        result.reason = "только документы, ассеты, локали или сгенерированное"
        return result

    diff_text = git(repo.root, "diff", "--no-color", "--no-ext-diff", "-U0", "--no-renames", a, b, "--", *textual)
    hunks_by_path = parse_hunks(diff_text)
    risky: dict[str, None] = {}
    all_hunks: list[Hunk] = []

    def risk_of(text: str) -> None:
        for pattern in (RISK, *extra):
            if match := pattern.search(text):
                risky.setdefault(match.group(0).lower(), None)

    for path in textual:
        hunks = hunks_by_path.get(path, [])
        all_hunks.extend(hunks)
        kind = kind_of(path)
        ext = PurePosixPath(path).suffix.lower()
        old_prose = new_prose = set()
        if ext == ".py" and kind in ("code", "test"):
            old_prose, new_prose = python_prose(blob(repo, a, path)), python_prose(blob(repo, b, path))
        risk_of(path)
        for hunk in hunks:
            numbered = [(hunk.old_start + n, line, old_prose) for n, line in enumerate(hunk.removed)]
            numbered += [(hunk.new_start + n, line, new_prose) for n, line in enumerate(hunk.added)]
            for number, line, prose in numbered:
                stripped = line.strip()
                if not stripped or is_comment(stripped, ext):
                    continue
                if number in prose or (ext != ".py" and JS_PROSE.match(line)):
                    result.lines += PROSE_WEIGHT
                    continue
                result.lines += WEIGHT[kind]
                risk_of(line)
                if kind == "code" and LOGIC.search(STRING_LITERAL.sub('""', line)):
                    result.logic += 1
    result.risky = list(risky)[:8]
    result.lines = round(result.lines, 1)

    renames = mechanical_renames(all_hunks)
    if renames and not result.risky:
        result.renames = [f"{old}→{new}" for old, new in renames]
        result.reason = f"механическое переименование: {', '.join(result.renames)}"
        return result
    result.needs_review, why = needs(result, config, delta)
    result.reason = f"нетривиальная правка ({why}): {result.summary()}" if result.needs_review else why
    return result


def assess_scope(repo: Repo, scope: Scope, config: dict[str, Any]) -> Assessment:
    """`assess` over a scope; picked commits are judged one by one and summed, since the history between them is not theirs."""
    if not scope.picked:
        return assess(repo, scope.base, scope.target, scope.paths, config)
    total = Assessment(needs_review=False, reason="", files=len(scope.paths))
    risky: dict[str, None] = {}
    for sha in scope.picked:
        one = assess(repo, parent_of(repo, sha), sha, commit_paths(repo, sha), config)
        total.needs_review = total.needs_review or one.needs_review
        total.added += one.added
        total.deleted += one.deleted
        total.lines += one.lines
        total.logic += one.logic
        risky.update(dict.fromkeys(one.risky))
        for kind, count in one.kinds.items():
            total.kinds[kind] = total.kinds.get(kind, 0) + count
    total.risky = list(risky)[:8]
    total.lines = round(total.lines, 1)
    total.reason = f"{'нетривиальная правка' if total.needs_review else 'мелкие правки'}: {total.summary()}"
    return total
