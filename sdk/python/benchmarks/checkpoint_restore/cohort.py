"""Synchronous cohort measurement shared by SDK and node adapters."""

import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any


def percentiles(values: Sequence[float]) -> list[float]:
    """Nearest ranks. A stage with no correct results has no latency sample."""
    data = sorted(values)
    if not data:
        return []
    return [round(data[math.ceil(len(data) * q / 100) - 1], 3) for q in (50, 95, 99)]


def parent_indices(sources: int, children: int) -> list[int]:
    """Index the explicit source array before releasing any children."""
    if not 1 <= sources <= children or children % sources:
        raise ValueError("each source must have the same positive fanout")
    return [i // (children // sources) for i in range(children)]


def cohort(
    stage: str,
    count: int,
    operation: Callable[[int], dict[str, Any] | None],
    *,
    prepare_workers: int | None = None,
    barrier_timeout: float = 40,
) -> dict[str, Any]:
    """Collect all outcomes, including failures. Never retry a mutation.

    A smaller pool is reserved for untimed setup and cleanup. The barrier
    action records wall time after all workers arrive and before release.
    Request durations and batch wall time use the driver's monotonic clock.
    UTC timestamps allow external samplers to bracket the batch.
    """
    if count < 1 or (prepare_workers is not None and prepare_workers < 1):
        raise ValueError("worker count must be positive")
    begin = time.time()
    released = time.monotonic()

    def release() -> None:
        nonlocal begin, released
        begin = time.time()
        released = time.monotonic()

    gate = None if prepare_workers else threading.Barrier(count, action=release)

    def attempt(index: int) -> dict[str, Any]:
        if gate is not None:
            try:
                gate.wait(timeout=barrier_timeout)
            except threading.BrokenBarrierError:
                return dict(i=index, sent=False, ok=False, error="barrier_timeout")
        start = time.monotonic()
        try:
            row = dict(operation(index) or {})
            # A native API may report failure without raising an exception.
            row["ok"] = row.get("ok", True) is True
        except Exception as exc:
            # Remote exception messages may include request headers or payloads.
            row = dict(ok=False, error=type(exc).__name__)
        row.update(i=index, sent=True, start=start, end=time.monotonic())
        return row

    with ThreadPoolExecutor(max_workers=prepare_workers or count) as pool:
        rows = list(pool.map(attempt, range(count)))
    sent = [row for row in rows if row["sent"]]
    valid = [row for row in sent if row["ok"]]
    elapsed = [1000 * (row["end"] - row["start"]) for row in valid]
    wall = max((row["end"] for row in sent), default=time.monotonic()) - released
    return {
        "stage": stage,
        "planned": count,
        "sent": len(sent),
        "ok": len(valid),
        "summary": [len(valid), percentiles(elapsed), round(wall, 6)],
        "goodput": len(valid) / wall if wall > 0 else 0,
        "begin": begin,
        "stamp": time.time(),
        "released": released,
        "barrier": gate is not None,
        "rows": rows,
    }
