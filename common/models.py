"""Harness and model definitions."""

HARNESS_NAMES = {
    "claude": "Claude Code",
    "codex": "Codex",
    "grok": "Grok",
    "cursor": "Cursor",
    "agy": "Antigravity",
    "gemini": "Gemini",
    "opencode": "OpenCode",
    "copilot": "Copilot",
    "kimi": "Kimi",
    "qwen": "Qwen",
}

# Substrings of model names each harness ships with. A model outside the list
# is "cross": the harness is running someone else's model.
NATIVE_MODELS = {
    "claude": ("opus", "sonnet", "haiku", "fable", "claude"),
    "codex": ("gpt", "codex", "o3", "o4"),
    "grok": ("grok",),
    "gemini": ("gemini",),
    "agy": ("gemini",),
    "cursor": ("composer", "cursor"),
}


def harness_name(kind):
    return HARNESS_NAMES.get(kind, kind.capitalize())


def model_display_name(model_id, available=None):
    if not model_id:
        return ""
    if available and isinstance(available, list):
        for m in available:
            if m.get("id") == model_id:
                return m.get("name") or model_id
        return model_id
    try:
        import infer
        for m in infer.available_models():
            if m.get("id") == model_id:
                return m.get("name") or model_id
    except Exception:
        pass
    return model_id


def is_cross_model(kind, model):
    natives = NATIVE_MODELS.get(kind)
    if not model or natives is None:
        return False
    lowered = model.lower()
    return not any(n in lowered for n in natives)
