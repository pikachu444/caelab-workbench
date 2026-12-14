"""Host-issued citations for one measured native displacement component.

The immutable receipt and actual display are local artifacts. Only the display
and a request-local alias travel with the existing bounded field response.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import uuid

from ..artifact_refs import (
    ArtifactRefV1, NumericResultV1, ProducerIdentity, ResultRefV1, canonical_json_bytes,
    canonical_sha256, validate_relative_artifact_path,
)
from ..native import result_adapters
from .query_tools import ToolResultV1, attached_run_store, field_tool_result

_PRODUCER = ProducerIdentity("caelab.assist.numeric_citations", "1.0")
_SHA = re.compile("[a-f0-9]{64}")
_MAX_BYTES = 256 * 1024
_PROJECTION = "selected-node-vector-v1"


def _require(test):
    if not test:
        raise ValueError("Numeric citation integrity mismatch")


def _same(left, right):
    # In particular, True is not a count, a node ID, or a sample of value 1.
    _require(canonical_json_bytes(left) == canonical_json_bytes(right))


def _path(root, digest):
    _require(isinstance(digest, str) and _SHA.fullmatch(digest))
    relative = f"numeric/{digest}"
    validate_relative_artifact_path(f"{root.name}/{relative}", root=root.parent)
    return root / relative


def _ref(raw, role):
    _require(0 < len(raw) <= _MAX_BYTES)
    digest = hashlib.sha256(raw).hexdigest()
    return ArtifactRefV1(
        id=f"{role}:{digest}", role=role, path=f"numeric/{digest}", sha256=digest,
        size=len(raw), producer=_PRODUCER, format_id="utf8" if role == "numeric_display" else "json",
    ).to_dict()


def _retain(root, raw, role, check):
    check()
    ref = _ref(raw, role)
    path = _path(root, ref["sha256"])
    path.parent.mkdir(exist_ok=True, parents=True)
    try:
        with path.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        _read(root, ref, role)
    return ref


def _read(root, ref, role):
    with _path(root, ref["sha256"]).open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    _same(_ref(raw, role), ref)
    return raw


def _validate(evidence, context, policy, tool, numeric, base, projection):
    _require(_SHA.fullmatch(context) and _SHA.fullmatch(policy) and projection == _PROJECTION)
    _require(isinstance(tool, ToolResultV1) and isinstance(numeric, NumericResultV1)
             and isinstance(base, ResultRefV1) and base.field_id == "DISP"
             and base.dataset_id == "native-vtu" and base.measure == "displacement"
             and base.basis["kind"] == "global" and base.units["dimension"] == "length"
             and base.units["symbol"] and base.component.lower() in ("x", "y", "z", "d1", "d2", "d3"))
    _same(base.to_dict(), numeric.ref.to_dict())
    _same(base.operator, {"id": "identity", "version": "1", "params": {}})
    _same(numeric.counts, {"total": 1, "valid": 1, "expected": 1, "missing": 0})
    _require(numeric.status == "available" and not numeric.reason_codes and not numeric.warnings
             and numeric.values_ref is None and numeric.values and len(numeric.values) == 1
             and numeric.values[0] is not None and math.isfinite(numeric.values[0])
             and not numeric.sample_coordinates)
    audit = numeric.operator_provenance
    ids = base.selection["ids"]
    _require(len(ids) == 1 and type(ids[0]) is int)
    _same(ids, audit["entity_ids"])
    ref_sha = canonical_sha256(base.to_dict(), exclude_keys=())
    _require(all(audit[k] == ref_sha for k in (
        "base_ref_sha256", "requested_ref_sha256", "base_quantity_ref_sha256", "requested_quantity_ref_sha256")))
    provenance = tool.provenance
    _require(provenance["request_context_hash"] == context
             and provenance["run_id"] == evidence["run_id"] == base.source_run_id
             and base.source_receipt_sha256 == audit["job_sha256"])
    _same(provenance["frame_index"], audit["frame_index"])
    _same(audit["frame_index"], evidence["frame_index"])
    for artifact in base.source_artifacts:
        stored = f"{evidence['id']}/data/{artifact.path}"
        _require(provenance["source_hashes"].get(stored) == artifact.sha256)
    operator = tool.data["operator"]
    _require(operator in ("identity", "values") and isinstance(tool.call_id, str) and tool.call_id
             and math.isfinite(tool.elapsed_ms) and tool.elapsed_ms >= 0)
    expected = field_tool_result(numeric, projection, call_id=tool.call_id, operator=operator, op_id=None,
                                 cap=1, provenance=provenance, elapsed_ms=tool.elapsed_ms)
    _same(expected.to_dict(), tool.to_dict())
    _require(not tool.to_bounded_json()[1])


def _display_v1(numeric):
    ref = numeric.ref
    audit = numeric.operator_provenance
    value = json.dumps(numeric.values[0], allow_nan=False)
    return (f"CalculiX DISP {ref.component} (global) = {value} {ref.units['symbol']}"
            f" | node={ref.selection['ids'][0]} | identity v1 | valid=1/1"
            f" | frame_index={audit['frame_index']} | step={audit['step']} | increment={audit['increment']}"
            f" | {audit['coordinate_kind']}={audit['native_value']} | run={ref.source_run_id}"
            f" | ref={audit['requested_ref_sha256']}")


def _record(context, policy, numeric, tool_ref, numeric_ref, display_ref):
    ref = numeric.ref
    source = {
        "tool_result_ref": tool_ref, "numeric_result_ref": numeric_ref, "source_result_ref": ref.to_dict(),
        "request_ref_sha256": numeric.operator_provenance["requested_ref_sha256"], "projection_id": _PROJECTION,
        "locator": {"artifact_id": numeric_ref["id"], "json_pointer": "/values/0",
                    "index": None, "shape": None, "dtype": None, "mask_ref": None},
        "scalar_value": numeric.values[0], "operator": ref.operator["id"], "operator_version": ref.operator["version"],
        "unit": ref.units["symbol"], "dimension": ref.units["dimension"], "unit_status": "declared",
        "basis": dict(ref.basis), "measure": ref.measure, "counts": {"valid": 1, "total": 1}, "truncated": False,
    }
    record = {
        "schema_version": 1, "citation_kind": "numeric_result", "request_context_hash": context,
        "role_policy_sha256": policy, "source_labels": ["result_summary"], "source": source,
        "renderer_id": "cae-native-displacement", "renderer_version": "1",
        "display_ref": display_ref, "text_sha256": display_ref["sha256"],
    }
    key = canonical_sha256(record, exclude_keys=())
    record["citation_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"caelab/citation/v1/{key}"))
    return record


def lookup_displacement(root, evidence, node, component):
    """Read the currently available original. No tool dispatch, receipt or history write."""
    _require(type(node) is int and node > 0 and component in ("D1", "D2", "D3"))
    store = attached_run_store(root, evidence["run_id"])
    _require(store is not None)
    pinned = result_adapters.pin_evidence_vtu(store, evidence, root)
    _require(pinned.consistent_displacement_unit)
    numeric = result_adapters.read_pinned_field(
        store, pinned, "DISP", component=component, operator="identity",
        selection={"kind": "node_ids", "ids": [node]}, projections=(_PROJECTION,),
    )
    _require(numeric.status == "available" and not numeric.reason_codes and numeric.values
             and numeric.values[0] is not None and numeric.ref.basis["kind"] == "global")
    return numeric


def build_record(root, *, evidence, request_context_hash, role_policy_sha256, tool_result, projection,
                 run_store=None, check_cancelled=None):
    """Retain an actual host read before constructing any delivery alias."""
    check = check_cancelled or (lambda: None)
    check()
    root = Path(root)
    numeric, base, projection_id = projection
    _validate(evidence, request_context_hash, role_policy_sha256, tool_result, numeric, base, projection_id)
    if run_store is None:
        run_store = attached_run_store(root, evidence["run_id"])
    _require(run_store is not None)
    result_adapters.freeze_displacement_source(run_store, evidence, root, numeric, check=check)
    text = _display_v1(numeric)
    tool_ref = _retain(root, canonical_json_bytes(tool_result.to_dict()), "tool_result", check)
    numeric_ref = _retain(root, canonical_json_bytes(numeric.to_dict()), "numeric_result", check)
    display_ref = _retain(root, text.encode("utf8"), "numeric_display", check)
    check()
    return _record(request_context_hash, role_policy_sha256, numeric, tool_ref, numeric_ref, display_ref), text


def resolve_record(root, record, *, evidence, request_context_hash, role_policy_sha256, check_cancelled=None):
    """Verify archived data only. Return the original UTF-8 text, never a substitute."""
    check = check_cancelled or (lambda: None)
    check()
    root = Path(root)
    try:
        source = record["source"]
        tool_ref = source["tool_result_ref"]
        numeric_ref = source["numeric_result_ref"]
        tool_raw = _read(root, tool_ref, "tool_result")
        numeric_raw = _read(root, numeric_ref, "numeric_result")
        display = _read(root, record["display_ref"], "numeric_display").decode("utf8")
        tool = ToolResultV1(**json.loads(tool_raw))
        numeric = NumericResultV1.from_dict(json.loads(numeric_raw))
        base = ResultRefV1.from_dict(source["source_result_ref"])
        _require(tool_raw == canonical_json_bytes(tool.to_dict()))
        _require(numeric_raw == canonical_json_bytes(numeric.to_dict()))
        _validate(evidence, request_context_hash, role_policy_sha256, tool, numeric, base, source["projection_id"])
        expected = _record(request_context_hash, role_policy_sha256, numeric, tool_ref, numeric_ref, record["display_ref"])
        _same(expected, record)
        _require(display == _display_v1(numeric))
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError) as exc:
        raise ValueError("Invalid numeric citation") from exc
    check()
    result_adapters.verify_archived_displacement(evidence, root, numeric, check=check)
    check()
    return display, tool.to_dict()
