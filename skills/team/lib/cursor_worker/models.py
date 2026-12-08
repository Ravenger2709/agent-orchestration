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
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_LABELS = {
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
}
SPEEDS = ("standard", "fast")
BASE_ID = r"[a-z0-9][a-z0-9._-]{0,95}"
VARIANT = r"(?:\[(?:[a-z][a-z_]*=[a-z0-9.]+(?:,[a-z][a-z_]*=[a-z0-9.]+)*)?\])?"
MODEL_ID = re.compile(BASE_ID + VARIANT, re.IGNORECASE | re.ASCII)
CONTEXT = re.compile(r"[1-9][0-9]{0,5}[km]", re.ASCII)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
INVISIBLE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
CATALOG_LINE = re.compile(rf"\s*({BASE_ID}{VARIANT})(?:\s+-\s+(\S.*))?\s*", re.I | re.ASCII)
# These pinned models have no separate Fast tier in the Cursor model reference.
FIXED_SPEED = ("claude-haiku-5-5", "gemini-3.8-flash")
VERSION = re.compile(r"(?<![a-z0-9])\d+(?:[.-]\d+)*(?![a-z0-9])")
# Exact legacy variants identified in the Cursor model docs and staff guidance.
KNOWN_STANDARD = re.compile(
    r"grok-4\.7-(?:low|medium|high|xhigh)|gpt-5\.6-luna(?:-(?:minimal|low|medium|high|xhigh))?"
)
VARIANT_TOKEN = r"-(?:none|minimal|low|medium|high|extra-high|xhigh|max|fast|standard|thinking|context|[1-9][0-9]*[km])"
VARIANT_SUFFIX = re.compile(rf"(?:{VARIANT_TOKEN})+")
TRAILING_VARIANT = re.compile(rf"{VARIANT_TOKEN}$")
STANDARD_LABEL = re.compile(r"\b(?:standard|non[ -]fast)\b", re.I)
NO_THINKING_LABEL = re.compile(r"\bno[ -]thinking\b", re.I)
ALIASES_WITH_FALLBACK = {"composer-2", "composer-2-fast"}


class WorkerError(Exception):
    """An expected refusal or runtime error safe to show to the caller."""


def clean_display(value):
    return INVISIBLE.sub("", value).strip()


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    catalog_speed: str | None = None
    catalog_extended: bool | None = None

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
    def root(self):
        stem = self.base
        while True:
            stripped = TRAILING_VARIANT.sub("", stem)
            if stripped == stem:
                return stem
            stem = stripped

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
    def _speed_flags(self):
        text = f"{self.base} {self.label}"
        standard = bool(STANDARD_LABEL.search(text))
        fast = "fast" in re.findall(r"[a-z]+", STANDARD_LABEL.sub("", text).lower())
        if self.parameters.get("fast") == "true":
            fast = True
        standard = (standard or self.parameters.get("fast") == "false"
                    or self.id in {"composer-2.5", "composer-2.5[]"}
                    or bool(KNOWN_STANDARD.fullmatch(self.id))
                    or any(belongs_to(self.base, base) for base in FIXED_SPEED))
        return standard, fast

    @property
    def speed(self):
        standard, fast = self._speed_flags
        if fast:
            return None if standard else "fast"
        if standard:
            return "standard"
        return self.catalog_speed

    @property
    def context(self):
        if "context" in self.parameters:
            return self.parameters["context"]
        matches = set(re.findall(r"(?<![a-z0-9])([1-9][0-9]*[km])(?![a-z0-9])",
                                 f"{self.base} {self.label}".lower()))
        return matches.pop() if len(matches) == 1 else None

    @property
    def thinking(self):
        if NO_THINKING_LABEL.search(self.label):
            return False
        return "thinking" in re.findall(r"[a-z]+", f"{self.base} {self.label}".lower())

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
    def _explicit_extended(self):
        lower = f"{self.base} {self.label}".lower()
        if re.search(r"\b(?:max(?:imum)?|long)[ -]?context\b", lower):
            return True
        if "context" in self.parameters:
            ctx = self.parameters["context"]
            return bool(CONTEXT.fullmatch(ctx) and (ctx.endswith("m") or int(ctx[:-1]) >= 500))
        return False

    @property
    def _large_context(self):
        context = self.context
        if not context or not CONTEXT.fullmatch(context):
            return False
        return context.endswith("m") or int(context[:-1]) >= 500

    @property
    def extended(self):
        if self.catalog_extended is not None:
            return self.catalog_extended
        return self._explicit_extended or self._large_context


def belongs_to(variant, base):
    return variant == base or (variant.startswith(base)
                               and VARIANT_SUFFIX.fullmatch(variant[len(base):]) is not None)


def _param_key(model):
    return model.base, frozenset((k, v) for k, v in model.parameters.items() if k != "fast")


def _enrich_catalog(models):
    fast_ids = set()
    fast_roots = set()
    fast_root_efforts = set()
    fast_params = set()
    non_large_roots = set()

    for mid, model in models.items():
        if model.speed == "fast":
            fast_ids.add(mid)
            fast_roots.add(model.root)
            if model.effort is not None:
                fast_root_efforts.add((model.root, model.effort))
            if model.parameters.get("fast") == "true":
                fast_params.add(_param_key(model))
        if not model._explicit_extended and not model._large_context:
            non_large_roots.add(model.root)

    enriched = {}
    for mid, model in models.items():
        standard, fast = model._speed_flags
        inferred_speed = None
        if not standard and not fast and not model.routing and not model.max_mode:
            has_fast_twin = (
                f"{mid}-fast" in fast_ids
                or ("[" in mid and _param_key(model) in fast_params)
            )
            no_fast_tier = model.root not in fast_roots
            unique_effort_tier = (
                model.base != model.root
                and model.effort is not None
                and (model.root, model.effort) not in fast_root_efforts
            )
            if has_fast_twin or no_fast_tier or unique_effort_tier:
                inferred_speed = "standard"
        inferred_extended = (
            model._explicit_extended
            or (model._large_context and model.root in non_large_roots)
        )
        enriched[mid] = Model(
            model.id,
            model.label,
            catalog_speed=inferred_speed,
            catalog_extended=inferred_extended,
        )
    return enriched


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
            label = clean_display(label)
            if model_id in models and models[model_id].label != label:
                raise WorkerError("Cursor catalog contains conflicting entries for one model ID.")
            if label and len(label) <= 160 and label.isprintable():
                models[model_id] = Model(model_id, label)
    if not models:
        raise WorkerError("Cursor CLI returned no recognized model catalog. Check the CLI version and login.")
    return _enrich_catalog(models)


def _validate_single(model, family, effort, speed, context, allow_extended):
    if model.routing:
        raise WorkerError(
            f"Model '{model.id}' uses automatic routing/fallback and is blocked by cursor-worker. No model was started."
        )
    if model.max_mode:
        raise WorkerError(
            f"Model '{model.id}' enables Max Mode and is blocked by cursor-worker. No model was started."
        )
    if model.family != family:
        if model.family:
            raise WorkerError(
                f"Model '{model.id}' belongs to family '{model.family}', not '{family}'. "
                f"Pass --family {model.family} only if authorized. No model was started."
            )
        raise WorkerError(
            f"Model '{model.id}' is not in any supported family ({', '.join(FAMILIES)}). No model was started."
        )
    if effort is not None and model.effort != effort:
        raise WorkerError(
            f"Model '{model.id}' has effort={model.effort or '?'}, which does not match --effort {effort}. "
            "No model was started."
        )
    if model.speed != speed:
        if model.speed == "fast" and speed == "standard":
            raise WorkerError(
                f"Model '{model.id}' is a Fast variant (speed=fast). "
                "Pass --speed fast explicitly to allow Fast mode. No model was started."
            )
        if model.speed is None:
            raise WorkerError(
                f"Model '{model.id}' has an unconfirmed speed tier (speed=?) and cannot be started safely. "
                "No model was started."
            )
        raise WorkerError(
            f"Model '{model.id}' has speed={model.speed}, which does not match --speed {speed}. No model was started."
        )
    if context is not None and model.context != context:
        raise WorkerError(
            f"Model '{model.id}' has context={model.context or '?'}, which does not match --context {context}. "
            "No model was started."
        )
    if not allow_extended and model.extended:
        hint = f"--context {model.context}" if model.context else "an explicit --model"
        raise WorkerError(
            f"Model '{model.id}' uses extended context ({model.context or 'extended'}). "
            f"Pass {hint} explicitly if intended. No model was started."
        )
    return model


def select_model(catalog, profile, family, exact=None, effort=None, speed=None, context=None,
                 allow_extended=False):
    default = exact is None
    effort = effort if effort is not None else profile.get("effort") if default else None
    speed = speed or "standard"
    context = context if context is not None else profile.get("context") if default else None
    if exact:
        if exact not in catalog:
            raise WorkerError(
                f"Model '{exact}' is absent from the Cursor account catalog. "
                "Run cursor-worker --models to inspect available IDs. No model was started."
            )
        return _validate_single(catalog[exact], family, effort, speed, context, allow_extended)
    if "model" in profile:
        if profile["model"] not in catalog:
            raise WorkerError(
                f"Model '{profile['model']}' pinned in the profile is absent from the Cursor account catalog. "
                "No model was started."
            )
        return _validate_single(catalog[profile["model"]], family, effort, speed, context, allow_extended)

    candidates = [m for m in catalog.values() if belongs_to(m.base, profile["base"])]
    candidates = [m for m in candidates if m.family == family and not m.routing and not m.max_mode
                  and (effort is None or m.effort == effort)
                  and m.speed == speed
                  and (context is None or m.context == context)
                  and (allow_extended or not m.extended)]
    if len(candidates) > 1 and "thinking" not in re.findall(r"[a-z]+", profile["base"].lower()):
        non_thinking = [m for m in candidates if not m.thinking]
        if len(non_thinking) == 1:
            candidates = non_thinking
    if not candidates:
        raise WorkerError(
            f"No catalog entry confirms the requested {family} model, effort, {speed} speed and context. "
            "Run cursor-worker --models and select an exact, confirmed variant. No model was started."
        )
    if len(candidates) != 1:
        ids = ", ".join(sorted(m.id for m in candidates))
        raise WorkerError(
            f"Multiple catalog entries match the profile ({ids}). Pin an exact ID or specify a context. No model was started."
        )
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
            if model.thinking:
                fields.append("thinking")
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
    stem = model.root
    if stem.startswith("cursor-"):
        stem = stem[len("cursor-"):]
    parts = [part for part in re.split(r"[-.]+", VERSION.sub("", stem)) if part]
    return (model.family, "-".join(parts) or stem)


def latest_generations(models):
    newest = {}
    for model in models:
        line = model_line(model)
        newest[line] = max(newest.get(line, ()), generation(model))
    return [model for model in models if generation(model) == newest[model_line(model)]]


def _collapse_spaces(value):
    return " ".join(value.split())


def context_size(value):
    if not value or not CONTEXT.fullmatch(value):
        return None
    multiplier = 1_000_000 if value.endswith("m") else 1_000
    return int(value[:-1]) * multiplier


def extract_context(text):
    matches = set(re.findall(r"(?<![a-z0-9])([1-9][0-9]*[km])(?![a-z0-9])", text.lower()))
    return matches.pop() if len(matches) == 1 else None


def strip_context(text):
    return _collapse_spaces(re.sub(r"(?<![a-z0-9])[1-9][0-9]*[km](?![a-z0-9])", "", text, flags=re.I))


def display_aliases(model):
    """Return normalized display names Cursor CLI may emit in system/init for this variant."""
    base_label = _collapse_spaces(clean_display(model.label))
    variants = {base_label}
    # Cursor's format-param-summary may omit native context or clamp 1M to non-MaxMode context (e.g. 300K).
    if model.context:
        ctx_pat = re.compile(rf"(?<![a-z0-9]){re.escape(model.context)}(?![a-z0-9])", re.I)
        for text in list(variants):
            stripped = _collapse_spaces(ctx_pat.sub("", text))
            if stripped:
                variants.add(stripped)
    # Parameterized runtime names may omit parenthetical notes like "(NO ZDR)".
    for text in list(variants):
        stripped = _collapse_spaces(re.sub(r"\s*\([^)]*\)", "", text))
        if stripped:
            variants.add(stripped)
    # Catalog labels sometimes omit the default effort while runtime format-param-summary includes it.
    effort_label = EFFORT_LABELS.get(model.effort)
    if effort_label:
        effort_pat = re.compile(rf"\b{re.escape(effort_label)}\b", re.I)
        for text in list(variants):
            if effort_pat.search(text):
                continue
            suffix_match = re.search(r"(\s+(?:No Thinking|Thinking|Fast)(?:\s+\([^)]*\))?|\s+\([^)]*\))+$", text, re.I)
            if suffix_match:
                head = text[:suffix_match.start()].rstrip()
                tail = text[suffix_match.start():].lstrip()
                variants.add(_collapse_spaces(f"{head} {effort_label} {tail}"))
            else:
                variants.add(_collapse_spaces(f"{text} {effort_label}"))
    return {item.casefold() for item in variants if item}


def confirmed_display_names(catalog, model):
    """Keep only display aliases unique to this model across the whole account catalog."""
    counts = {}
    for entry in catalog.values():
        for alias in display_aliases(entry):
            counts[alias] = counts.get(alias, 0) + 1
    return {alias for alias in display_aliases(model) if counts.get(alias) == 1}
