"""Resolve a pinned profile against the account's live Cursor model catalog."""

import re
from dataclasses import dataclass

FAMILIES = {
    "grok": ("grok", "cursor-grok"),
    "openai": ("gpt", "openai", "o1", "o3", "o4"),
    "anthropic": ("claude", "anthropic", "haiku", "sonnet", "opus"),
    "composer": ("composer",),
    "google": ("gemini", "google"),
}
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
SPEEDS = ("standard", "fast")
BASE_ID = r"[a-z0-9][a-z0-9._-]{0,95}"
VARIANT = r"(?:\[(?:[a-z][a-z_]*=[a-z0-9.]+(?:,[a-z][a-z_]*=[a-z0-9.]+)*)?\])?"
MODEL_ID = re.compile(BASE_ID + VARIANT, re.IGNORECASE | re.ASCII)
CONTEXT = re.compile(r"[1-9][0-9]{0,5}[km]", re.ASCII)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
CATALOG_LINE = re.compile(rf"\s*({BASE_ID}{VARIANT})(?:\s+-\s+(\S.*))?\s*", re.I | re.ASCII)
# These pinned models have no separate Fast tier in the Cursor model reference.
FIXED_SPEED = ("claude-haiku-5-5", "gemini-3.8-flash")
VERSION = re.compile(r"(?<![a-z0-9])\d+(?:[.-]\d+)*(?![a-z0-9])")
# Exact legacy variants identified in the Cursor model docs and staff guidance.
KNOWN_STANDARD = re.compile(
    r"grok-4\.7-(?:low|medium|high|xhigh)|gpt-5\.6-luna(?:-(?:minimal|low|medium|high|xhigh))?"
)
VARIANT_SUFFIX = re.compile(
    r"(?:-(?:minimal|low|medium|high|xhigh|max|fast|standard|thinking|context|[1-9][0-9]*[km]))+"
)
STANDARD_LABEL = re.compile(r"\b(?:standard|non[ -]fast)\b", re.I)
ALIASES_WITH_FALLBACK = {"composer-2", "composer-2-fast"}


class WorkerError(Exception):
    """An expected refusal or runtime error safe to show to the caller."""


@dataclass(frozen=True)
class Model:
    id: str
    label: str

    @property
    def command_id(self):
        # Cursor documents this exact parameter spelling. The ambiguous bare
        # Composer ID must be listed before we ask the CLI to resolve the pin.
        if self.id == "composer-2.5" and self.speed == "standard":
            return "composer-2.5[fast=false]"
        return self.id

    @property
    def base(self):
        return self.id.split("[", 1)[0].lower()

    @property
    def family(self):
        for family, prefixes in FAMILIES.items():
            if any(self.base == p or self.base.startswith(p + "-") for p in prefixes):
                return family
        return None

    @property
    def parameters(self):
        if "[" not in self.id:
            return {}
        return dict(pair.split("=") for pair in self.id.partition("[")[2][:-1].split(",") if pair)

    @property
    def tokens(self):
        return set(re.findall(r"[a-z]+", f"{self.base} {self.label}".lower()))

    @property
    def effort(self):
        for name in ("reasoning_effort", "effort"):
            if name in self.parameters:
                value = self.parameters[name]
                return value if value in EFFORTS else None
        text = re.sub(r"\bextra[ -]+high\b", "xhigh", f"{self.base} {self.label}".lower())
        levels = set(re.findall(r"[a-z]+", text)).intersection(EFFORTS)
        return levels.pop() if len(levels) == 1 else None

    @property
    def speed(self):
        text = f"{self.base} {self.label}"
        standard = bool(STANDARD_LABEL.search(text))
        fast = "fast" in re.findall(r"[a-z]+", STANDARD_LABEL.sub("", text).lower())
        if self.parameters.get("fast") == "true":
            fast = True
        standard = (standard or self.parameters.get("fast") == "false"
                    or self.id in {"composer-2.5", "composer-2.5[]"}
                    or bool(KNOWN_STANDARD.fullmatch(self.id))
                    or any(belongs_to(self.base, base) for base in FIXED_SPEED))
        if fast:
            return None if standard else "fast"
        return "standard" if standard else None

    @property
    def context(self):
        if "context" in self.parameters:
            return self.parameters["context"]
        matches = set(re.findall(r"(?<![a-z0-9])([1-9][0-9]*[km])(?![a-z0-9])",
                                 f"{self.base} {self.label}".lower()))
        return matches.pop() if len(matches) == 1 else None

    @property
    def routing(self):
        return (self.base in ALIASES_WITH_FALLBACK
                or bool(self.tokens.intersection({"auto", "router", "balance", "intelligence", "cost", "custom", "bedrock"})))

    @property
    def max_mode(self):
        lower = f"{self.base} {self.label}".lower()
        return (any(self.parameters.get(key) == "true" for key in ("max", "maxmode", "max_mode"))
                or bool(re.search(r"\bmax(?:imum)?[ -]?mode\b", lower)))

    @property
    def extended(self):
        lower = f"{self.base} {self.label}".lower()
        if re.search(r"\b(?:max(?:imum)?|long)[ -]?context\b", lower):
            return True
        context = self.context
        if not context or not CONTEXT.fullmatch(context):
            return False
        return context.endswith("m") or int(context[:-1]) >= 500


def belongs_to(variant, base):
    return variant == base or (variant.startswith(base)
                               and VARIANT_SUFFIX.fullmatch(variant[len(base):]) is not None)


def parse_catalog(output):
    models = {}
    in_catalog = False
    for raw in output.splitlines():
        line = ANSI.sub("", raw).strip()
        if line.casefold().rstrip(":") == "available models":
            in_catalog = True
        elif in_catalog and line.startswith("Tip:"):
            break
        elif in_catalog and (match := CATALOG_LINE.fullmatch(line)):
            model_id, label = match.groups()
            label = re.sub(r"(?:\s+\((?:current(?:, default)?|default)\))+$", "", label or model_id)
            if model_id in models and models[model_id].label != label:
                raise WorkerError("Cursor catalog contains conflicting entries for one model ID.")
            if len(label) <= 160 and label.isprintable():
                models[model_id] = Model(model_id, label)
    if not models:
        raise WorkerError("Cursor CLI returned no recognized model catalog. Check the CLI version and login.")
    return models


def select_model(catalog, profile, family, exact=None, effort=None, speed=None, context=None,
                 allow_extended=False):
    default = exact is None
    effort = effort if effort is not None else profile.get("effort") if default else None
    speed = speed or "standard"
    context = context if context is not None else profile.get("context") if default else None
    if exact:
        if exact not in catalog:
            raise WorkerError("The exact model ID is absent from the Cursor account catalog.")
        candidates = [catalog[exact]]
    elif "model" in profile:
        if profile["model"] not in catalog:
            raise WorkerError("The model pinned in the profile is absent from the Cursor account catalog.")
        candidates = [catalog[profile["model"]]]
    else:
        candidates = [m for m in catalog.values() if belongs_to(m.base, profile["base"])]
    candidates = [m for m in candidates if m.family == family and not m.routing and not m.max_mode
                  and (effort is None or m.effort == effort)
                  and m.speed == speed
                  and (context is None or m.context == context)
                  and (allow_extended or not m.extended)]
    if not candidates:
        raise WorkerError(
            f"No catalog entry confirms the requested {family} model, effort, {speed} speed and context. "
            "Run cursor-worker --models and select an exact, confirmed variant. No model was started."
        )
    if len(candidates) != 1:
        raise WorkerError("Multiple catalog entries match the profile. Pin an exact ID or specify a context.")
    return candidates[0]


def catalog_overview(catalog, *, family=None, latest=False):
    for group in (family,) if family else FAMILIES:
        models = [m for m in catalog.values() if m.family == group and not m.routing]
        if latest:
            models = latest_generations(models)
        yield f"{group}:"
        for model in sorted(models, key=lambda m: (generation(m), m.id), reverse=True):
            fields = [
                "effort=" + (model.effort or "?"),
                "speed=" + (model.speed or "?"),
                "context=" + (model.context or "?"),
            ]
            if model.extended:
                fields.append("extended")
            if model.max_mode:
                fields.append("max-mode")
            yield f"  {model.id}  {model.label}  [{', '.join(fields)}]"
    other = [m for m in catalog.values() if m.family is None or m.routing]
    if other and not family and not latest:
        yield "other (not selectable by this wrapper):"
        for model in sorted(other, key=lambda m: m.id):
            yield f"  {model.id}  {model.label}"


def generation(model):
    version = VERSION.search(model.base)
    return tuple(map(int, re.split(r"[.-]", version[0]))) if version else ()


def model_line(model):
    if model.family == "anthropic":
        for line in ("haiku", "sonnet", "opus", "fable"):
            if line in model.tokens:
                return line
        return model.base
    return model.family


def latest_generations(models):
    newest = {}
    for model in models:
        line = model_line(model)
        newest[line] = max(newest.get(line, ()), generation(model))
    return [model for model in models if generation(model) == newest[model_line(model)]]
