"""Materials and MDO persistence at legacy Win32 path limits."""

import json
import os

import pytest

from caelab import _file_io
from caelab.materials import evaluator, experiments, service as materials
from caelab.materials.adapters import prony_trs
from caelab.mdo import apply_transaction
from caelab.mdo.service import MDOStudyService
from test_material_service import _CustomLinearAdapter, _make_custom_study
from test_mdo_phase3_service import measured, service


@pytest.mark.parametrize("length", [246, 247, 266, 320])
@pytest.mark.parametrize("write", [
    materials._atomic_write_bytes,
    prony_trs._atomic_write_bytes,
    evaluator._atomic_write_bytes,
    experiments._atomic_write_bytes,
    apply_transaction.write_staged,
], ids=["materials", "prony", "evaluator", "experiments", "mdo"])
def test_atomic_write_at_windows_boundaries(tmp_path, monkeypatch, length, write):
    parent = tmp_path / "nested"
    target = parent / ("a" * (length - len(str(parent)) - 5) + ".bin")
    assert len(str(target)) == length
    replace = os.replace
    moves = []

    def observed_replace(source, destination):
        moves.append((source, destination))
        replace(source, destination)

    monkeypatch.setattr(_file_io.os, "replace", observed_replace)
    write(target, b"x")
    write(target, b"updated")
    # Use an independent extended-path spelling so the assertion can read the
    # actual file even when Python has no Win32 long-path opt-in.
    actual = target if os.name != "nt" else type(target)("\\\\?\\" + str(target))
    assert actual.read_bytes() == b"updated"
    assert list(actual.parent.iterdir()) == [actual]
    assert len(moves) == 2
    for source, destination in moves:
        assert source.parent == destination.parent
        assert len(source.name) <= 13
        if os.name == "nt":
            assert destination == actual


def _deep_directory(tmp_path, minimum=118):
    directory = tmp_path / ("nested_" + "x" * max(0, minimum - len(str(tmp_path)) - 8))
    directory.mkdir()
    assert len(str(directory)) >= minimum
    return directory


@pytest.mark.parametrize("legacy", [False, True])
def test_material_selection_copy_and_reopen_in_deep_tree(tmp_path, monkeypatch, legacy):
    root = _deep_directory(tmp_path)
    with monkeypatch.context() as layout:
        if legacy:
            layout.setattr(materials, "compact_hex", lambda revision: revision)
        study, _ = _make_custom_study(root, _CustomLinearAdapter(), "gasket_material.caemat.json")
        with study:
            fit = study.evaluate({"m": 3, "b": 2}, expected_revision=study.snapshot().document_revision,
                                 compute_identifiability=False)
            confirmation = study.evaluate(
                {"m": 3, "b": 2}, expected_revision=study.snapshot().document_revision,
                cache_policy="refresh", execution_phase="confirmation", compute_identifiability=False,
            )
            artifact = study.evaluation(confirmation.evaluation_id)
            reference = artifact.selection_ref
            assert len(reference.path.split("/")[1]) == (64 if legacy else 52)
            copied = root / "independent_material_copy.caemat.json"
            receipt = study.save_as(copied, expected_revision=study.snapshot().document_revision)
            assert receipt.state == "committed"
            registry = study._registry

    with materials.CalibrationStudyService.open(copied, read_only=True, registry=registry) as reopened:
        assert reopened.find_frozen_selection(fit.evaluation_id) == reference
        read_back = reopened.evaluation(confirmation.evaluation_id)
        assert read_back.assessment.assessment["holdout_status"] == "pass"
        assert reopened.snapshot().content_revision == fit.content_revision


def test_mdo_copies_native_evidence_and_reads_legacy_report(tmp_path, service):
    # A copied native receipt has a 32-character run ID below the sidecar.
    # Force it beyond MAX_PATH even when the CI checkout has a short path.
    root = _deep_directory(tmp_path, minimum=205)
    first, _ = measured(service)
    # The in-memory report uses tuples for some metadata. JSON restores lists.
    report = json.loads(json.dumps(service.analyze_sensitivity("disp"), allow_nan=False))
    saved = service.save_as(root / "independent_mdo_study.json")
    sidecar = saved.with_suffix(".mdo-data")
    assert len(str(sidecar / "runs" / first.run_id / "job.json")) > 260
    service.close()
    current, = (sidecar / "sens").iterdir()
    assert len(current.name) == 26
    reopened = MDOStudyService(service.workbench).open(saved, read_only=True)
    try:
        assert reopened.is_verified(first.point_id)
        assert reopened.sensitivity_report() == report
    finally:
        reopened.close()

    legacy = sidecar / "sensitivity"
    _file_io.io_path(legacy).mkdir()
    _file_io.io_path(current).rename(_file_io.io_path(legacy / report["experiment_id"]))
    reopened = MDOStudyService(service.workbench).open(saved, read_only=True)
    try:
        assert reopened.is_verified(first.point_id)
        assert reopened.sensitivity_report() == report
    finally:
        reopened.close()
