"""Host-only provenance for one selected CalculiX nodal displacement component."""
from copy import deepcopy
import json

import pytest

from caelab.artifact_refs import NumericResultV1, ResultRefV1, canonical_sha256
from caelab.assist.query_tools import ToolCallV1
from caelab.native import result_adapters
from caelab.native.evidence import capture_run_evidence
from test_assist_pinned_fields import _case, _convert, _dispatcher, _files, _query


@pytest.fixture
def case(tmp_path):
    return _case(tmp_path)


def _one(dispatcher, **options):
    return _query(dispatcher, selection={"kind": "node_ids", "ids": [40]}, **options)


@pytest.mark.parametrize("axis,expected", [("x", 6.0), ("D1", 6.0), ("Y", 8.0), ("d2", 8.0),
                                           ("z", 0.0), ("D3", 0.0)])
@pytest.mark.parametrize("operator", ["values", "identity"])
def test_projection_is_the_same_read_as_the_tool_and_never_serialized_to_the_provider(
        case, monkeypatch, axis, expected, operator):
    before = _files(case.store.root)
    original = result_adapters.read_pinned_projection
    reads = []

    def capture(*args, **kwargs):
        reads.append(original(*args, **kwargs))
        return reads[-1]

    monkeypatch.setattr(result_adapters, "read_pinned_projection", capture)
    dispatcher = _dispatcher(case)
    result = _one(dispatcher, operator=operator, component=axis)
    assert result.status == "ok", result.error
    wire, shrunk = result.to_bounded_json()
    assert not shrunk
    host = dispatcher.take_numeric_projection(result)
    assert len(reads) == 1 and host is reads[0]
    numeric, base, projection = host
    assert isinstance(numeric, NumericResultV1) and isinstance(base, ResultRefV1)
    assert numeric.values == (expected,) and numeric.status == "available"
    assert list(numeric.operator_provenance["entity_ids"]) == [40]
    assert base == numeric.ref and base.component == axis and base.operator["id"] == "identity"
    assert base.source_run_id == case.run.id and base.frame_id == case.paths[1]
    assert list(base.selection["ids"]) == [40] and base.basis["kind"] == "global"
    assert base.units["symbol"] == "mm" and base.units["dimension"] == "length"
    assert NumericResultV1.from_dict(json.loads(json.dumps(numeric.to_dict()))) == numeric
    assert ResultRefV1.from_dict(json.loads(json.dumps(base.to_dict()))) == base
    payload = json.loads(wire)
    data = payload["data"]
    assert data["projection_id"] == projection == "selected-node-vector-v1"
    assert payload["evidence_refs"][0]["projection_id"] == projection
    assert data["values"] == [expected] and data["validity"] == [True] and data["entity_ids"] == [40]
    assert data["component"] == axis and data["operator"] == operator
    assert data["base_ref_sha256"] == data["requested_ref_sha256"] == canonical_sha256(base.to_dict(), exclude_keys=())
    assert "source_receipt_ref" not in wire and "source_artifacts" not in wire and "operator_provenance" not in wire
    assert dispatcher.take_numeric_projection(result) is None and result.to_bounded_json() == (wire, False)
    assert _files(case.store.root) == before


def test_legacy_reader_still_returns_numeric_result_and_keeps_the_actual_base_reference(case):
    pinned = result_adapters.pin_evidence_vtu(case.store, case.ev, case.assets)
    args = dict(component="x", selection={"ids": [90, 40]}, operator="mean",
                projections=("selected-node-vector-v1",))
    old = result_adapters.read_pinned_field(case.store, pinned, "DISP", **args)
    numeric, base, projection = result_adapters.read_pinned_projection(case.store, pinned, "DISP", **args)
    assert old == numeric and numeric.values == (2.0,) and projection == "selected-node-vector-v1"
    assert numeric.ref.operator["id"] == "mean" and base.operator["id"] == "identity"
    assert canonical_sha256(base.to_dict(), exclude_keys=()) == numeric.operator_provenance["base_ref_sha256"]
    assert canonical_sha256(numeric.ref.to_dict(), exclude_keys=()) == numeric.operator_provenance["requested_ref_sha256"]


def test_same_call_id_cannot_reuse_a_projection_after_a_new_dispatch_or_modify_it(case):
    dispatcher = _dispatcher(case)
    old = _one(dispatcher)
    new = _one(dispatcher, component="y")
    assert old.call_id == new.call_id
    assert dispatcher.take_numeric_projection(old) is None
    assert dispatcher.take_numeric_projection(deepcopy(new)) is None
    assert dispatcher.take_numeric_projection(new)[0].values == (8.0,)
    altered = _one(dispatcher)
    altered.data["values"][0] = 7.0
    assert dispatcher.take_numeric_projection(altered) is None
    altered.data["values"][0] = 6.0
    assert dispatcher.take_numeric_projection(altered) is None
    old = _one(dispatcher)
    denied = _query(dispatcher, field_id="UNKNOWN")
    assert denied.status == "error" and dispatcher.take_numeric_projection(old) is None
    assert dispatcher.take_numeric_projection(denied) is None
    old = _one(dispatcher)
    with pytest.raises(RuntimeError, match="cancelled"):
        dispatcher.dispatch(ToolCallV1("read", "evidence.describe", {}), check_cancelled=lambda: True)
    assert dispatcher.take_numeric_projection(old) is None


def test_transport_fallback_cannot_authorize_the_full_value(case, monkeypatch):
    dispatcher = _dispatcher(case)
    prov = dispatcher._base_provenance()
    monkeypatch.setattr(dispatcher, "_base_provenance", lambda: {**prov, "extra": "a" * 21000})
    result = _one(dispatcher)
    assert result.status == "ok" and result.data["values"] == [6.0]
    wire, shrunk = result.to_bounded_json()
    assert shrunk and "values" not in json.loads(wire).get("data", {})
    assert dispatcher.take_numeric_projection(result) is None


def test_matching_component_units_and_original_negative_value_are_retained(tmp_path):
    units = {"length": {"unit": "mm", "dimension": "length", "components": ["mm"] * 3}}
    dispatcher = _dispatcher(_case(tmp_path, units=units))
    result = _query(dispatcher, selection={"ids": [90]})
    numeric, base, projection = dispatcher.take_numeric_projection(result)
    assert numeric.values == (-2.0,) and base.units["symbol"] == "mm"
    assert tuple(base.units["components"]) == ("mm",) * 3 and projection == "selected-node-vector-v1"


@pytest.mark.parametrize("options", [
    {"limit": 1}, {"selection": {"ids": [40, 90]}, "limit": 1}, {"selection": {"ids": [25]}},
    {"selection": {"ids": [40, 90]}}, {"selection": {"ids": [40]}, "operator": "mean"},
    {"selection": {"ids": [40]}, "operator": "norm", "component": "vector"},
    {"selection": {"ids": [40]}, "field_id": "TEMP", "component": None},
])
def test_other_valid_queries_remain_available_without_becoming_single_displacements(case, options):
    dispatcher = _dispatcher(case)
    result = _query(dispatcher, **options)
    assert result.status in ("ok", "partial"), result.error
    assert result.data["projection_id"] == (
        "selected-node-scalar-v1" if options.get("field_id") == "TEMP" else "selected-node-vector-v1")
    assert dispatcher.take_numeric_projection(result) is None


@pytest.mark.parametrize("units", [
    {}, {"length": "unknown"}, {"length": {"symbol": "mm", "dimension": "force"}},
    {"length": {"symbol": "mm", "unit": "m"}},
    {"length": {"symbol": "mm", "components": ["mm", "mm", "m"]}},
])
def test_conflicting_or_missing_declarations_are_diagnostic_only(tmp_path, units):
    dispatcher = _dispatcher(_case(tmp_path, units=units))
    result = _one(dispatcher)
    assert result.status == "ok" and result.data["values"] == [6.0]
    assert dispatcher.take_numeric_projection(result) is None


@pytest.mark.parametrize("problem", ["unknown_source", "stale", "derived"])
def test_unsupported_origins_do_not_replace_a_native_sample(case, problem):
    dataset = "native-vtu"
    if problem == "derived":
        dataset = _convert(case, [case.paths[1]])
    else:
        if problem == "unknown_source":
            case.run.unit_source = "unknown"
        else:
            case.run.stale = True
        case.store.write(case.run)
        case.ev = capture_run_evidence(case.run, case.assets, frame_index=1)
    dispatcher = _dispatcher(case)
    result = _one(dispatcher, dataset_id=dataset)
    assert result.status == "ok" and result.data["values"] == [6.0]
    assert dispatcher.take_numeric_projection(result) is None


def test_same_increment_and_native_value_do_not_collapse_two_distinct_steps(case):
    refs = []
    for index, expected in enumerate((3.0, 6.0)):
        case.ev = capture_run_evidence(case.run, case.assets, frame_index=index)
        dispatcher = _dispatcher(case)
        result = _query(dispatcher, selection={"ids": [40]})
        numeric, base, _ = dispatcher.take_numeric_projection(result)
        assert numeric.values == (expected,) and result.data["step"] == index + 1
        assert result.data["increment"] == 1 and result.data["native_value"] == 0.5
        refs.append(base)
    assert refs[0].frame_id != refs[1].frame_id
    assert refs[0].dataset_manifest_sha256 != refs[1].dataset_manifest_sha256
