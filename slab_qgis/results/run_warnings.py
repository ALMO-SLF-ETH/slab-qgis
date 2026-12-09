"""A run's warnings, read from its ``result.json``.

A model that reports warnings (problems that did not stop the run, e.g. Slab-Pro's numerical
floors) lists them in ``result.json`` under ``warnings``: one entry per warning id, with how often
it was reported and its first message. A model or an older binary that reports none simply has no
such list, which reads as "no warnings". Kept free of GDAL/Qt, like :mod:`.study`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RESULT_FILENAME = "result.json"


@dataclass(frozen=True)
class RunWarning:
    """One warning id as a run reported it."""

    id: str
    count: int = 1
    message: str = ""


def warnings_from_result(data: Any) -> list[RunWarning]:
    """The warnings in a parsed ``result.json`` (``[]`` if it lists none or is malformed)."""
    raw = data.get("warnings") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    found: list[RunWarning] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        try:
            count = max(1, int(item.get("count", 1)))
        except (TypeError, ValueError):
            count = 1
        found.append(RunWarning(str(item["id"]), count, str(item.get("message") or "")))
    return found


def read_warnings(output_dir: str | Path) -> list[RunWarning]:
    """The warnings of the run in ``output_dir`` (``[]`` if its ``result.json`` is missing)."""
    with contextlib.suppress(OSError, ValueError):
        data = json.loads((Path(output_dir) / RESULT_FILENAME).read_text(encoding="utf-8"))
        return warnings_from_result(data)
    return []


def describe(warnings: list[RunWarning]) -> str:
    """A one-line description, e.g. ``2 warnings: dt-above-stable, floor-strain``."""
    if not warnings:
        return ""
    noun = "warning" if len(warnings) == 1 else "warnings"
    return f"{len(warnings)} {noun}: " + ", ".join(w.id for w in warnings)


def tally(runs: Iterable[list[RunWarning]]) -> dict[str, int]:
    """For each warning id, the number of runs that reported it, most frequent first."""
    counts: dict[str, int] = {}
    for warnings in runs:
        for wid in {w.id for w in warnings}:
            counts[wid] = counts.get(wid, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def describe_tally(counts: dict[str, int]) -> str:
    """``floor-strain (7), dt-above-stable (2)``: the number of runs per id."""
    return ", ".join(f"{wid} ({n})" for wid, n in counts.items())


def find_log(output_dir: str | Path) -> str | None:
    """The model's log file in a run folder (a ``*log*.txt`` file), or ``None``."""
    with contextlib.suppress(OSError):
        for path in sorted(Path(output_dir).glob("*log*.txt")):
            if path.is_file():
                return str(path)
    return None


__all__ = [
    "RunWarning",
    "describe",
    "describe_tally",
    "find_log",
    "read_warnings",
    "tally",
    "warnings_from_result",
]
