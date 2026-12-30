"""WP-2A receipt, raw reader, evidence and cancellation contracts."""

import json
import math
import os
import sys
import threading
from dataclasses import asdict, replace
from types import MappingProxyType

import numpy as np
import pytest

from caelab import jobs
from caelab.connections import LaunchRequest, ProgramSpec, ProgramStatus
from caelab.native import adapter, results
from caelab.native.evidence import capture_run_evidence
from caelab.native.run_store import (ACTIVE_STATES, LOOP_STATES, PARSE_STATES, LoopStateRecord,
                                     NativeRun, RunStore, canonical_parse_state)
from caelab.project import FileReference, file_revision
from caelab.result_summary import (DEFAULT_NONFINITE_LOCATION_LIMIT, NonfiniteAudit,
                                   classify_numerical_state, extract_result_nonfinite_audit,
                                   finite_summary, inspect_nonfinite, is_auto_adoptable, merge_nonfinite_audits)
from caelab.solvers import calculix
from test_native_results import _field, _geometry
from timeout_helpers import scaled_timeout


def test_nested_numeric_leaves_paths_and_bounded_audit():
    raw = MappingProxyType({"x": math.nan, "y": [(math.inf, -math.inf)],
                            "ok": [True, False, 1, 10**1000, 0.0, "NaN", None]})
    audit = inspect_nonfinite(raw, prefix="result")
    assert audit.has_nan and audit.has_inf and audit.total_count == 3
    assert audit.to_dict() == {
        "nan_count": 1, "inf_count": 2, "truncated": False,
        "locations": [{"path": "result.x", "kind": "nan"},
                      {"path": "result.y[0][0]", "kind": "pos_inf"},
                      {"path": "result.y[0][1]", "kind": "neg_inf"}],
    }
    assert inspect_nonfinite(math.nan).locations == [{"path": "$", "kind": "nan"}]
    limited = inspect_nonfinite(raw, max_locations=1)
    assert limited.truncated and len(limited.locations) == 1 and limited.total_count == 3
    assert inspect_nonfinite(math.inf, max_locations=0) == NonfiniteAudit(inf_count=1, truncated=True)
    assert finite_summary({"x": math.nan, "y": [math.inf, -math.inf]}) == {"x": None, "y": [None, None]}
    assert math.isnan(raw["x"])


def test_real_scalars_and_non_builtin_integer_overflow():
    class LargeInt(int):
        pass

    raw = [np.float32("nan"), np.float32("-inf"), np.int64(7), np.float32(1.5)]
    audit = inspect_nonfinite([*raw, LargeInt(10**1000)])
    assert (audit.nan_count, audit.inf_count) == (1, 1)
    assert finite_summary(raw) == [None, None, 7, 1.5]
    json.dumps(finite_summary(raw), allow_nan=False)


def test_merge_counts_defensively_and_preserve_source_truncation():
    first = inspect_nonfinite({"x": math.nan})
    second = inspect_nonfinite([math.inf, -math.inf], max_locations=1)
    merged = merge_nonfinite_audits(first, second.to_dict(), {"nan_count": True, "inf_count": -1},
                                    {"nan_count": 1.5, "inf_count": "2"})
    assert merged == NonfiniteAudit(1, 2, first.locations + second.locations, True)
    capped = merge_nonfinite_audits(first, first.to_dict(), max_locations=1)
    assert capped == NonfiniteAudit(2, 0, first.locations, True)
    capped.locations[0]["path"] = "changed"
    assert first.locations[0]["path"] == "x"


@pytest.mark.parametrize("values,state,kinds", [
    ([math.nan], "invalid_nan", ["nan"]),
    ([math.inf], "invalid_inf", ["pos_inf"]),
    ([-math.inf], "invalid_inf", ["neg_inf"]),
    ([math.inf, math.nan], "invalid_nan", ["pos_inf", "nan"]),
])
def test_raw_invalidity_precedes_processing_parsing_and_missing_paths(values, state, kinds):
    raw = {"summary": {"x": values}}
    actual, audit = classify_numerical_state(raw, process_state="running", parse_state="failed",
                                             required_paths=("summary.absent",))
    assert actual == state
    assert audit.nan_count == kinds.count("nan") and audit.inf_count == len(kinds) - audit.nan_count
    assert audit.locations == [{"path": f"summary.x[{i}]", "kind": kind} for i, kind in enumerate(kinds)]
    assert finite_summary(raw) == {"summary": {"x": [None] * len(values)}}


@pytest.mark.parametrize("path,expected", [
    ("frames[0].summary.max_displacement", "valid"),
    ("frames.0.summary.max_displacement", "valid"),
    ("frames[1].summary.max_displacement", "missing"),
    ("frames[0].summary.absent", "missing"),
    ("summary.max_displacement", "missing"),
])
def test_required_path_distinguishes_zero_null_and_absence(path, expected):
    raw = {"frames": [{"summary": {"max_displacement": 0}}], "summary": {"max_displacement": None}}
    assert classify_numerical_state(raw, parse_state="parsed", required_paths=(path,)) == (expected, NonfiniteAudit())


@pytest.mark.parametrize("raw,state", [
    (None, "missing"), ({}, "missing"), ({"summary": {}}, "missing"),
    ({"frames": 1}, "missing"), ({"summary": {"count": 0}}, "missing"),
    ({"summary": {"mesh_node_count": 100}}, "missing"),
    ({"summary": {"count": 5, "kode": 1, "pvd_timestep": 2, "value": 3}}, "missing"),
    ({"frames": [{"fields": [{"name": "DISP"}]}]}, "missing"),
    ({"frames": [{"fields": [{"name": "STRESS", "values": [0.0]}]}]}, "valid"),
    ({"frames": [], "summary": {"success": True, "displacement_node_count": 0, "mesh_node_count": 0}}, "missing"),
    ({"frames": [{"fields": [{"name": "DISP"}]}, {"fields": [], "summary": {"max_displacement": None}}]}, "missing"),
    ({"summary": {"reaction_totals": {"fx": 0.0}}}, "valid"),
    ({"summary": {"max_displacement": 0.0}}, "valid"),
    ({"frames": [], "dat": {"sets": {"TIP": {"total_force": [0, 1, 2]}}}}, "valid"),
])
def test_classification_requires_payload(raw, state):
    assert classify_numerical_state(raw, parse_state="readable") == (state, NonfiniteAudit())


@pytest.mark.parametrize("component,expected", [
    ({"finite_count": 0, "minimum": None, "maximum": None}, "missing"),
    ({"finite_count": True, "minimum": False}, "missing"),
    ({"finite_count": 2}, "valid"),
    ({"minimum": 0.0}, "valid"),
    ({"maximum": -5}, "valid"),
])
def test_last_frame_requires_finite_component_data(component, expected):
    field = {"name": "STRESS", "coverage": {"record_count": 100},
             "summary": {"components": [component]}}
    raw = {"frames": [{"summary": {"max_displacement": 1}}, {"fields": [field]}]}
    assert classify_numerical_state(raw, parse_state="readable")[0] == expected


def test_active_and_unreadable_precedence():
    raw = {"summary": {"load": 1}}
    for process in ("queued", "preparing", "running", "cancel_requested"):
        assert classify_numerical_state(raw, process_state=process, parse_state="missing")[0] == "not_run"
    for parse in ("unparsed", "not_run", "reading"):
        assert classify_numerical_state(None, parse_state=parse)[0] == "not_run"
    for parse in ("missing", "failed", "parse_failed", "partial", "unsupported"):
        assert classify_numerical_state(raw, parse_state=parse)[0] == "missing"


def test_legacy_hints_only_apply_without_direct_or_recorded_audit():
    frame = {"summary": {"displacement_norm_overflow_count": 2}, "fields": []}
    raw = {"frames": [frame]}
    state, audit = classify_numerical_state(raw, parse_state="partial")
    assert state == "invalid_inf" and audit.inf_count == 2
    assert audit.locations == [{"path": "frames[0].summary.displacement_norm_overflow", "kind": "inf_overflow"}]
    frame["fields"].append({"name": "DISP", "coverage": {"nonfinite_node_ids": [10, 11, 12]}})
    state, audit = classify_numerical_state(raw, parse_state="partial")
    assert state == "invalid_nan" and (audit.nan_count, audit.inf_count) == (3, 2)
    assert audit.locations[1] == {"path": "frames[0].fields[DISP].nonfinite_node_ids", "kind": "nonfinite_unknown"}
    assert extract_result_nonfinite_audit({**raw, "x": math.inf}).total_count == 1
    raw["dat"] = {"numerical_audit": NonfiniteAudit(inf_count=4).to_dict()}
    assert extract_result_nonfinite_audit(raw) == NonfiniteAudit(inf_count=4)
    raw["numerical_audit"] = NonfiniteAudit().to_dict()
    assert extract_result_nonfinite_audit(raw).total_count == 0
    raw["numerical_audit"]["inf_count"] = 1
    combined = extract_result_nonfinite_audit({**raw, "x": math.nan})
    assert (combined.nan_count, combined.inf_count) == (1, 1)


def _read_frd(folder, *fields):
    (folder / "model.frd").write_text(_geometry() + "".join(fields) + " 9999\n", encoding="ascii")
    result = results.collect_results(folder)
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize("stress_only", [True, False])
def test_real_frd_with_or_without_displacement(tmp_path, stress_only):
    nodes = (40, 10, 90, 25)
    if stress_only:
        field = _field([(node, [1.0]) for node in nodes], name="STRESS", components=[("SXX", 4, 1, 1, 0)])
    else:
        field = _field([(node, [3, 4, 0]) for node in nodes])
    result = _read_frd(tmp_path, field)
    assert result["status"] == "readable"
    assert result["summary"]["max_displacement"] == (None if stress_only else 5.0)
    assert classify_numerical_state(result, parse_state=result["status"]) == ("valid", NonfiniteAudit())


@pytest.mark.parametrize("first,second,state,nan,inf,kinds", [
    ([math.nan, 0, 0], [0, 0, 0], "invalid_nan", 1, 0, ["nan"]),
    ([math.inf, -math.inf, 0], [0, 0, 0], "invalid_inf", 0, 2, ["pos_inf", "neg_inf"]),
    ([0, 0, 0], [1.7e308] * 3, "invalid_inf", 0, 1, ["inf_overflow"]),
    ([math.nan, 0, 0], [1.7e308] * 3, "invalid_nan", 1, 1, ["nan", "inf_overflow"]),
])
def test_real_frd_counts_components_and_overflow_once(tmp_path, first, second, state, nan, inf, kinds):
    rows = [(40, first), (10, second), (90, [3, 4, 0]), (25, [0, 0, 0])]
    result = _read_frd(tmp_path, _field(rows))
    assert result["status"] == "partial" and result["summary"]["max_displacement"] == 5
    actual, audit = classify_numerical_state(result, parse_state=result["status"])
    assert actual == state and (audit.nan_count, audit.inf_count) == (nan, inf)
    assert audit.to_dict() == result["numerical_audit"]
    assert [item["kind"] for item in audit.locations] == kinds
    field = result["frames"][0]["fields"][0]
    if nan or math.isinf(first[0]):
        assert field["coverage"]["nonfinite_node_ids"] == [40]
        assert field["numerical_audit"]["locations"][0]["path"] == "field[DISP].node[40].D1"
        assert audit.locations[0]["path"] == "frames[0].field[DISP].node[40].D1"
    if "inf_overflow" in kinds:
        assert audit.locations[-1]["path"] == "frames[0].summary.displacement_norm_overflow"


def test_multiframe_audit_bounds_locations_without_losing_counts(tmp_path):
    rows = [(node, [math.nan, math.inf, -math.inf]) for node in (40, 10, 90, 25)]
    result = _read_frd(tmp_path, *(_field(rows, value=i + 1, increment=i + 1) for i in range(6)))
    audit = extract_result_nonfinite_audit(result)
    assert (audit.nan_count, audit.inf_count) == (24, 48)
    assert audit.truncated and len(audit.locations) == DEFAULT_NONFINITE_LOCATION_LIMIT
    assert audit.locations[-1]["path"].startswith("frames[5].")


@pytest.mark.parametrize("source", ["frd", "dat"])
def test_finite_partial_output_is_missing_even_with_a_displacement(tmp_path, source):
    if source == "frd":
        result = _read_frd(tmp_path, _field([(40, [3, 4, 0])]))
    else:
        (tmp_path / "model.dat").write_text(
            "displacements (vx,vy,vz) for set TIP and time 1\n 40 3 4 0\n"
            "temperatures for set BODY and time 1\n 40 25\n", encoding="ascii")
        result = results.collect_results(tmp_path)
    assert result["status"] == "partial" and result["summary"]["max_displacement"] == 5
    assert classify_numerical_state(result, parse_state=result["status"]) == ("missing", NonfiniteAudit())


@pytest.mark.parametrize("header,row,path,state,nan,inf,kinds", [
    ("displacements (vx,vy,vz)", "40 NaN +Inf -Inf", "displacements[40]", "invalid_nan", 1, 2,
     ["nan", "pos_inf", "neg_inf"]),
    ("forces (fx,fy,fz)", "10 -Inf +Inf Infinity", "nodal_forces[10]", "invalid_inf", 0, 3,
     ["neg_inf", "pos_inf", "pos_inf"]),
    ("total force (fx,fy,fz)", "NaN +Inf -Inf", "total_force", "invalid_nan", 1, 2,
     ["nan", "pos_inf", "neg_inf"]),
    ("total displacement (vx,vy,vz)", "Inf -Infinity +Inf", "total_displacement", "invalid_inf", 0, 3,
     ["pos_inf", "neg_inf", "pos_inf"]),
    ("total displacement (vx,vy,vz)", "Infinity +NaN -NaN", "total_displacement", "invalid_nan", 2, 1,
     ["pos_inf", "nan", "nan"]),
])
def test_dat_rejected_rows_are_audited_once(tmp_path, header, row, path, state, nan, inf, kinds):
    dat = tmp_path / "model.dat"
    dat.write_text(f"{header} for set tip and time 1.0\n {row}\n", encoding="ascii")
    parsed = calculix.parse_dat(dat)
    assert parsed.errors and not parsed.displacements and not parsed.nodal_forces
    assert not parsed.totals_by_set and not parsed.displacement_totals_by_set and not parsed.total_force_rows
    expected = {"nan_count": nan, "inf_count": inf, "truncated": False,
                "locations": [{"path": f"dat.sets.TIP.{path}.{axis}", "kind": kind}
                              for axis, kind in zip("xyz", kinds)]}
    result = results.collect_results(tmp_path)
    assert result["status"] in {"partial", "failed"}
    assert parsed.numerical_audit == result["dat"]["numerical_audit"] == result["numerical_audit"] == expected
    actual, audit = classify_numerical_state(result, parse_state=result["status"])
    assert actual == state and audit.to_dict() == expected
    json.dumps(result, allow_nan=False)


def test_dat_merges_rejected_rows_and_norm_overflow_without_counting_duplicates(tmp_path):
    dat = tmp_path / "model.dat"
    dat.write_text(
        "displacements (vx,vy,vz) for set TIP and time 1\n"
        " 10 3 4 0\n 10 NaN NaN NaN\n 20 0 NaN 0\n 30 1.7e308 1.7e308 0\n"
        "forces (fx,fy,fz) for set BASE and time 1\n 41 0 0 -Inf\n"
        "total force (fx,fy,fz) for set BASE and time 1\n 1 2 3\n", encoding="ascii")
    parsed = calculix.parse_dat(dat)
    assert set(parsed.displacements) == {10, 30} and parsed.displacements[10] == [3, 4, 0]
    assert parsed.total_force_rows["BASE"]["tokens"] == {"x": "1", "y": "2", "z": "3"}
    result = results.collect_results(tmp_path)
    assert result["status"] == "partial"
    state, audit = classify_numerical_state(result, parse_state=result["status"])
    assert state == "invalid_nan" and (audit.nan_count, audit.inf_count) == (1, 2)
    assert audit.locations == [
        {"path": "dat.sets.TIP.displacements[20].y", "kind": "nan"},
        {"path": "dat.sets.BASE.nodal_forces[41].z", "kind": "neg_inf"},
        {"path": "dat.max_displacement", "kind": "pos_inf"},
    ]
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("final", ["temperatures for set BODY and time 3\n 1 20\n",
                                    "forces (fx,fy,fz) for set SUPPORT and time 1\n 10 2 3 4\n"])
def test_dat_audit_is_scoped_to_final_contiguous_frame(tmp_path, final):
    dat = tmp_path / "model.dat"
    dat.write_text("total force (fx,fy,fz) for set A and time 1\n NaN 0 0\n"
                   "total force (fx,fy,fz) for set B and time 2\n Inf 0 0\n" + final, encoding="ascii")
    parsed = calculix.parse_dat(dat)
    assert parsed.errors and parsed.numerical_audit == NonfiniteAudit().to_dict()
    result = results.collect_results(tmp_path)
    assert classify_numerical_state(result, parse_state=result["status"]) == ("missing", NonfiniteAudit())


def test_dat_audit_bounds_locations_without_losing_counts(tmp_path):
    dat = tmp_path / "model.dat"
    dat.write_text("forces (fx,fy,fz) for set BASE and time 1\n"
                   + "".join(f" {i} NaN +Inf -Inf\n" for i in range(1, 31)), encoding="ascii")
    audit = extract_result_nonfinite_audit(results.collect_results(tmp_path))
    assert (audit.nan_count, audit.inf_count) == (30, 60)
    assert audit.truncated and len(audit.locations) == DEFAULT_NONFINITE_LOCATION_LIMIT


def test_dat_only_overflow_survives_broken_frd_and_failed_exchange(tmp_path, monkeypatch):
    (tmp_path / "model.dat").write_text(
        " displacements (vx,vy,vz) for set TIP and time 1.0\n 40 1.7e308 1.7e308 0\n", encoding="ascii")
    result = results.collect_results(tmp_path)
    assert result["dat"]["max_displacement"] is None
    assert "DAT 변위 크기가 부동소수 표현 범위를 넘습니다." in result["dat"]["warnings"]
    assert result["numerical_audit"] == result["dat"]["numerical_audit"]
    assert result["numerical_audit"]["locations"] == [{"path": "dat.max_displacement", "kind": "pos_inf"}]
    assert classify_numerical_state(result, parse_state=result["status"])[0] == "invalid_inf"
    json.dumps(result, allow_nan=False)
    (tmp_path / "model.frd").write_text("broken", encoding="ascii")
    failed = results.collect_results(tmp_path)
    assert failed["status"] == "failed" and failed["numerical_audit"] == result["numerical_audit"]

    def fail_write(*args):
        raise OSError("exchange unavailable")

    monkeypatch.setattr(results, "_write_vtu", fail_write)
    failed = _read_frd(tmp_path, _field([(40, [math.nan, 0, 0])]))
    assert failed["status"] == "failed"
    audit = extract_result_nonfinite_audit(failed)
    assert (audit.nan_count, audit.inf_count) == (1, 1)


def test_dat_audits_raw_set_leaves_before_sanitizing(tmp_path, monkeypatch):
    # The existing text parser rejects malformed rows. Exercise its output boundary directly.
    (tmp_path / "model.dat").write_text("fixture", encoding="ascii")
    parsed = calculix.DatResults(forces_by_set={"BASE": {10: [math.nan, -math.inf, 0.0]}},
                                  max_displacement=math.inf)
    monkeypatch.setattr(calculix, "parse_dat", lambda *args, **kwargs: parsed)
    result = results.collect_results(tmp_path)
    audit = extract_result_nonfinite_audit(result)
    assert (audit.nan_count, audit.inf_count) == (1, 2)
    assert [item["kind"] for item in audit.locations] == ["nan", "neg_inf", "pos_inf"]
    assert result["dat"]["sets"]["BASE"]["nodal_forces"]["10"] == [None, None, 0.0]
    json.dumps(result, allow_nan=False)


def test_dat_nan_norm_has_specific_warning(tmp_path, monkeypatch):
    dat = tmp_path / "model.dat"
    dat.write_text("fixture", encoding="ascii")
    parsed = calculix.DatResults(displacements_by_set={"TIP": {10: [0.0, 0.0, 0.0]}}, max_displacement=math.nan)
    monkeypatch.setattr(calculix, "parse_dat", lambda *args, **kwargs: parsed)
    result = results._collect_dat(dat, lambda: None)
    assert result["warnings"] == ["DAT 변위 크기에 NaN이 포함되어 있습니다."]
    assert result["max_displacement"] is None and result["numerical_audit"]["nan_count"] == 1
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("changes,expected", [
    ({}, True), ({"parse_state": "parsed"}, True),
    ({"numerical_state": "invalid_nan"}, False), ({"numerical_state": "invalid_inf"}, False),
    ({"numerical_state": "missing"}, False), ({"numerical_state": "not_run"}, False),
    ({"parse_state": "partial"}, False), ({"parse_state": "parse_failed"}, False),
    ({"process_state": "cancel_requested"}, False), ({"process_state": "failed"}, False),
    ({"physics_gate_state": "inconclusive"}, False), ({"physics_gate_state": "fail"}, False),
    ({"physics_gate_state": "pass"}, True), ({"require_physics_pass": True}, False),
    ({"require_physics_pass": True, "physics_gate_state": "pass"}, True),
])
def test_auto_adoption_contract(changes, expected):
    states = {"process_state": "completed", "parse_state": "readable", "numerical_state": "valid"}
    assert is_auto_adoptable(**{**states, **changes}) is expected


@pytest.fixture
def receipt(tmp_path):
    store = RunStore(tmp_path / "runs")
    identifier = "a" * 32
    run = NativeRun(identifier, "node", store.root / identifier, "calculix", "completed", "readable",
                    "deck.inp", "rev1", {}, "", "created", "finished", 0, None, "", "", {}, {}, True, "old")
    store.write(run)
    return store, run, run.workdir / "job.json"


def _read_json(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    json.dumps(data, allow_nan=False)
    return data


def test_legacy_positional_run_and_receipt_defaults(receipt):
    store, run, path = receipt
    assert run.stale and run.stale_reason == "old"
    legacy = _read_json(path)
    for key in ("numerical_state", "numerical_audit", "physics_gate_state", "approval_state", "approved_input_revision"):
        del legacy[key]
    path.write_text(json.dumps(legacy), encoding="utf-8")
    restored = store.read(path)
    assert restored.numerical_audit == {} and restored.approved_input_revision is None
    assert restored.five_state_summary() == {
        "process_state": "completed", "parse_state": "readable", "canonical_parse_state": "parsed",
        "numerical_state": "not_run", "physics_gate_state": "not_run", "approval_state": "unapproved",
    }
    restored.process_state = "running"
    assert restored.state == "running"
    restored.state = "cancel_requested"
    assert restored.process_state == "cancel_requested"


def test_canonical_states_preserve_legacy_parse_states_in_receipts(receipt):
    store, run, path = receipt
    expected = {"unparsed": "not_run", "reading": "not_run", "not_run": "not_run",
                "readable": "parsed", "parsed": "parsed", "missing": "missing", "partial": "parse_failed",
                "failed": "parse_failed", "parse_failed": "parse_failed", "unsupported": "parse_failed"}
    assert set(expected) == PARSE_STATES
    for parse, canonical in expected.items():
        store.write(replace(run, parse_state=parse))
        assert canonical_parse_state(parse) == canonical
        assert store.read(path).parse_state == parse
    with pytest.raises(ValueError):
        canonical_parse_state("unknown")


@pytest.mark.parametrize("key,value", [
    ("state", "finished"), ("parse_state", "done"), ("numerical_state", "finite"),
    ("physics_gate_state", "passed"), ("approval_state", "accepted"),
    ("numerical_audit", []), ("approved_input_revision", 3), ("state", []),
])
def test_invalid_run_fields_rejected_before_replacement_and_on_read(receipt, key, value):
    store, run, path = receipt
    before = path.read_bytes()
    with pytest.raises(ValueError):
        store.write(replace(run, **{key: value}))
    assert path.read_bytes() == before
    path.write_text(json.dumps({**_read_json(path), key: value}), encoding="utf-8")
    with pytest.raises(ValueError):
        store.read(path)


def test_receipt_validates_audit_type_before_dataclass_serialization(receipt):
    store, run, path = receipt
    before = path.read_bytes()
    with pytest.raises(ValueError, match="numerical_audit"):
        store.write(replace(run, numerical_audit=NonfiniteAudit()))
    assert path.read_bytes() == before


def test_approval_is_bound_to_input_revision_and_survives_round_trip(receipt):
    store, run, path = receipt
    with pytest.raises(ValueError):
        replace(run, input_revision=None).grant_approval()
    for invalid in ("", "rev2", 1):
        with pytest.raises(ValueError):
            run.grant_approval(input_revision=invalid)
    run.numerical_state = "valid"
    run.physics_gate_state = "pass"
    run.grant_approval()
    store.write(run)
    restored = store.read(path)
    assert restored.approved_input_revision == "rev1"
    assert restored.effective_approval_state() == "approved"
    assert restored.five_state_summary()["approval_state"] == "approved"
    assert restored.effective_approval_state(None) == "unapproved"
    assert restored.five_state_summary(current_input_revision=None)["approval_state"] == "unapproved"
    assert restored.five_state_summary(current_input_revision="rev2")["approval_state"] == "unapproved"
    assert restored.effective_approval_state("") == "unapproved"
    assert replace(restored, input_revision=None).effective_approval_state() == "unapproved"
    assert replace(restored, approved_input_revision=None).effective_approval_state() == "unapproved"
    assert not restored.invalidate_approval_if_revision_changed("rev1")
    assert restored.invalidate_approval_if_revision_changed("rev2")
    assert restored.approval_state == "unapproved" and restored.approved_input_revision is None
    restored.grant_approval(input_revision="rev1")
    assert restored.invalidate_approval_if_revision_changed(None)
    restored.grant_approval()
    restored.reject_approval()
    assert restored.approved_input_revision is None and restored.effective_approval_state() == "rejected"
    assert not restored.invalidate_approval_if_revision_changed("rev2")


def test_cancel_requested_crash_recovery_does_not_create_loop(receipt):
    store, run, path = receipt
    assert "cancel_requested" in ACTIVE_STATES
    store.write(replace(run, state="cancel_requested", finished_at=None))
    assert store.read_loop_state().state == "idle"
    assert not store.loop_state_path().exists()
    store.recover_unlocked()
    recovered = store.read(path)
    assert recovered.state == "interrupted" and recovered.finished_at
    assert not store.loop_state_path().exists()


def test_loop_is_independent_and_only_running_recovers_to_stopped(receipt):
    store, run, path = receipt
    original = path.read_bytes()
    assert store.loop_state_path() == store.root / "loop_state.json"
    assert LOOP_STATES == ("idle", "running", "paused", "awaiting_input", "stopped")
    record = store.write_loop_state(LoopStateRecord(iteration=7, updated_at="old"))
    assert record.updated_at != "old"
    for state in LOOP_STATES:
        saved = store.set_loop_state(state, active_run_id=run.id, reason="reason", awaiting_prompt="prompt")
        assert saved.state == state and saved.iteration == 7 and saved.active_run_id == run.id
        assert saved == RunStore(store.root).read_loop_state()
        assert _read_json(store.loop_state_path()) == asdict(saved)
        store.recover_unlocked()
        recovered = store.read_loop_state()
        if state == "running":
            assert recovered.state == "stopped" and recovered.iteration == 7
            assert recovered.active_run_id == run.id
            assert recovered.reason == "이전 자율 루프 제어가 중단되었습니다. 자동 재실행하지 않습니다."
        else:
            assert recovered == saved
        assert path.read_bytes() == original
    before = store.loop_state_path().read_bytes()
    store.write(replace(run, numerical_state="valid"))
    assert store.loop_state_path().read_bytes() == before


@pytest.mark.parametrize("key,value", [
    ("state", "queued"), ("iteration", -1), ("iteration", True), ("iteration", 2.5),
    ("active_run_id", 5), ("reason", None), ("awaiting_prompt", False),
    ("updated_at", None), ("updated_at", "  "), ("updated_at", 42),
])
def test_loop_rejects_invalid_fields_on_read_and_write(tmp_path, key, value):
    store = RunStore(tmp_path / "runs")
    record = store.set_loop_state("paused")
    assert record.iteration == 0
    malformed = replace(record, **{key: value})
    with pytest.raises(ValueError):
        store.write_loop_state(malformed)
    assert store.read_loop_state() == record
    store.loop_state_path().write_text(json.dumps(asdict(malformed)), encoding="utf-8")
    with pytest.raises(ValueError):
        store.read_loop_state()


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999"])
@pytest.mark.parametrize("target", ["job", "loop"])
def test_nonfinite_json_is_rejected_before_loading_a_receipt(receipt, token, target):
    store, _, path = receipt
    if target == "loop":
        store.set_loop_state("running", iteration=3)
        path = store.loop_state_path()
        data = {**_read_json(path), "updated_at": "TOKEN"}
    else:
        data = {**_read_json(path), "result": {"summary": {"load": "TOKEN"}}}
    path.write_text(json.dumps(data).replace('"TOKEN"', token), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON에 비유한수"):
        if target == "loop":
            store.read_loop_state()
        else:
            store.read(path)


class _ProbeAdapter:
    solver_id = "wp2a-probe"
    script = "print('probe')"

    def expected_output_names(self):
        return ()

    def build_run_request(self, status, workdir, input_path):
        return LaunchRequest([sys.executable, "-c", self.script], workdir, dict(os.environ), self.solver_id)

    def collect_results(self, workdir, *, check_cancelled):
        check_cancelled()
        return {"status": "readable", "frames": [], "summary": {"max_displacement": math.nan}}


@pytest.fixture
def probe_job(tmp_path, monkeypatch):
    probe = _ProbeAdapter()
    monkeypatch.setitem(adapter._ADAPTERS, probe.solver_id, probe)
    spec = ProgramSpec(probe.solver_id, "Probe", "solver", "", ())
    status = ProgramStatus(spec, sys.executable, source="test")
    source = tmp_path / "probe.inp"
    source.write_bytes(b"probe input")
    store = RunStore(tmp_path / "runs")
    manager = jobs.JobManager()

    def submit():
        return manager.submit_native(store, "node", FileReference(str(source)), status)

    try:
        yield manager, store, probe, submit
    finally:
        assert manager.close(timeout=scaled_timeout(15))


def _finished(manager, submitted):
    worker = manager._controls[submitted.id]["thread"]
    worker.join(scaled_timeout(15))
    assert not worker.is_alive()
    run = manager.native_snapshot(submitted.id)
    assert run.finished_at, run.error
    return run


@pytest.mark.parametrize("with_reader", [True, False])
def test_job_and_evidence_retain_audit_before_json_normalization(probe_job, tmp_path, with_reader):
    manager, store, probe, submit = probe_job
    if with_reader:
        probe.collect_evidence = lambda folder: probe.collect_results(folder, check_cancelled=lambda: None)
    run = _finished(manager, submit())
    assert (run.state, run.returncode, run.parse_state) == ("completed", 0, "readable"), run.error
    assert run.numerical_state == "invalid_nan"
    assert run.numerical_audit == {"nan_count": 1, "inf_count": 0, "truncated": False,
                                   "locations": [{"path": "summary.max_displacement", "kind": "nan"}]}
    path = run.workdir / "job.json"
    receipt = _read_json(path)
    assert receipt["result"]["summary"]["max_displacement"] is None
    assert receipt["numerical_audit"] == run.numerical_audit
    restored = store.read(path)
    restored.physics_gate_state = "inconclusive"
    restored.grant_approval()
    if with_reader:
        # The opt-in reader must audit the copied result independently.
        restored.numerical_state, restored.numerical_audit = "valid", {}
    evidence = capture_run_evidence(restored, tmp_path / "assets")
    assert evidence["numerical_state"] == "invalid_nan"
    assert evidence["numerical_audit"] == run.numerical_audit
    assert evidence["numerical_audit"] is not restored.numerical_audit
    assert evidence["physics_gate_state"] == "inconclusive" and evidence["approval_state"] == "approved"
    lines = evidence["summary_text"].splitlines()
    assert lines[3] == f"process_state=completed / parse_state={'readable' if with_reader else 'unsupported'}"
    assert lines[4] == "numerical_state=invalid_nan / physics_gate_state=inconclusive / approval_state=approved"
    assert lines[5] == "비유한수 기록: nan_count=1, inf_count=0"
    assert evidence["warnings"].count("비유한수 검출: nan_count=1, inf_count=0") == 1
    if with_reader:
        assert '"max_displacement": null' in evidence["summary_text"]
    json.dumps(evidence, ensure_ascii=False, allow_nan=False)


@pytest.mark.parametrize("dat_row", ["1 0 0", "1 -Inf 0"])
def test_tampered_frd_preserves_invalid_audit_unless_reader_finds_nonfinite_data(receipt, tmp_path, dat_row):
    store, run, path = receipt
    frd, dat = run.workdir / "model.frd", run.workdir / "model.dat"
    dat.write_text(f"total force (fx,fy,fz) for set BASE and time 1\n {dat_row}\n", encoding="ascii")
    run.result = _read_frd(run.workdir, _field([(40, [math.nan, 0, 0])]))
    run.parse_state = run.result["status"]
    run.numerical_state, audit = classify_numerical_state(run.result, parse_state=run.parse_state)
    run.numerical_audit = audit.to_dict()
    assert run.numerical_state == "invalid_nan"
    run.snapshot = {"outputs": {source.name: file_revision(source) for source in (frd, dat)}}
    store.write(run)
    frd.write_text("tampered", encoding="ascii")
    evidence = capture_run_evidence(store.read(path), tmp_path / "assets")
    assert any(item["role"] == "frd" and item["verification"] == "mismatch" for item in evidence["files"])
    if "-Inf" in dat_row:
        assert evidence["numerical_state"] == "invalid_inf"
        assert evidence["numerical_audit"]["locations"] == [{"path": "dat.sets.BASE.total_force.y", "kind": "neg_inf"}]
        assert evidence["warnings"].count("비유한수 검출: nan_count=0, inf_count=1") == 1
    else:
        assert evidence["parse_state"] == "readable"
        assert evidence["numerical_state"] == "invalid_nan"
        assert evidence["numerical_audit"] == run.numerical_audit
        assert evidence["warnings"].count("비유한수 검출: nan_count=1, inf_count=0") == 1
    json.dumps(evidence, allow_nan=False)


def test_parser_exception_preserves_solver_completion(probe_job):
    manager, store, probe, submit = probe_job

    def broken(*args, **kwargs):
        raise ValueError("unreadable result")

    probe.collect_results = broken
    run = _finished(manager, submit())
    saved = store.read(run.workdir / "job.json")
    assert (saved.state, saved.parse_state, saved.numerical_state) == ("completed", "failed", "missing")
    assert saved.numerical_audit == NonfiniteAudit().to_dict()
    assert "unreadable result" in saved.error


@pytest.mark.parametrize("cancel_at", ["validate_stage", "preserve_result"])
def test_cancel_after_solver_exit_never_publishes_completed_or_collects(probe_job, monkeypatch, cancel_at):
    manager, store, probe, submit = probe_job
    entered, resume = threading.Event(), threading.Event()
    calls, writes = [], []
    write = store.write

    def pause(stage):
        calls.append(stage)
        if stage == cancel_at:
            entered.set()
            assert resume.wait(scaled_timeout(10))

    def record_write(run):
        write(run)
        writes.append((run.state, run.parse_state))

    probe.validate_stage = lambda *args: pause("validate_stage")
    probe.preserve_result = lambda *args: pause("preserve_result")
    probe.collect_results = lambda *args, **kwargs: calls.append("collect_results")
    monkeypatch.setattr(store, "write", record_write)
    submitted = submit()
    path = submitted.workdir / "job.json"
    try:
        assert entered.wait(scaled_timeout(10))
        assert manager.cancel_native(submitted.id)
        assert store.read(path).state == "cancel_requested"
    finally:
        resume.set()
    run = _finished(manager, submitted)
    assert run.state == store.read(path).state == "cancelled"
    assert run.returncode == 0 and run.parse_state == "unparsed"
    assert all(state != "completed" and parse != "reading" for state, parse in writes)
    assert calls == (["validate_stage"] if cancel_at == "validate_stage" else ["validate_stage", "preserve_result"])


@pytest.mark.parametrize("transient_write_error", [False, True])
def test_cancel_between_launch_and_running_update_waits_for_os_exit(probe_job, monkeypatch, transient_write_error):
    manager, store, probe, submit = probe_job
    probe.script = "import time; time.sleep(60)"
    launched, publish_pid = threading.Event(), threading.Event()
    terminating, allow_exit = threading.Event(), threading.Event()
    popen, finish, write = jobs.subprocess.Popen, jobs._finish_owned, store.write

    class PausedLaunch:
        """Pause just before the worker publishes the real process's PID."""
        def __init__(self, *args, **kwargs):
            self.process = popen(*args, **kwargs)

        @property
        def pid(self):
            launched.set()
            assert publish_pid.wait(scaled_timeout(10))
            return self.process.pid

        def __getattr__(self, name):
            return getattr(self.process, name)

    def delayed_finish(control, *args, **kwargs):
        terminating.set()
        assert allow_exit.wait(scaled_timeout(10))
        return finish(control, *args, **kwargs)

    def write_receipt(run):
        if transient_write_error and run.state == "cancel_requested" and run.pid is None:
            raise PermissionError("transient sharing violation")
        write(run)

    monkeypatch.setattr(jobs.subprocess, "Popen", PausedLaunch)
    monkeypatch.setattr(jobs, "_finish_owned", delayed_finish)
    monkeypatch.setattr(store, "write", write_receipt)
    submitted = submit()
    path = submitted.workdir / "job.json"
    try:
        assert launched.wait(scaled_timeout(10))
        assert manager.cancel_native(submitted.id)
        assert manager.native_snapshot(submitted.id).state == "cancel_requested"
        if not transient_write_error:
            assert store.read(path).state == "cancel_requested"
        publish_pid.set()
        assert terminating.wait(scaled_timeout(10))
        pending = store.read(path)
        assert pending.pid is not None and pending.finished_at is None
        assert pending.state == manager.native_snapshot(submitted.id).state == "cancel_requested"
    finally:
        publish_pid.set()
        allow_exit.set()
    run = _finished(manager, submitted)
    assert run.state == store.read(path).state == "cancelled", run.error
    assert run.returncode is not None and not manager.cancel_native(run.id)


@pytest.mark.parametrize("bad_disp", ["bad", True, {}])
def test_malformed_frame_max_displacement_is_missing(bad_disp):
    raw = {"frames": [{"fields": [], "summary": {"max_displacement": bad_disp}}],
           "summary": {"max_displacement": 1.0}}
    assert classify_numerical_state(raw, parse_state="readable") == ("missing", NonfiniteAudit())


@pytest.mark.parametrize("summary,expected", [
    ({"max_displacement": 0.1, "max_stress": None, "num_nodes": 8, "num_elements": 1, "solver_id": "codeaster"}, "valid"),
    ({"max_displacement": None, "max_stress": 12.5, "num_nodes": 8, "num_elements": 1, "solver_id": "codeaster"}, "valid"),
    ({"max_displacement": None, "max_stress": None, "num_nodes": 8, "num_elements": 1, "solver_id": "codeaster"}, "missing"),
])
def test_codeaster_dict_fields_uses_root_summary_measurements(summary, expected):
    raw = {
        "status": "readable",
        "frames": [{"index": 0, "time": 1.0, "vtu": "results/frame-000000.vtu",
                    "fields": {"DISP": {"name": "DISP", "components": ["DX", "DY", "DZ", "Magnitude"], "type": "vector"}}}],
        "summary": summary,
    }
    assert classify_numerical_state(raw, parse_state="readable") == (expected, NonfiniteAudit())


@pytest.mark.parametrize("summary,expected", [
    ({"kinetic_energy": 0.5, "internal_energy": 1.2, "max_displacement": None, "solver_id": "lsdyna"}, "valid"),
    ({"kinetic_energy": None, "internal_energy": None, "max_displacement": None, "solver_id": "lsdyna"}, "missing"),
])
def test_lsdyna_frame_without_fields_uses_root_summary_measurements(summary, expected):
    raw = {
        "status": "readable",
        "frames": [{"index": 0, "time": 1.0, "vtu": "results/frame-000000.vtu"}],
        "summary": summary,
    }
    assert classify_numerical_state(raw, parse_state="readable") == (expected, NonfiniteAudit())
