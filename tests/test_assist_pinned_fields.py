"""D20N: attached FRD and VTU identity through the public read-only tool boundary."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import time
from types import SimpleNamespace

import pytest

from caelab.assist.contracts import RoleReadPolicyV1, build_role_read_policy
from caelab.assist.query_tools import QueryToolDispatcher, ToolCallV1
from caelab.jobs import JobManager
from caelab.native import operations, results
from caelab.native.evidence import capture_run_evidence
from caelab.native.run_store import NativeRun, RunStore, utc_now
from caelab.result_readers import vtk_fields
from test_native_results import _field, _geometry


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _files(root):
    return {path.relative_to(root): _hash(path) for path in root.rglob("*") if path.is_file()}


def _case(tmp_path, *, units=None, deck="*NODE FILE\nU\n"):
    store = RunStore(tmp_path / "프로젝트.runs")
    workdir = store.root / ("e" * 32)
    workdir.mkdir(parents=True)
    inp = workdir / "model.inp"
    inp.write_text(deck, encoding="ascii")
    revision = _hash(inp)
    file = {"source_copy": "model.inp", "execution_path": "model.inp",
            "original_sha256": revision, "execution_sha256": revision}
    text = _geometry()
    for step in (1, 2):
        # The same increment and native value occur in two different steps.
        meta = {"step": step, "increment": 1, "value": 0.5, "kode": step}
        text += _field([(40, [3 * step, 4 * step, 0]), (90, [-step, 0, 0]), (10, [0, 0, 0])], **meta)
        text += _field([(node, [node + step]) for node in (40, 10, 90, 25)], name="TEMP",
                       components=[("T", 1, 0, 0, 0)], **meta)
        text += _field([(node, [1, 2, 3]) for node in (40, 10, 90, 25)], name="STRESS",
                       components=[("S11", 4, 1, 1, 0), ("S22", 4, 2, 2, 0), ("S33", 4, 3, 3, 0)], **meta)
    (workdir / "model.frd").write_text(text + " 9999\n", encoding="ascii")
    result = results.collect_results(workdir)
    assert len(result["frames"]) == 2
    paths = [frame["vtu_file"] for frame in result["frames"]]
    artifacts = {path: _hash(workdir / path) for path in ["model.frd", *result["exchange_files"]]}
    run = NativeRun(workdir.name, "ccx", workdir, state="completed", parse_state=result["status"],
                    input_path=str(inp), input_revision=revision, units={"length": "mm"} if units is None else units,
                    unit_source="user", snapshot={"input_revision": revision, "files": [file], "artifacts": artifacts},
                    result=result, returncode=0, finished_at=utc_now())
    store.write(run)
    assets = store.root / "discussions" / "topic" / "assets"
    ev = capture_run_evidence(run, assets, frame_index=1)
    return SimpleNamespace(store=store, run=run, assets=assets, ev=ev, paths=paths, workdir=workdir)


@pytest.fixture
def case(tmp_path):
    return _case(tmp_path)


def _dispatcher(case, policy=None):
    return QueryToolDispatcher(question_scope="case_analysis",
                               role_policy=policy or build_role_read_policy("interpretation", ("result_summary",)),
                               request_context_hash="a" * 64, evidence=case.ev, asset_root=case.assets)


def _describe(dispatcher):
    return dispatcher.dispatch(ToolCallV1("desc", "evidence.describe", {"section": "datasets"})).data


def _query(dispatcher, **options):
    args = {"dataset_id": "native-vtu", "field_id": "DISP", "component": "x", **options}
    return dispatcher.dispatch(ToolCallV1("read", "evidence.query_field", args))


def _convert(case, frames):
    plan = operations.plan_conversion(case.store, case.run.id, "VTU-1", frame_ids=frames)
    manager = JobManager()
    try:
        receipt = operations.submit_conversion(manager, case.store, plan)
        deadline = time.monotonic() + 15
        while receipt["state"] not in operations.TERMINAL_OPERATIONS and time.monotonic() < deadline:
            receipt = operations.operation_snapshot(manager, case.store, case.run.id, receipt["id"])
            time.sleep(0.01)
        assert receipt["state"] == "completed", receipt.get("error")
        return receipt["id"]
    finally:
        assert manager.close(timeout=10)


def test_pinned_two_steps_missing_rows_operator_hashes_and_no_writes(case, monkeypatch):
    earlier = capture_run_evidence(case.run, case.assets, frame_index=0)
    before = _files(case.store.root)
    monkeypatch.setattr(results, "collect_results", lambda *a, **kw: pytest.fail("read triggered an export"))
    monkeypatch.setattr(operations, "submit_conversion", lambda *a, **kw: pytest.fail("read submitted a job"))
    d = _dispatcher(case)
    schema = next(t["function"] for t in d.available_tool_declarations()
                  if t["function"]["name"] == "evidence_query_field")
    assert "frame_id" not in schema["parameters"]["properties"]
    assert "native-vtu" in schema["description"]
    description = _describe(d)
    assert description["query_field_supported"] and description["derived_datasets"] == []
    native = description["native_dataset"]
    assert native["dataset_id"] == "native-vtu" and native["frame_id"] == case.paths[1]
    assert native["step"] == 2 and native["increment"] == 1 and native["coordinate_kind"] == "static"
    assert set(native["fields"]) == {"DISP", "TEMP"}
    assert "norm" in native["operators"] and native["norm_component"] == "vector"
    selection = {"ids": [90, 25, 40]}
    values = _query(d, dataset_id=native["dataset_id"], selection=selection)
    assert values.status == "ok", values.error
    assert values.data["operation_id"] is None and values.data["frame_index"] == 1
    assert values.data["entity_ids"] == selection["ids"] and values.data["validity"] == [True, False, True]
    assert values.data["values"] == [-2.0, None, 6.0]
    assert values.data["counts"] == {"total": 3, "expected": 3, "valid": 2, "missing": 1}
    assert values.data["base_ref_sha256"] == values.data["requested_ref_sha256"]
    assert values.data["vtu_sha256"] == native["vtu_sha256"] == _hash(case.workdir / case.paths[1])
    assert values.data["frd_sha256"] == _hash(case.workdir / "model.frd")
    for operator, expected in (("min", -2), ("mean", 2), ("max", 6)):
        result = _query(d, selection=selection, operator=operator)
        assert result.data["values"] == [expected] and result.data["entity_ids"] == []
        assert result.data["base_ref_sha256"] == values.data["base_ref_sha256"]
        assert result.data["requested_ref_sha256"] != result.data["base_ref_sha256"]
        assert result.evidence_refs[0]["requested_ref_sha256"] == result.data["result_ref_sha256"]
    norm = _query(d, component="vector", operator="norm", selection=selection)
    assert norm.data["values"] == [2.0, None, 10.0]
    partial = _query(d, selection=selection, limit=2)
    assert partial.status == "partial" and partial.data["counts"] == values.data["counts"]
    assert partial.data["values"] == [-2.0, None] and partial.data["entity_ids"] == [90, 25]
    scalar = _query(d, field_id="TEMP", component=None, selection={"ids": [40]})
    assert scalar.data["values"] == [42] and "UNIT_UNKNOWN" in scalar.data["reason_codes"]
    assert not scalar.data["fit"]
    case.ev = earlier
    first = _query(_dispatcher(case), selection=selection)
    assert first.data["values"] == [-1.0, None, 3.0] and first.data["step"] == 1
    assert first.data["base_ref_sha256"] != values.data["base_ref_sha256"]
    assert _files(case.store.root) == before and not (case.store.root / ".derived").exists()


@pytest.mark.parametrize("options", [
    {"frame_id": "results/frame-000001.vtu"}, {"frame_id": None}, {"frame_index": 1},
    {"limit": True}, {"limit": 0}, {"limit": 1001}, {"operator": "curve_extract"},
    {"selection": {"ids": [True]}}, {"selection": {"ids": [40, 40]}}, {"selection": {"ids": []}},
    {"selection": {"ids": [41]}}, {"selection": {"kind": "element_ids", "ids": [40]}},
    {"selection": {"ids": [40], "layer": 1}}, {"selection": {"ids": [40], "ip": 1}},
    {"field_id": "STRESS"}, {"field_id": "NativeNodeId"}, {"field_id": "Coverage_DISP"},
    {"operator": "norm"}, {"component": "vector"}, {"component": "mises"},
    {"dataset_id": "VTU-1"}, {"dataset_id": "OC-TH4-1"}, {"dataset_id": "../job.json"},
])
def test_no_frame_override_or_unverified_profile(case, options):
    result = _query(_dispatcher(case), **options)
    assert result.status == "error" and result.data is None


@pytest.mark.parametrize("problem", [
    "unfixed", "bool", "out_of_range", "wrong_request", "fake_run", "node_id", "unit_source", "units",
    "input_revision", "empty_frames", "duplicate_frame", "swapped_frame", "missing_exchange", "native_value",
    "live_sha", "capture_sha", "role", "stored_path", "missing_copy", "duplicate_copy",
    "live_vtu", "live_frd", "attached_vtu", "attached_frd", "deck",
])
def test_mismatched_evidence_never_advertises_or_returns_a_value(case, problem):
    ev, job = case.ev, case.run
    path = case.paths[1]
    copy = next(f for f in ev["files"] if f["stored_path"].endswith(path))
    frames = job.result["frames"]
    if problem in {"unfixed", "bool", "out_of_range"}:
        ev["frame_index"] = ev["requested_frame_index"] = {"unfixed": None, "bool": True, "out_of_range": 3}[problem]
    elif problem == "wrong_request":
        ev["requested_frame_index"] = 0
    elif problem == "fake_run":
        ev["run_id"] = "../" + job.id
    elif problem in {"node_id", "unit_source", "input_revision", "units"}:
        ev[problem] = {"length": "m"} if problem == "units" else "other"
    elif problem == "empty_frames":
        frames.clear()
    elif problem == "duplicate_frame":
        frames.append(deepcopy(frames[1]))
    elif problem == "swapped_frame":
        frames[1]["vtu_file"], frames[0]["vtu_file"] = case.paths
    elif problem == "missing_exchange":
        job.result["exchange_files"].remove(path)
    elif problem == "native_value":
        frames[1]["value"] = 1.0
    elif problem in {"live_sha", "capture_sha"}:
        snapshot = job.snapshot if problem == "live_sha" else ev["input_manifest"]
        snapshot["artifacts"][path] = "0" * 64
    elif problem == "role":
        copy["role"] = "log"
    elif problem == "stored_path":
        copy["stored_path"] = "../" + path
    elif problem == "missing_copy":
        ev["files"].remove(copy)
    elif problem == "duplicate_copy":
        ev["files"].append(deepcopy(copy))
    elif problem == "deck":
        (case.workdir / "model.inp").write_bytes(b"changed")
    else:
        root = case.workdir if problem.startswith("live") else case.assets / ev["id"] / "data"
        (root / (path if problem.endswith("vtu") else "model.frd")).write_bytes(b"changed")
    case.store.write(job)
    dispatcher = _dispatcher(case)
    assert _describe(dispatcher)["query_field_supported"] is False, problem
    assert _query(dispatcher).status == "error", problem


def test_derived_bundle_requires_the_actual_same_source_even_if_order_differs(case):
    first = _convert(case, [case.paths[0]])
    reversed_order = _convert(case, list(reversed(case.paths)))
    only_second = _convert(case, ["1"])
    d = _dispatcher(case)
    case.run.result["frames"].reverse()
    case.store.write(case.run)
    before = _files(case.store.root)
    available = {entry["operation_id"]: entry for entry in _describe(d)["derived_datasets"]}
    assert not available[first]["query_field_supported"]
    assert available[only_second]["pinned_frame_id"] == "1"
    assert available[reversed_order]["pinned_frame_id"] == case.paths[1]
    assert _query(d, dataset_id=first).status == _query(d, dataset_id="VTU-1").status == "error"
    for dataset in (only_second, available[reversed_order]["dataset_id"], "native-vtu"):
        result = _query(d, dataset_id=dataset, selection={"ids": [40]})
        assert result.status == "ok" and result.data["values"] == [6]
        assert result.data["vtu_sha256"] == _hash(case.workdir / case.paths[1])
        assert result.data["step"] == 2
    assert _files(case.store.root) == before


def test_saved_frd_summary_pins_default_and_explicit_frames_independently_of_dat(case):
    dat = case.workdir / "model.dat"
    dat.write_text(" displacements (vx,vy,vz) for set TIP and time 9.0\n\n 40 9.0 12.0 0.0\n\n", encoding="ascii")
    case.run.snapshot["artifacts"]["model.dat"] = _hash(dat)
    case.store.write(case.run)
    first = capture_run_evidence(case.run, case.assets, frame_index=0)
    default = capture_run_evidence(case.run, case.assets)
    second = capture_run_evidence(case.run, case.assets, frame_index=1)
    assert default["requested_frame_index"] is None
    for evidence, step in ((first, 1), (default, 2), (second, 2)):
        case.ev = evidence
        assert 'DAT 변위 요약={"max_displacement": 15.0' in evidence["summary_text"]
        d = _dispatcher(case)
        assert _describe(d)["native_dataset"]["step"] == step
        result = _query(d, selection={"ids": [40]})
        assert result.data["values"] == [3 * step] and result.data["step"] == step

    text = second["summary_text"]
    header = next(line for line in text.splitlines() if line.startswith("FRD 선택 프레임="))
    field = next(line for line in text.splitlines() if line.startswith("필드 DISP "))
    summary = next(line for line in text.splitlines() if line.startswith("FRD 프레임 요약="))
    for changed in (
        {**default, "frame_index": 0},
        {**first, "requested_frame_index": None},
        {**second, "frame_index": 0, "requested_frame_index": 0},
        {**second, "summary_text": text.replace('"step": 2', '"step": 1')},
        {**second, "summary_text": text.replace('"max_displacement": 10.0', '"max_displacement": 5.0')},
        {**second, "summary_text": text.replace(field, "")},
        {**second, "summary_text": text.replace(summary, "")},
        {**second, "summary_text": text + "\n" + header},
        {**second, "summary_text": ""},
    ):
        case.ev = changed
        d = _dispatcher(case)
        assert not _describe(d)["query_field_supported"]
        assert _query(d).status == "error"


def test_policy_unit_and_basis_checks(tmp_path):
    case = _case(tmp_path / "unknown", units={})
    d = _dispatcher(case)
    assert "norm" not in _describe(d)["native_dataset"]["operators"]
    assert _query(d, operator="norm", component="vector").status == "error"
    assert "UNIT_UNKNOWN" in _query(d).data["reason_codes"]
    for own in ("none", "scalar"):
        policy = RoleReadPolicyV1.create(
            policy_id=d.role_policy.policy_id, template_id="interpretation", template_revision="1",
            allowed_evidence_sources=("result_summary",), allowed_query_tools=("evidence.describe", "evidence.query_field"),
            allowed_result_projections=() if own == "none" else ("selected-node-scalar-v1",),
        )
        restricted = _dispatcher(case, policy)
        assert _query(restricted).error["code"] == "POLICY_DENIED"
        if own == "none":
            assert not _describe(restricted)["query_field_supported"]
            assert "evidence_query_field" not in str(restricted.available_tool_declarations())
        else:
            assert set(_describe(restricted)["native_dataset"]["fields"]) == {"TEMP"}
    mixed = _case(tmp_path / "mixed", units={"length": {"symbol": "mm", "components": ["mm", "m", "mm"]}})
    assert _query(_dispatcher(mixed), component="vector", operator="norm").status == "error"
    transformed = _case(tmp_path / "local", deck="*TRANSFORM,NSET=N\n*NODE FILE, GLOBAL = NO\nU\n")
    assert _query(_dispatcher(transformed)).status == "error"
    default = _case(tmp_path / "global", deck="*TRANSFORM,NSET=N\n*NODE FILE\nU\n")
    assert _query(_dispatcher(default)).status == "ok"


def test_cancellation_during_read_and_changed_bytes_before_return(case, monkeypatch):
    d = _dispatcher(case)
    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        return calls > 8

    for tool, args in (("evidence.describe", {}), ("evidence.query_field", {"dataset_id": "native-vtu", "field_id": "DISP"})):
        calls = 0
        with pytest.raises(RuntimeError, match="cancelled"):
            d.dispatch(ToolCallV1("q", tool, args), check_cancelled=cancelled)
    query = vtk_fields.query_field

    def change_after_read(*args, **kwargs):
        value = query(*args, **kwargs)
        (case.assets / case.ev["id"] / "data" / case.paths[1]).write_bytes(b"changed")
        return value

    monkeypatch.setattr(vtk_fields, "query_field", change_after_read)
    assert _query(d).error["code"] == "HASH_MISMATCH"
