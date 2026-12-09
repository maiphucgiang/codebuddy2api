"""Resolve upstream token aliases without counting the same tokens twice."""

_CACHE_ALIASES = {
    "cached_tokens": ("cache_read_tokens", "cache_read_input_tokens", "cached_tokens", "cache", "prompt_cache_hit_tokens"),
    "cache_write_tokens": ("cache_creation_tokens", "cache_creation_input_tokens", "prompt_cache_write_tokens"),
}
_ROUND_ALIASES = {
    **_CACHE_ALIASES,
    "input_tokens": ("prompt_tokens", "input_tokens"),
    "output_tokens": ("completion_tokens", "output_tokens"),
}


def token_fields(usage: dict, *, cache_only=False):
    """Yield each reported alias with its category and original field location."""
    aliases = _CACHE_ALIASES if cache_only else _ROUND_ALIASES
    for category, names in aliases.items():
        for name in names:
            if name in usage:
                yield category, usage, name
    for parent in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(parent)
        if isinstance(details, dict):
            for category in _CACHE_ALIASES:
                if category in details:
                    yield category, details, category


def token_counts(usage: dict, *, cache_only=False) -> dict[str, int]:
    """Take the largest valid count per category because some upstream aliases stay at zero."""
    result = {}
    for category, fields, name in token_fields(usage, cache_only=cache_only):
        value = fields[name]
        if type(value) is int and 0 <= value <= 10**18:
            result[category] = max(result.get(category, 0), value)
    return result


def cache_details(usage: dict) -> dict[str, int]:
    return token_counts(usage, cache_only=True)
