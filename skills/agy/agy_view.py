#!/usr/bin/env python3
"""Живой читаемый вывод agy --output-format stream-json.

Используется командой agy-agent.

По строке на тул-колл по мере выполнения, в конце статус, токены и отчёт воркера
(file://-ссылки свёрнуты в путь:строка). Параллельно вьюер читает лог этого запуска
agy (--log; без него ищет свой cli-*.log в ~/.gemini/antigravity-cli/log) и печатает
повторы запросов к модели с тем, чья это сторона, если лог это показывает:
⏳ — Google (нет мощности, 5xx, лимит аккаунта) или модель молчит без видимой
причины, ⚠ — ошибка сети / прокси или другая ошибка, ✓ — модель снова отвечает.

Код выхода: 0 — SUCCESS, 1 — ERROR, 2 — сработал --print-timeout (agy при этом
рапортует SUCCESS с обрезанным ответом), 3 — поток оборвался без result,
4 — SUCCESS с пустым ответом (agy изредка обрывает ход молча), 5 — GOOGLE_BUSY:
ход не закончен, потому что Google отказывал модели; разговор сохранён,
продолжать через --conversation.
"""
import json
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path

LINK = re.compile(r"\[([^\]]*)\]\(file://([^)#\s]+)(?:#L(\d+)(?:-L(\d+))?)?\)")
EDIT_TOOLS = {"replace_file_content", "multi_replace_file_content", "write_to_file", "sed_file", "notebook_edit"}
LOG_DIR = Path.home() / ".gemini" / "antigravity-cli" / "log"
# glog: I1116 19:26:28.690888    1385 run.go:316] Run: attempt 1 failed (<reason>), retrying in 4s
STAMP = re.compile(r"^[IWE](\d\d)(\d\d) (\d\d:\d\d:\d\d)(\.\d+)?\s")
ATTEMPT = re.compile(r"\] Run: attempt (\d+) failed \((.*)\), retrying in ")
# This line records an HTTP response from Google. The model request may still be stalled.
GOOGLE_ANSWERED = re.compile(r"http_helpers\.go:\d+\] URL: https://\S+ Trace: ")
IDLE = re.compile(r"stream idle timeout \((?:(\d+)m)?(?:([\d.]+)s)?\)")
CAPACITY = re.compile(r"No capacity available for model (\S+)")
QUOTA = re.compile(r"\(code 429\)|RESOURCE_EXHAUSTED")
GOOGLE = re.compile(r"\(code 5\d\d\)|UNAVAILABLE|Server Error")
NETWORK = re.compile(
    r"socks connect|proxyconnect|unexpected EOF|connection reset|broken pipe|TLS handshake timeout"
    r"|i/o timeout|no such host|connection refused|network is unreachable|: EOF\b",
    re.IGNORECASE,
)
KIND_LABELS = {"silent": "модель молчала", "capacity": "нет мощности", "google": "Google отказал (5xx)",
               "quota": "лимит аккаунта (429)", "network": "ошибка сети / прокси", "other": "другое"}
BUSY_TEXT = {"google": "Google отказывал модели", "quota": "Google упёрся в лимит запросов аккаунта"}
GOOGLE_REFUSALS = ("capacity", "google", "quota")
STALL_TEXT = {"network": "ошибка сети / прокси", "unknown": "модель молчала, причина в логе не видна"}
# The agy log must appear within this window after the viewer starts, or live retries stay silent.
FIND_LOG_SECONDS = 120
OUT = threading.Lock()


def say(text):
    with OUT:
        print(text, flush=True)


def short(value, limit=180):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def minutes(seconds):
    return f"{round(seconds / 60)} мин" if seconds >= 60 else f"{int(seconds)} с"


def unlink(text):
    def repl(m):
        label, path, start, end = m.groups()
        loc = path + (f":{start}" if start else "") + (f"-{end}" if end else "")
        name = label.strip("`")
        return loc if not name or loc.endswith(name) or path.endswith(name) else f"{label} ({loc})"

    return LINK.sub(repl, text)


def step_line(step):
    name = step.get("tool_name") or step.get("step_type")
    if step.get("step_type") == "subagent":
        subs = (step.get("subagent_info") or {}).get("subagents") or []
        return "⇉ " + "; ".join(short(f"{s.get('type_name')}: {s.get('role')}", 120) for s in subs)
    params = (step.get("tool_info") or {}).get("parameters") or {}
    scalars = " ".join(str(v) for v in params.values() if isinstance(v, (str, int, float)))
    if name == "run_command":
        return f"$ {short(params.get('CommandLine', scalars))}"
    if name in EDIT_TOOLS:
        return f"← {name} {params.get('TargetFile') or short(scalars)}"
    if name in ("view_file", "list_dir"):
        return f"→ {name} {params.get('AbsolutePath') or params.get('DirectoryPath') or short(scalars)}"
    if name in ("grep_search", "find_by_name"):
        return f"✱ {name} {short(scalars)}"
    return f"· {name} {short(scalars)}"


def log_time(match):
    """Epoch seconds of a glog timestamp; glog omits the year."""
    month, day, clock, fraction = match.groups()
    now = time.time()
    year = time.localtime(now).tm_year
    stamp = time.mktime(time.strptime(f"{year}{month}{day} {clock}", "%Y%m%d %H:%M:%S"))
    if stamp > now + 86400:
        stamp = time.mktime(time.strptime(f"{year - 1}{month}{day} {clock}", "%Y%m%d %H:%M:%S"))
    return stamp + float(fraction or 0)


def classify(reason):
    """Return (kind, idle_seconds) of a failed model request."""
    idle = IDLE.search(reason)
    if idle:
        return "silent", int(idle.group(1) or 0) * 60 + float(idle.group(2) or 0)
    if CAPACITY.search(reason):
        return "capacity", 0.0
    if QUOTA.search(reason):
        return "quota", 0.0
    if GOOGLE.search(reason):
        return "google", 0.0
    if NETWORK.search(reason):
        return "network", 0.0
    return "other", 0.0


class RetryWatch:
    """Tails this run's agy log and reports model request retries as they happen.

    agy retries a failed model request by itself and writes nothing to stream-json, so
    without this a stalled model looks like a worker that is still thinking. A stall
    lasts from the first failed request until the next model answer; its cause is the
    latest evidence in the log: an explicit Google refusal or a network error. A request that only timed out proves neither.
    """

    def __init__(self, started, log_path):
        self.started = started
        self.log_path = Path(log_path) if log_path else None
        self.conversation = ""
        self.model = ""
        self.lock = threading.Lock()
        self.stall_start = None
        self.stalled = 0.0
        self.kinds = Counter()
        self.answered_at = 0.0
        self.google_ok_at = 0.0
        self.refused_at = 0.0
        self.refused_kind = ""
        self.network_bad_at = 0.0
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self, conversation, model):
        self.conversation = conversation or ""
        self.model = model or ""
        if self.conversation or self.log_path:
            self.thread.start()

    def finish(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)

    def answered(self):
        now = time.time()
        with self.lock:
            self.answered_at = now
            if self.stall_start is None:
                return
            gap = max(0.0, now - self.stall_start)
            self.stalled += gap
            self.stall_start = None
        say(f"✓ модель снова отвечает (стояли {minutes(gap)})")

    def totals(self, now):
        """(stalled seconds, verdict of the stall still open at the end or None)."""
        with self.lock:
            if self.stall_start is None:
                return self.stalled, None
            return self.stalled + max(0.0, now - self.stall_start), self._verdict()

    def _verdict(self):
        # The latest evidence wins: a network error after a refusal becomes the current diagnosis.
        if self.network_bad_at >= self.stall_start and self.network_bad_at >= self.refused_at:
            return "network"
        if self.refused_at >= self.stall_start:
            return "quota" if self.refused_kind == "quota" else "google"
        return "unknown"

    def _find_log(self):
        if self.log_path:
            return self.log_path if self.log_path.exists() else None
        # Other agy processes mention foreign conversations too (summary reconciling),
        # and runs started in the same second share one cli-<second>.log, so only the
        # line of the process that drives this conversation identifies its log.
        owner = f"Print mode: conversation={self.conversation},"
        floor = self.started - 30
        fresh = []
        for path in LOG_DIR.glob("cli-*.log"):
            try:
                stamp = time.mktime(time.strptime(path.name[4:19], "%Y%m%d_%H%M%S"))
            except ValueError:
                continue
            if stamp >= floor:
                fresh.append((stamp, path))
        for _, path in sorted(fresh):
            try:
                if owner in path.read_text(errors="replace"):
                    return path
            except OSError:
                continue
        return None

    def _run(self):
        deadline = time.time() + FIND_LOG_SECONDS
        path = self._find_log()
        while path is None:
            if self.stop.is_set() or time.time() > deadline:
                return
            self.stop.wait(1)
            path = self._find_log()
        with open(path, errors="replace") as log:
            pending = ""
            while True:
                chunk = log.readline()
                if chunk:
                    pending += chunk
                    if pending.endswith("\n"):
                        self._line(pending)
                        pending = ""
                    continue
                if self.stop.is_set():
                    return
                self.stop.wait(1)

    def _line(self, line):
        stamp = STAMP.match(line)
        if not stamp:
            return
        at = log_time(stamp)
        failed = ATTEMPT.search(line)
        if not failed:
            with self.lock:
                if GOOGLE_ANSWERED.search(line):
                    self.google_ok_at = max(self.google_ok_at, at)
                elif NETWORK.search(line) and "googleapis.com" in line:
                    # Only failures on the route to Google count: local MCP servers fail too.
                    self.network_bad_at = max(self.network_bad_at, at)
            return
        attempt, reason = failed.groups()
        kind, idle = classify(reason)
        with self.lock:
            self.kinds[kind] += 1
            if kind == "network":
                self.network_bad_at = max(self.network_bad_at, at)
            elif kind in GOOGLE_REFUSALS and at >= self.refused_at:
                self.refused_at, self.refused_kind = at, kind
            # A retry the model already got past (the answer reached stdin first) opens no stall.
            if self.stall_start is None and at > self.answered_at:
                self.stall_start = max(at - idle, self.started)
            stalled = "" if self.stall_start is None else f", стоим {minutes(max(0.0, at - self.stall_start))}"
            mark, text = self._describe(kind, reason, idle)
        say(f"{mark} {text} — agy повторит (попытка {int(attempt) + 1}{stalled})")

    def _describe(self, kind, reason, idle):
        if kind == "silent":
            if self.stall_start is not None and self.network_bad_at >= self.stall_start:
                return "⚠", f"модель молчит {minutes(idle)}, и видна ошибка сети / прокси"
            if self.stall_start is not None and self.google_ok_at >= self.stall_start:
                return "⏳", f"модель не ответила за {minutes(idle)} (другие запросы к Google проходят)"
            return "⏳", f"модель не ответила за {minutes(idle)} (Google или сеть — пока не видно)"
        if kind == "capacity":
            return "⏳", f"Google: нет мощности под {CAPACITY.search(reason).group(1)}"
        if kind == "quota":
            return "⏳", f"Google: лимит запросов аккаунта — {short(reason, 90)}"
        if kind == "google":
            return "⏳", f"Google: {short(reason, 100)}"
        if kind == "network":
            return "⚠", f"ошибка сети / прокси: {short(reason, 100)}"
        return "⚠", f"ошибка запроса к {self.model or 'модели'}: {short(reason, 100)}"


def view(stream, log_path=None):
    started = time.time()
    watch = RetryWatch(started, log_path)
    seen_steps = set()
    timed_out = False
    result = None
    model = ""
    try:
        for raw in stream:
            line = raw.rstrip("\n")
            event = None
            if line.startswith("{"):
                try:
                    event = json.loads(line)
                except ValueError:
                    pass
            if not isinstance(event, dict):
                if line.strip():
                    timed_out |= "print timeout" in line.lower()
                    say(line)
                continue
            kind = event.get("event")
            if kind == "init":
                init = event.get("init") or {}
                model = init.get("model", "")
                say(f"agy {model or 'default'} · conv {event.get('conversation_id')} · {init.get('cwd')}")
                watch.start(event.get("conversation_id"), model)
            elif kind == "step_update":
                step = event.get("step_update") or {}
                if step.get("step_type") == "agent_response" and step.get("state") == "DONE":
                    watch.answered()
                if step.get("step_type") in ("tool", "subagent") and step.get("step_index") not in seen_steps:
                    seen_steps.add(step.get("step_index"))
                    say(step_line(step))
            elif kind == "result":
                result = event.get("result") or {}
    finally:
        watch.finish()

    if result is None:
        say("■ поток agy оборвался без result")
        return 3
    usage = result.get("usage") or {}
    response = unlink(result.get("response") or "").strip()
    empty = result.get("status") == "SUCCESS" and not response
    now = time.time()
    stalled, verdict = watch.totals(now)
    failed_on_model = (result.get("status") != "SUCCESS" and bool(result.get("error"))
                       and classify(result["error"])[0] in ("silent",) + GOOGLE_REFUSALS)
    google_busy = verdict in BUSY_TEXT and (timed_out or failed_on_model)
    took = f"стояли {minutes(stalled)} из {minutes(now - started)}"
    status = result.get("status")
    if google_busy:
        capacity = f", «нет мощности» ×{watch.kinds['capacity']}" if watch.kinds["capacity"] else ""
        status = f"GOOGLE_BUSY ({BUSY_TEXT[verdict]} {model or ''}: {took}{capacity})"
    elif timed_out:
        cause = f": {took} — {STALL_TEXT[verdict]}" if verdict in STALL_TEXT else ""
        status = f"TIMEOUT (ответ обрезан, воркер не закончил{cause})"
    elif empty:
        status = "EMPTY (ход оборвался без отчёта: перезапусти или продолжи через --conversation)"
    lines = [f"\n■ {status} · {result.get('duration_seconds') or 0:.0f}s · "
             f"{(usage.get('total_tokens') or 0) / 1000:.0f}k tok · conv {result.get('conversation_id')}"]
    if google_busy:
        lines.append(f"↻ разговор сохранён: когда модель оживёт, продолжи через "
                     f"agy-agent --conversation {result.get('conversation_id')} (та же модель и --cwd)")
    elif watch.kinds:
        counts = ", ".join(f"{KIND_LABELS[name]} ×{n}" for name, n in watch.kinds.most_common())
        lines.append(f"⏱ повторы запросов к модели: {counts}; {took}")
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    if result.get("denied_actions"):
        lines.append(f"denied: {json.dumps(result['denied_actions'], ensure_ascii=False)}")
    lines.append(response)
    say("\n".join(lines))
    if google_busy:
        return 5
    if timed_out:
        return 2
    if empty:
        return 4
    return 0 if result.get("status") == "SUCCESS" else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    log_path = args[args.index("--log") + 1] if "--log" in args[:-1] else None
    sys.exit(view(sys.stdin, log_path))
