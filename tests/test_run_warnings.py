"""A run's warnings, read from result.json (no Qt or GDAL needed)."""

from __future__ import annotations

import json
from pathlib import Path

from slab_qgis.results import run_warnings
from slab_qgis.results.run_warnings import RunWarning
from slab_qgis.results.study import load_study

SLAB_PRO_RESULT = {
    "status": "success",
    "metrics": {"warnings": 2.0},
    "warnings": [
        {"id": "dt-above-stable", "count": 1, "message": "dt_max is too large."},
        {
            "id": "floor-strain",
            "count": 3,
            "message": "between t = 0 s and t = 2 s, ...",
            "updates": 9,
        },
    ],
}


def test_reads_the_warnings_of_a_run(tmp_path: Path) -> None:
    (tmp_path / "result.json").write_text(json.dumps(SLAB_PRO_RESULT), encoding="utf-8")
    assert run_warnings.read_warnings(tmp_path) == [
        RunWarning("dt-above-stable", 1, "dt_max is too large."),
        RunWarning("floor-strain", 3, "between t = 0 s and t = 2 s, ..."),
    ]


def test_no_list_or_a_broken_file_means_no_warnings(tmp_path: Path) -> None:
    assert run_warnings.read_warnings(tmp_path) == []  # no result.json
    (tmp_path / "result.json").write_text("{broken", encoding="utf-8")
    assert run_warnings.read_warnings(tmp_path) == []
    # an older binary / another model: no "warnings" key
    (tmp_path / "result.json").write_text(json.dumps({"status": "success"}), encoding="utf-8")
    assert run_warnings.read_warnings(tmp_path) == []
    assert run_warnings.warnings_from_result({"warnings": "oops"}) == []
    # entries without an id are skipped, a bad count reads as 1
    assert run_warnings.warnings_from_result(
        {"warnings": [{"message": "no id"}, {"id": "x", "count": "many"}, 3]}
    ) == [RunWarning("x", 1, "")]


def test_descriptions() -> None:
    found = run_warnings.warnings_from_result(SLAB_PRO_RESULT)
    assert run_warnings.describe([]) == ""
    assert run_warnings.describe(found[:1]) == "1 warning: dt-above-stable"
    assert run_warnings.describe(found) == "2 warnings: dt-above-stable, floor-strain"
    counts = run_warnings.tally([found, found[1:], []])
    assert counts == {"floor-strain": 2, "dt-above-stable": 1}  # runs per id, most first
    assert run_warnings.describe_tally(counts) == "floor-strain (2), dt-above-stable (1)"


def test_find_log(tmp_path: Path) -> None:
    assert run_warnings.find_log(tmp_path) is None
    (tmp_path / "slab_pro_log.txt").write_text("log", encoding="utf-8")
    assert run_warnings.find_log(tmp_path) == str(tmp_path / "slab_pro_log.txt")


def test_study_counts_runs_with_warnings(tmp_path: Path) -> None:
    runs = []
    for i, result in enumerate((SLAB_PRO_RESULT, {"status": "success"}), start=1):
        run = tmp_path / f"p_{i:06d}"
        run.mkdir()
        (run / "result.json").write_text(json.dumps(result), encoding="utf-8")
        runs.append({"run_id": run.name, "status": "success", "dir": str(run)})
    (tmp_path / "runs.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")
    summary = load_study(tmp_path)
    assert summary.n_with_warnings == 1
    assert summary.warning_tally() == {"dt-above-stable": 1, "floor-strain": 1}
    assert [w.id for w in summary.runs[0].warnings()] == ["dt-above-stable", "floor-strain"]
    assert summary.runs[1].warnings() == []
