"""Fail closed on missing evidence. Paired batches, never individual children."""

import math
from collections.abc import Sequence


def compare(
    pairs: Sequence[tuple[float, float]],
    *,
    margin: float = 0.05,
    confidence: float = 0.95,
) -> dict:
    """Exact two-sided sign interval for the median relative change in cost.

    Use after matching conditions, checking integrity, and external A/A controls.
    The caller supplies one positive baseline and one candidate per independent
    batch pair. An exact zero baseline requires an absolute gate, e.g. zero PUT.
    """
    if margin < 0 or not math.isfinite(margin) or not 0 < confidence < 1:
        raise ValueError("invalid comparison policy")
    changes = []
    for base, candidate in pairs:
        if not (base > 0 and candidate >= 0 and math.isfinite(base + candidate)):
            raise ValueError("invalid cost or undefined relative change")
        change = (candidate - base) / base
        if not math.isfinite(change):
            raise ValueError("relative change overflow")
        changes.append(change)
    changes.sort()
    n = len(changes)
    result = {"pairs": n, "status": "inconclusive"}
    mass = 0
    for k in range(n // 2):
        mass += math.comb(n, k)
        if 2 * mass / 2**n > 1 - confidence:
            break
        low, high = changes[k], changes[-k - 1]
        result.update(low=low, high=high, coverage=1 - 2 * mass / 2**n)
        if high <= margin or math.isclose(high, margin, rel_tol=1e-12):
            result["status"] = "pass"
        elif low > margin:
            result["status"] = "regression"
    return result


def zero_writes(windows: Sequence[dict[str, int]]) -> str:
    """Require complete, non-resetting counter deltas for both views per phase."""
    if not windows:
        return "inconclusive"
    required = {
        "put_count",
        "put_bytes",
        "compact_count",
        "compact_bytes",
        "fuse_write_count",
        "fuse_write_bytes",
        "mutations",
    }
    missing = False
    for window in windows:
        for view in ("ro", "rw"):
            for key in required:
                value = window.get(f"{view}.{key}")
                if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                    missing = True
                elif value:
                    return "fail"
    return "inconclusive" if missing else "pass"
