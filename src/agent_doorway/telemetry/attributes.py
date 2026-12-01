"""Values that may become metric labels. Labels must come from bounded sets: a client-chosen
string as a label would let one client create unlimited time series."""

from collections.abc import Collection

OTHER = "other"


def status_class(code: int) -> str:
    return f"{code // 100}xx"


def bounded(value: str | None, allowed: Collection[str]) -> str:
    """``value`` when it is one of ``allowed``, otherwise ``"other"``."""
    return value if value is not None and value in allowed else OTHER
