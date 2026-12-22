"""Private state, subprocess lifetimes and Cursor stream handling."""

import errno
import fcntl
import json
import os
import re
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .models import WorkerError, clean_display, context_size, extract_context, strip_context

WORKER_ENV = "AGENT_ORCHESTRATION_WORKER"
RUN_ID = re.compile(r"[a-f0-9]{32}")
SESSION_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
# Restrict the persistent journal to fixed labels. Tool input/output and prose never go there.
TOOLS = {
    "readToolCall": "read",
    "writeToolCall": "edit",
    "editToolCall": "edit",
    "deleteToolCall": "delete",
    "lsToolCall": "list",
    "globToolCall": "glob",
    "grepToolCall": "grep",
    "semanticSearchToolCall": "search",
    "shellToolCall": "shell",
    "webSearchToolCall": "web-search",
    "webFetchToolCall": "web-fetch",
    "mcpToolCall": "mcp",
}
READ_LABELS = {"read", "list", "grep", "glob"}
EDIT_LABELS = READ_LABELS | {"edit"}
QUOTA = re.compile(
    r"\b429\b|too many requests|(?:(?:rate|usage|spend(?:ing)?|credit|quota) limit)\b"
    r"|quota exceeded|out of (?:usage|credits)|insufficient (?:credits|balance)"
    r"|(?:weekly|monthly|included) usage|resource[_ ]exhausted",
    re.IGNORECASE,
)
AUTH = re.compile(
    r"unauthenticat|authentication required|not logged in|\b401\b|(?:invalid|expired|revoked) api key",
    re.IGNORECASE,
)
PERMISSION = re.compile(r"not trusted|workspace trust|approval required|permission denied", re.IGNORECASE)
SANDBOX = re.compile(r"sandbox mode is enabled but not available|sandbox failed to start", re.IGNORECASE)
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
POLICY = {
    "version": 1,
    "approvalMode": "allowlist",
    "maxMode": False,
    "subagentModels": {"explore": "disabled"},
    "sandbox": {"mode": "enabled", "networkAccess": "user_config_only",
                "networkAllowlist": [], "readBoundary": "workspace"},
}
DENIES = ("Shell(*)", "Mcp(*:*)", "WebFetch(*)")
SHELL_MODES = ("allowlist", "sandboxed")
SHELL_DENIES = (
    "Mcp(*:*)",
    "WebFetch(*)",
    "Shell(sudo*)",
    "Shell(su*)",
    "Shell(doas*)",
    "Shell(git push*)",
    "Shell(git merge*)",
    "Shell(git rebase*)",
    "Shell(git reset*)",
    "Shell(git clean*)",
    "Shell(git remote*)",
    "Shell(git config*)",
    "Shell(curl*)",
    "Shell(wget*)",
    "Shell(ssh*)",
    "Shell(scp*)",
    "Shell(rsync*)",
)
SHELL_META = frozenset(";&|`$<>()\n\r\0")
SHELL_FORBIDDEN_HEADS = frozenset({
    "sudo", "su", "doas", "sh", "bash", "zsh", "dash", "fish", "env", "eval", "exec", "xargs",
    "ssh", "scp", "rsync", "curl", "wget", "nc", "netcat", "socat",
    "rm", "dd", "mkfs", "shutdown", "reboot", "chmod", "chown",
})
SHELL_FORBIDDEN_HEADS_SANDBOXED = frozenset({
    "sudo", "su", "doas", "ssh", "scp", "rsync", "curl", "wget", "nc", "netcat", "socat",
})
SHELL_FORBIDDEN_GIT = frozenset({
    "push", "merge", "rebase", "reset", "clean", "remote", "config",
    "checkout", "switch", "branch", "tag", "fetch", "pull",
})
SHELL_FORBIDDEN_GIT_SANDBOXED = frozenset({
    "push", "merge", "rebase", "reset", "clean", "remote", "config",
})
PROTECTED = (
    ".git", ".git/**", "**/.git", "**/.git/**", ".cursor/**", "**/.cursor/**",
    ".env*", "**/.env*", "**/*.key", "**/*.pem", "**/*.p12", ".ssh/**", "**/.ssh/**",
    ".aws/**", "**/.aws/**", ".netrc", "**/.netrc",
)
SENSITIVE_HOME_DIRS = (".config", ".cursor", ".claude", ".codex", ".gemini", ".aws", ".ssh", ".gnupg")
SYSTEM_ROOTS = ("/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys", "/run", "/root")
ENV_NAMES = {"HOME", "PATH", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "TZ", "TMPDIR",
             "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
             "SYSTEMROOT", "APPDATA", "LOCALAPPDATA"}
MAX_LINE = 4 * 1024 * 1024


def read_policy(path):
    if not path.exists():
        return {}, []
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
        auth = baseline.get("authInfo", {})
        original = baseline.get("permissions", {})
        deny = original.get("deny", [])
        if (not isinstance(auth, dict) or not isinstance(deny, list)
                or not all(isinstance(item, str) for item in deny)):
            raise ValueError
        return auth, deny
    except (AttributeError, OSError, ValueError):
        raise WorkerError("Cannot preserve Cursor authentication or permission settings.") from None


def workspace_root(workspace):
    return next((p for p in (workspace, *workspace.parents) if (p / ".git").exists()), workspace)


def is_safe_trust_root(path):
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    temp_root = Path(tempfile.gettempdir()).resolve()
    if resolved in {Path("/"), home, temp_root, Path("/tmp"), Path("/var"), Path("/var/tmp")} or home.is_relative_to(resolved):
        return False
    for system_dir in SYSTEM_ROOTS:
        if resolved.is_relative_to(Path(system_dir)):
            return False
    for folder in SENSITIVE_HOME_DIRS:
        if resolved.is_relative_to(home / folder):
            return False
    return True


def validate_workspace(workspace):
    if not workspace.is_dir():
        raise WorkerError("The workspace does not exist or is not a directory.")
    try:
        with os.scandir(workspace) as entries:
            next(entries, None)
    except OSError:
        raise WorkerError("The workspace directory is not readable.") from None


def is_trusted_workspace(workspace, trusted_roots):
    if not trusted_roots or not is_safe_trust_root(workspace):
        return False
    return any(workspace.is_relative_to(Path(root)) for root in trusted_roots)


def user_config_dir():
    directory = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return directory / "agent-orchestration"


def cursor_api_key(credential):
    key = os.environ.get("CURSOR_API_KEY")
    if key is None:
        try:
            descriptor = private_open(credential, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(descriptor, encoding="ascii") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise WorkerError("The Cursor key file must be a regular file owned by you and readable only by you.")
                content = stream.read(4097)
                if len(content) > 4096:
                    raise WorkerError("The Cursor key file is too large.")
                key = content.strip()
        except FileNotFoundError:
            raise WorkerError("API-key authentication requires CURSOR_API_KEY or the private cursor-api-key file.") from None
        except (OSError, UnicodeError):
            raise WorkerError("Could not read the private Cursor key file.") from None
    if not key or len(key) > 4096 or any(char.isspace() for char in key):
        raise WorkerError("The Cursor API key must be a single nonempty token.")
    return key


def validate_shell_prefix(entry):
    if (not isinstance(entry, str) or not 1 <= len(entry) <= 120
            or entry != entry.strip()
            or any(ch in SHELL_META or ch in "*?" for ch in entry)
            or CONTROL.search(entry)):
        raise ValueError("Invalid shell command prefix.")
    tokens = shlex.split(entry, posix=True)
    if not tokens:
        raise ValueError("Empty shell command prefix.")
    head = Path(tokens[0]).name.lower()
    if head in SHELL_FORBIDDEN_HEADS:
        raise ValueError(f"Disallowed shell command prefix: {head}")
    if head == "git" and (len(tokens) < 2 or tokens[1].lower() in SHELL_FORBIDDEN_GIT):
        raise ValueError("Git shell prefixes must name a safe read-only subcommand.")
    return tuple(tokens)


def child_env(config, data, mode, workspace, auth_source, *, sandbox="enabled",
              allow_shell=False, shell_mode="allowlist", allowed_shell=()):
    if shell_mode not in SHELL_MODES:
        raise WorkerError("Invalid shell_mode configuration.")
    if allow_shell and (sandbox != "enabled" or mode != "edit"
                        or (shell_mode == "allowlist" and not allowed_shell)):
        raise WorkerError(
            "Sandboxed shell requires sandbox=enabled, mode=edit, and either shell_mode=sandboxed or a nonempty allowed_shell list."
        )
    # Keep the effective billing team and all user denials. Isolate writable
    # model preferences and ignore any permission grants from workspace config.
    native = Path(os.environ.get("CURSOR_CONFIG_DIR") or (
        Path(os.environ["XDG_CONFIG_HOME"]) / "cursor" if os.environ.get("XDG_CONFIG_HOME")
        else Path.home() / ".cursor"
    )) / "cli-config.json"
    auth, original_denials = read_policy(native)
    team_scope = {key: auth[key] for key in ("teamId", "activeTeamId") if auth.get(key) is not None}
    if any(type(value) is not int or value < 0 for value in team_scope.values()):
        raise WorkerError("Cannot preserve the selected Cursor billing team.")
    root = workspace_root(workspace)
    for directory in (workspace, *workspace.parents):
        _, project_denials = read_policy(directory / ".cursor" / "cli.json")
        original_denials.extend(project_denials)
        if directory == root:
            break
    env = {key: value for key, value in os.environ.items()
           if key in ENV_NAMES or key.startswith("LC_")}
    env.update({
        WORKER_ENV: "1",
        "CURSOR_CONFIG_DIR": str(config),
        "CURSOR_DATA_DIR": str(data),
        "NO_COLOR": "1",
    })
    credential = user_config_dir().resolve() / "cursor-api-key"
    if auth_source == "env":
        env["CURSOR_API_KEY"] = cursor_api_key(credential)
    denies = SHELL_DENIES if allow_shell else DENIES
    deny = [*denies, *original_denials, f"Read({credential})", f"Write({credential})"]
    for pattern in PROTECTED:
        deny.extend((f"Read({pattern})", f"Write({pattern})"))
    if mode == "read":
        deny.append("Write(**)")
    if not workspace.is_relative_to(Path.home()):
        deny.extend((f"Read({Path.home()}/**)", f"Write({Path.home()}/**)"))
    config.mkdir(mode=0o700)
    home = Path.home()
    for folder in (".config", ".cursor", ".claude", ".codex", ".gemini", ".aws", ".ssh"):
        deny.extend((f"Read({home / folder}/**)", f"Write({home / folder}/**)"))
    allow = ["Read(**)"]
    if mode == "edit":
        allow.append("Write(**)")
    if allow_shell:
        if shell_mode == "sandboxed":
            allow.append("Shell(*)")
        else:
            allow.extend(f"Shell({prefix})" for prefix in allowed_shell)
    sandbox_policy = {**POLICY["sandbox"], "mode": sandbox}
    if allow_shell:
        # On modern Ubuntu distributions (e.g. 26.04 with Rust coreutils), readBoundary=workspace
        # rejects /usr/bin/bash and /usr/bin/python3. Match Codex workspace-write read semantics
        # while keeping kernel write-boundary and network=deny active.
        sandbox_policy["readBoundary"] = "system"
    policy = {
        **POLICY,
        "sandbox": sandbox_policy,
        "permissions": {"allow": allow, "deny": deny},
    }
    if team_scope:
        policy["authInfo"] = team_scope
    write_json(config / "cli-config.json", policy)
    return env


SHELL_HOOK_SCRIPT = """import json
import re
import shlex
import sys
from pathlib import Path

SHELL_MODE = {shell_mode}
ALLOWED_PREFIXES = {prefixes}
WORKSPACE = Path({workspace}).resolve()
FORBIDDEN_CHARS = frozenset(";&|`$<>()\\n\\r\\0")
FORBIDDEN_HEADS = frozenset({forbidden_heads})
FORBIDDEN_GIT = frozenset({forbidden_git})
SEGMENT_SPLIT = re.compile(r"(?:&&|\\|\\||[;|\\n])")
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def deny(reason):
    print(json.dumps({{"permission": "deny", "user_message": reason, "agent_message": reason}}))
    return 0


def check_sandboxed(command):
    for segment in SEGMENT_SPLIT.split(command):
        seg = segment.strip()
        if not seg:
            continue
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            return deny("Shell command could not be parsed safely.")
        idx = 0
        while idx < len(tokens) and ENV_ASSIGN.match(tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            continue
        head = Path(tokens[idx]).name.lower()
        if head in FORBIDDEN_HEADS:
            return deny(f"Disallowed shell command in worker: {{head}}.")
        if head == "git" and idx + 1 < len(tokens) and tokens[idx + 1].lower() in FORBIDDEN_GIT:
            return deny(f"Disallowed git subcommand in worker: {{tokens[idx + 1]}}.")
    print(json.dumps({{"permission": "allow"}}))
    return 0


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return deny("Invalid shell hook payload.")
    if not isinstance(payload, dict):
        return deny("Invalid shell hook payload.")
    if payload.get("sandbox") is not True:
        return deny("Shell execution requires an active OS sandbox.")
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        try:
            resolved_cwd = Path(cwd).expanduser().resolve()
        except OSError:
            return deny("Invalid shell working directory.")
        if not resolved_cwd.is_relative_to(WORKSPACE):
            return deny("Shell working directory must be inside the workspace.")
    command = payload.get("command")
    if not isinstance(command, str) or not command.strip() or len(command) > 8192 or "\\0" in command:
        return deny("Shell command is empty, too long, or contains NUL.")
    if SHELL_MODE == "sandboxed":
        return check_sandboxed(command)
    if any(ch in FORBIDDEN_CHARS for ch in command):
        return deny("Shell command contains forbidden metacharacters.")
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return deny("Shell command could not be parsed safely.")
    if not tokens:
        return deny("Shell command is empty.")
    if any(tokens[:len(prefix)] == prefix for prefix in ALLOWED_PREFIXES):
        print(json.dumps({{"permission": "allow"}}))
        return 0
    return deny("Shell command is not in the worker allowed_shell list.")


if __name__ == "__main__":
    raise SystemExit(main())
"""


def write_guard_plugin(path, *, allow_shell=False, shell_mode="allowlist", allowed_shell=(), workspace=None):
    manifest = path / ".cursor-plugin"
    hooks = path / "hooks"
    manifest.mkdir(mode=0o700, parents=True)
    hooks.mkdir(mode=0o700)
    write_json(manifest / "plugin.json", {"name": "orchestration-worker-guard"})
    deny = {"command": """printf '%s' '{"permission":"deny"}'""", "failClosed": True}
    hook_map = {name: [deny] for name in ("subagentStart", "beforeShellExecution", "beforeMCPExecution")}
    if allow_shell:
        if shell_mode not in SHELL_MODES:
            raise WorkerError("Invalid shell_mode configuration.")
        if workspace is None or (shell_mode == "allowlist" and not allowed_shell):
            raise WorkerError(
                "Sandboxed shell guard requires a workspace and either shell_mode=sandboxed or nonempty allowed_shell."
            )
        parsed = [list(validate_shell_prefix(entry)) for entry in allowed_shell] if shell_mode == "allowlist" else []
        script = hooks / "check_shell.py"
        content = SHELL_HOOK_SCRIPT.format(
            shell_mode=json.dumps(shell_mode),
            prefixes=json.dumps(parsed),
            workspace=json.dumps(str(workspace.resolve())),
            forbidden_heads=json.dumps(sorted(SHELL_FORBIDDEN_HEADS_SANDBOXED)),
            forbidden_git=json.dumps(sorted(SHELL_FORBIDDEN_GIT_SANDBOXED)),
        )
        with os.fdopen(private_open(script, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "w") as stream:
            stream.write(content)
        hook_map["beforeShellExecution"] = [{
            "command": f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
            "failClosed": True,
        }]
    write_json(hooks / "hooks.json", {
        "version": 1,
        "hooks": hook_map,
    })


def diagnostic(output):
    if QUOTA.search(output):
        return "limit"
    if AUTH.search(output):
        return "authentication"
    if SANDBOX.search(output):
        return "sandbox"
    if PERMISSION.search(output):
        return "permission"
    return None


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.stat()
    if path.is_symlink() or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise WorkerError("Cursor worker needs an owned, private state directory (mode 0700).")
    return path


def private_open(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    with os.fdopen(private_open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary.replace(path)


@contextmanager
def lock_any(paths, unavailable):
    for path in paths:
        descriptor = private_open(path, os.O_RDWR | os.O_CREAT)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield
            return
        finally:
            os.close(descriptor)
    raise WorkerError(unavailable)


class Interrupted(Exception):
    def __init__(self, signum):
        self.signum = signum


@contextmanager
def handle_signals():
    def interrupted(signum, _frame):
        raise Interrupted(signum)

    previous = {sig: signal.signal(sig, interrupted)
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def signal_group(process, signum):
    try:
        os.killpg(process.pid, signum)
        return True
    except ProcessLookupError:
        return False


def stop_group(process):
    if signal_group(process, signal.SIGTERM):
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        signal_group(process, signal.SIGKILL)
    process.wait()


class StopRun(Exception):
    def __init__(self, status):
        self.status = status


class Status:
    def __init__(self, log, expected_model, mode, allowed_names, expected_session=None, *,
                 auth_source="login", requested_context=None, allow_shell=False):
        self.log = log
        self.expected_model = expected_model
        self.expected_auth = auth_source
        self.requested_context = requested_context
        self.allowed_names = frozenset(allowed_names)
        base_tools = EDIT_LABELS if mode == "edit" else READ_LABELS
        self.allowed_tools = (base_tools | {"shell"}) if (allow_shell and mode == "edit") else base_tools
        self.expected_session = expected_session
        self.session = None
        self.model = None
        self.auth = None
        self.result = None
        self.failure = None
        self.invalid = False
        self.streamed = False
        self.tool_events = 0

    def event(self, kind, **metadata):
        print(json.dumps({"event": kind, **metadata}), file=self.log, flush=True)

    def consume(self, channel, line):
        if channel == "stderr":
            self.failure = diagnostic(line) or self.failure
            return
        try:
            row = json.loads(line)
        except ValueError:
            self.failure = diagnostic(line) or self.failure
            return
        if not isinstance(row, dict):
            return
        kind = row.get("type")
        subtype = row.get("subtype")
        if kind in ("system", "result", "assistant", "tool_call"):
            session = row.get("session_id")
            if isinstance(session, str) and SESSION_ID.fullmatch(session):
                if (self.session and self.session != session
                        or self.expected_session and self.expected_session != session):
                    self.invalid = True
                self.session = session
        if kind == "system" and subtype == "init":
            self.model = row.get("model")
            self.auth = row.get("apiKeySource")
            reported_model = clean_display(self.model)[:160] if isinstance(self.model, str) else None
            reported_auth = self.auth if isinstance(self.auth, str) and len(self.auth) <= 32 else None
            self.event("init", model=reported_model, auth_source=reported_auth)
            if not self.confirmed(self.expected_model):
                raise StopRun("model-unconfirmed")
        elif kind == "assistant" and "timestamp_ms" in row and "model_call_id" not in row:
            message = row.get("message")
            parts = message.get("content") if isinstance(message, dict) else None
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        print(CONTROL.sub("", part["text"]), end="", flush=True)
                        self.streamed = True
        elif kind == "tool_call" and subtype in ("started", "completed"):
            call = row.get("tool_call")
            tool = TOOLS.get(next(iter(call), ""), "other") if isinstance(call, dict) else "other"
            self.tool_events += 1
            self.event("tool", tool=tool, status=subtype)
            print(f"[cursor tool] {tool} {subtype}", file=sys.stderr, flush=True)
            if tool not in self.allowed_tools:
                raise StopRun("unexpected-tool")
        elif kind == "result":
            if self.result is not None:
                self.invalid = True
            self.result = row
            if subtype != "success" or row.get("is_error") is not False:
                self.failure = diagnostic(json.dumps(row)) or self.failure
            self.event("terminal-result", success=subtype == "success" and row.get("is_error") is False)
        elif kind == "error":
            self.failure = diagnostic(json.dumps(row)) or self.failure or "provider-error"

    def confirmed(self, model):
        if self.auth != self.expected_auth or not isinstance(self.model, str):
            return False
        reported = " ".join(clean_display(self.model).split()).casefold()
        if reported in {model.id.casefold(), model.command_id.casefold()}:
            return True
        reported_ctx = extract_context(reported)
        if self.requested_context is not None:
            if reported_ctx is not None and reported_ctx != self.requested_context:
                return False
            return reported in self.allowed_names
        if reported in self.allowed_names:
            return True
        if reported_ctx is not None:
            reported_tokens = context_size(reported_ctx)
            expected_tokens = context_size(model.context) if model.context else None
            if reported_tokens is None:
                return False
            if expected_tokens is not None and reported_tokens > expected_tokens:
                return False
            if expected_tokens is None and reported_tokens >= 500_000:
                return False
            stripped = strip_context(reported).casefold()
            if stripped in self.allowed_names:
                return True
        return False

    def finish(self, returncode, model, proof):
        if self.streamed:
            print(flush=True)
        if self.failure:
            return self.failure
        if returncode:
            return "process-error"
        if self.invalid or not self.result or self.result.get("subtype") != "success":
            return "invalid-stream"
        if (self.result.get("is_error") is not False or self.result.get("session_id") != self.session
                or not self.session):
            return "invalid-stream"
        if not self.confirmed(model):
            return "model-unconfirmed"
        answer = self.result.get("result")
        if not isinstance(answer, str) or not answer.strip():
            return "empty-answer"
        if not self.streamed:
            print(CONTROL.sub("", answer), flush=True)
        final_line = answer.rstrip().splitlines()[-1].strip()
        if final_line == f"WORKER_STATUS {proof} COMPLETE":
            return "reported-complete"
        if final_line == f"WORKER_STATUS {proof} BLOCKED":
            return "reported-blocked"
        return "completion-unconfirmed"


def run_stream(command, cwd, env, timeout, consume, attempts=1, stdin=subprocess.DEVNULL):
    """Read both pipes without blocking on incomplete lines or orphaned descendants."""
    deadline = time.monotonic() + timeout
    for attempt in range(attempts):
        try:
            process = subprocess.Popen(
                command, cwd=cwd, env=env, stdin=stdin,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            )
            break
        except OSError as exc:
            # Retry a local spawn failure only. A model request may already be billable
            # once the process starts, even if it never emits a session ID.
            if exc.errno not in (errno.EAGAIN, errno.EMFILE, errno.ENFILE) or attempt + 1 == attempts:
                raise
            time.sleep(min(0.1 * (attempt + 1), max(0, deadline - time.monotonic())))
    try:
        with selectors.DefaultSelector() as selector:
            buffers = {"stdout": b"", "stderr": b""}
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command[0], timeout)
                for key, _ in selector.select(remaining):
                    channel = key.data
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        if buffers[channel]:
                            consume(channel, buffers[channel].decode("utf-8", "replace"))
                        selector.unregister(key.fileobj)
                        continue
                    lines = (buffers[channel] + chunk).split(b"\n")
                    buffers[channel] = lines.pop()
                    if len(buffers[channel]) > MAX_LINE:
                        raise WorkerError("Cursor CLI exceeded the maximum stream event size.")
                    for line in lines:
                        if len(line) > MAX_LINE:
                            raise WorkerError("Cursor CLI exceeded the maximum stream event size.")
                        consume(channel, line.decode("utf-8", "replace"))
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    finally:
        stop_group(process)
        process.stdout.close()
        process.stderr.close()
