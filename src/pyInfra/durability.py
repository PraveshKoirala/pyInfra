"""Durability mode constants used across pyInfra."""

MEMORY = "memory"
EVENTUAL = "eventual"
STRICT = "strict"

VALID_DURABILITY = {MEMORY, EVENTUAL, STRICT}


def normalize_durability(value: str | None, default: str) -> str:
    """Return a known durability value or raise a clear error."""
    durability = default if value is None else value
    if durability not in VALID_DURABILITY:
        choices = ", ".join(sorted(VALID_DURABILITY))
        raise ValueError(f"Unknown durability {durability!r}. Expected one of: {choices}.")
    return durability
