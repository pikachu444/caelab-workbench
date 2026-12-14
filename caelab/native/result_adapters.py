"""Registered numeric result queries over verified RunStore bundles."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import os
from pathlib import Path

import numpy as np

from ..artifact_refs import (ArtifactRefV1, DatasetManifestV1, NumericResultV1, ProducerIdentity,
                             ResultRefV1, canonical_sha256, read_safe_npy_v2)
from ..result_readers import ResultError, no_checkpoint
from ..result_readers import opencourant_history, vtk_fields
from ..result_summary import finite_summary, format_native_evidence
from . import converters, operations, results
from .operations import (_original_reader, artifact_path, decode_json, load_completed_operation, owning_store, read_object, resolve_result_ref,
                         sha256_file, verify_artifact, with_input_snapshot)
from .run_store import RunStore

_SPATIAL_READERS = {"OC-ANIM-1": vtk_fields.read_vtk, "VTU-1": vtk_fields.read_vtu}
_OPERATORS = {"identity", "values", "min", "max", "mean", "norm"}
_CANONICAL_OPERATOR = {"id": "identity", "version": "1", "params": {}}
NATIVE_VTU_ID = "native-vtu"
_NATIVE_PRODUCER = ProducerIdentity("caelab.native.results", "1")


def _completed(store, operation_id, source_run_id, check):
    if source_run_id is None:
        if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise ResultError("PATH_ESCAPE", "invalid operation ID")
        derived = artifact_path(store.root, ".derived")
        runs = [path.parent.name for path in derived.glob(f"*/{operation_id}")]
        if len(runs) != 1:
            raise ResultError("SOURCE_CHANGED", "operation does not identify one source run")
        source_run_id = runs[0]
    return load_completed_operation(store, source_run_id, operation_id, check=check)


def inspect_dataset(store: RunStore, operation_id_or_ref, *, source_run_id=None, consumer_kind=None,
                    check_cancelled=None) -> DatasetManifestV1:
    """Inspect a completed dataset by immutable reference or operation ID."""
    if isinstance(operation_id_or_ref, ResultRefV1):
        dataset = resolve_result_ref(store, operation_id_or_ref, check_cancelled=check_cancelled)["dataset"]
    else:
        _, _, dataset, _ = _completed(owning_store(store), operation_id_or_ref, source_run_id,
                                      check_cancelled or no_checkpoint)
    if consumer_kind not in (None, "field", "history"):
        raise ResultError("UNSUPPORTED_CAPABILITY", str(consumer_kind))
    if consumer_kind is not None and dataset.dataset_kind != consumer_kind:
        raise ResultError("UNSUPPORTED_OBSERVABLE", f"{consumer_kind} consumer cannot read {dataset.dataset_kind}")
    return dataset


def _registered_output(folder, receipt, ref, check):
    if ref.to_dict() not in receipt["outputs"]:
        raise ResultError("HASH_MISMATCH", f"unregistered dataset artifact {ref.path}", availability="corrupt")
    return verify_artifact(folder, ref, check=check)


def _history_column(folder, receipt, field_id, check):
    records = [ArtifactRefV1.from_dict(value) for value in receipt["outputs"]
               if value["path"] == "outputs/history-columns.json"]
    if len(records) != 1:
        raise ResultError("INVALID_DATASET", "history column metadata is missing")
    record = read_object(_registered_output(folder, receipt, records[0], check))
    if type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        raise ResultError("UNSUPPORTED_CAPABILITY", "unknown history binding schema")
    column = record.get("fields", {}).get(field_id)
    if column is None:
        raise ResultError("UNSUPPORTED_FIELD", field_id)
    return column


def _unit(receipt, dimension):
    value = receipt["units"].get(dimension, receipt["units"].get("stress", "unknown") if dimension == "pressure" else "unknown")
    if isinstance(value, dict):
        return {**value, "symbol": value.get("symbol", value.get("unit", "unknown")), "dimension": dimension}
    return {"symbol": value, "dimension": dimension}


def _find_location(dataset, frame_id, field_id):
    if dataset.dataset_kind == "history":
        locations = [item for item in dataset.series if item.series_id == frame_id and field_id in item.field_ids]
    else:
        locations = [item for item in dataset.frames if item["frame_id"] == frame_id and
                     (field_id in item["fields"] or field_id in item["element_fields"])]
    if len(locations) != 1:
        raise ResultError("UNSUPPORTED_FIELD", f"{frame_id}: {field_id}")
    return locations[0]


def _require_archived_one_point_hex8(store, folder, receipt, entity_id, check):
    source = artifact_path(store.root, receipt["source_run_id"])
    frozen = read_object(artifact_path(folder, receipt["source_receipt_ref"]["path"]))
    frozen = with_input_snapshot(frozen, artifact_path(folder, "inputs/input-snapshot.json"))
    _, _, formulations = converters._rad_snapshot_metadata(source, frozen, check, animation=False)
    if formulations.get(str(entity_id)) != "hex8_1pt":
        raise ResultError("UNSUPPORTED_OBSERVABLE", "archived one-point Lagrangian HEX8 evidence is required for IPpoint")


def _semantics(store, folder, receipt, dataset, frame_id, field_id, check):
    item = _find_location(dataset, frame_id, field_id)
    if dataset.dataset_kind == "history":
        column = _history_column(folder, receipt, field_id, check)
        binding = column["binding"]
        association = {"Global": "global", "Solid": "element", "Node": "point"}[binding["output_type"]]
        location = {"association": association}
        if binding["entity_id"] is not None:
            location["entity_id"] = binding["entity_id"]
        if "semantics" not in column and _original_reader(receipt):
            quantity = binding["quantity"]
            units = {"symbol": binding["unit"]}
            if association == "element" and quantity in {"stress", "strain"}:
                _require_archived_one_point_hex8(store, folder, receipt, binding["entity_id"], check)
                location["integration_point"] = "IPpoint"
                units["dimension"] = "pressure" if quantity == "stress" else "strain"
            shear = "tensor" if quantity == "stress" else "unknown"
            return item, location, binding["basis"], binding["measure"], shear, units, "unknown", binding
        semantics = column["semantics"]
        if association == "point":
            location["integration_point"] = "none"
        if "integration_point" in semantics:
            if association == "element" and _original_reader(receipt):
                _require_archived_one_point_hex8(store, folder, receipt, binding["entity_id"], check)
            location["integration_point"] = semantics["integration_point"]
        return item, location, semantics["basis"], semantics["measure"], (
            "tensor" if binding["quantity"] == "stress" else "unknown"), {
                "symbol": semantics["unit"], "dimension": semantics["unit_dimension"]}, "unknown", binding
    association = "point" if field_id in item["fields"] else "element"
    location = {"association": association}
    if association == "point":
        location["integration_point"] = "none"
    layer = re.search(r"\((upper|lower|layer__[1-9][0-9]*)\)", field_id)
    if layer:
        location["layer"] = layer[1]
    if "Stress" in field_id or field_id == "STRESS":
        measure, dimension, shear = "Cauchy", "pressure", "tensor"
        if _original_reader(receipt):
            dimension = "stress"
    elif "Strain" in field_id or field_id == "TOSTRAIN":
        measure, dimension, shear = "unknown", "strain", "unknown"
    elif field_id in {"Displacement", "DISP"}:
        measure, dimension, shear = "displacement", "length", "unknown"
    elif field_id in {"Velocity", "VELO"}:
        measure, dimension, shear = "velocity", "velocity", "unknown"
    elif field_id in {"EROSION_STATUS", "Scalar:EROSION_STATUS"}:
        measure, dimension, shear = "erosion_status", "dimensionless", "unknown"
    else:
        measure, dimension, shear = "unknown", "unknown", "unknown"
    basis = "element_local" if field_id.startswith("2DELEM_") else "global"
    return item, location, basis, measure, shear, _unit(receipt, dimension), item["geometry_state"], None


def make_result_ref(store: RunStore, source_run_id: str, operation_id: str, frame_id: str, field_id: str,
                    *, component=None, selection=None, basis=None, operator=None, coverage=None) -> ResultRefV1:
    """Pin a user's exact frame, field and selection to the completed bundle."""
    store = owning_store(store)
    folder, receipt, dataset, _ = load_completed_operation(store, source_run_id, operation_id)
    return _operation_ref(store, folder, receipt, dataset, frame_id, field_id, component=component,
                          selection=selection, basis=basis, operator=operator, coverage=coverage)


def _operation_ref(store, folder, receipt, dataset, frame_id, field_id, *, component=None, selection=None,
                   basis=None, operator=None, coverage=None):
    _, location, native_basis, measure, shear, units, geometry, binding = _semantics(
        store, folder, receipt, dataset, frame_id, field_id, no_checkpoint)
    if binding is not None and component is None:
        component = binding["component"]
    default_operator = _CANONICAL_OPERATOR if binding is None else {"id": "curve_extract", "version": "1", "params": {}}
    reason = "MEASURE_UNKNOWN" if measure == "unknown" else "PROFILE_NOT_PHYSICALLY_VERIFIED"
    selection = selection or {}
    selection_id = _selection_id(selection)
    if _original_reader(receipt) and _legacy_payload_reference(selection, selection_id) is not None:
        _selection(store, folder, receipt, selection, location, no_checkpoint, legacy=True)
    elif selection_id is not None:
        _, revision, payload_sha = _saved_selection(store, receipt, selection, location, no_checkpoint,
                                                    pinning=True)
        selection = {**selection, "revision_sha256": revision}
        if payload_sha is not None:
            selection["payload_sha256"] = payload_sha
    elif "ids" in selection:
        revision = _selection_digest(selection, selection["ids"])
        _verify_selection_revision(selection, revision, required=False)
        selection = {**selection, "revision_sha256": revision}
    elif selection:
        raise ResultError("HASH_MISMATCH", "selection has no registered payload or inline IDs")
    return ResultRefV1(
        source_run_id=receipt["source_run_id"], source_node_id=receipt["source_node_id"],
        source_receipt_sha256=receipt["source_receipt_sha256"],
        source_receipt_ref=ArtifactRefV1.from_dict(receipt["source_receipt_ref"]), operation_id=receipt["id"],
        operation_manifest_sha256=canonical_sha256(receipt, exclude_keys=()), dataset_id=dataset.dataset_id,
        dataset_manifest_sha256=canonical_sha256(dataset.to_dict(), exclude_keys=()),
        source_artifacts=tuple(ArtifactRefV1.from_dict(item) for item in receipt["source_artifacts"]),
        frame_id=frame_id, field_id=field_id, component=component, selection=selection or {},
        location=location, basis={"kind": basis or native_basis}, measure=measure, shear_convention=shear,
        units=units, geometry_state=geometry, operator=operator or default_operator, coverage=coverage or {},
        eligibility={"fit": False, "reason_codes": [reason]},
    )


def _selection_payload(directory, descriptor, check):
    if not isinstance(descriptor, Mapping):
        raise ResultError("SCHEMA_MISMATCH", "invalid selection payload reference")
    relative = descriptor.get("path")
    path = artifact_path(directory, relative)
    fmt = descriptor.get("format_id")
    if "format_id" in descriptor:
        if not isinstance(fmt, str) or not fmt.strip():
            raise ResultError("SCHEMA_MISMATCH", "invalid selection payload format_id")
        fmt = fmt.lower()
    suffix = path.suffix.lower()
    json_formats = {"json", "caelab.selection.v1"}
    npy_formats = {"npy", "npy-v2", "numpy.npy.v2"}
    if fmt is not None and fmt not in json_formats | npy_formats:
        raise ResultError("SCHEMA_MISMATCH", "selection payload must be JSON or NPY")
    if (suffix == ".json" and (fmt is None or fmt in json_formats)) or (not suffix and fmt in json_formats):
        is_npy = False
    elif (suffix == ".npy" and (fmt is None or fmt in npy_formats)) or (not suffix and fmt in npy_formats):
        is_npy = True
    else:
        raise ResultError("SCHEMA_MISMATCH", "selection payload format_id does not match file suffix")
    try:
        check()
        size = path.stat().st_size
        if "size" in descriptor and size != descriptor["size"]:
            raise ResultError("HASH_MISMATCH", "selection payload size changed")
        if is_npy:
            if sha256_file(path, check) != descriptor.get("sha256"):
                raise ResultError("HASH_MISMATCH", "selection payload bytes changed")
            array = read_safe_npy_v2(path, root=directory)
            if array.ndim != 1 or array.dtype.kind not in "iu":
                raise ResultError("SCHEMA_MISMATCH", "selection payload must be a one-dimensional integer array")
            payload = array.tolist()
        else:
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != descriptor.get("sha256"):
                raise ResultError("HASH_MISMATCH", "selection payload bytes changed")
            payload = decode_json(raw)
    except FileNotFoundError as exc:
        raise ResultError("HASH_MISMATCH", "selection payload is missing") from exc
    return path, payload


def _selection_id(selection):
    entity_ref = selection.get("entity_selection_ref", {})
    if not isinstance(entity_ref, Mapping):
        raise ResultError("SCHEMA_MISMATCH", "invalid entity selection reference")
    legacy = entity_ref.get("selection_id", entity_ref.get("id"))
    selection_id = selection.get("selection_id", legacy)
    if legacy is not None and selection_id != legacy:
        raise ResultError("HASH_MISMATCH", "conflicting selection identifiers")
    return selection_id


def _selection_reference(selection):
    for scope in (selection, selection.get("entity_selection_ref", {})):
        for key in ("artifact_ref", "payload_ref"):
            if key in scope:
                return scope[key]
    return None


def _legacy_payload_reference(selection, selection_id):
    entity_ref = selection.get("entity_selection_ref", {})
    if "revision_sha256" in selection or "revision_sha256" in entity_ref:
        return None
    reference = _selection_reference(selection)
    if reference is None and selection_id is not None and "sha256" in entity_ref:
        reference = {"path": "payload.json", "sha256": entity_ref["sha256"]}
    return reference


def _selection_digest(descriptor, payload):
    return canonical_sha256({"selection": {k: v for k, v in descriptor.items() if k != "revision_sha256"},
                             "payload": payload}, exclude_keys=())


def _verify_selection_revision(descriptor, digest, *, required=True):
    entity_ref = descriptor.get("entity_selection_ref", {})
    if not isinstance(entity_ref, Mapping):
        raise ResultError("SCHEMA_MISMATCH", "invalid entity selection reference")
    if "entity_selection_ref" in descriptor and "revision_sha256" not in entity_ref:
        raise ResultError("HASH_MISMATCH", "entity selection reference has no revision_sha256")
    revision = descriptor.get("revision_sha256")
    nested = entity_ref.get("revision_sha256")
    for present, expected in (("revision_sha256" in descriptor, revision),
                              ("revision_sha256" in entity_ref, nested)):
        if present and expected != digest:
            raise ResultError("HASH_MISMATCH", "selection revision changed")
    if required and revision is None and nested is None:
        raise ResultError("HASH_MISMATCH", "selection has no revision digest")


def _saved_selection(store, receipt, selection, location, check, *, pinning=False):
    selection_id = _selection_id(selection)
    if not isinstance(selection_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", selection_id):
        raise ResultError("PATH_ESCAPE", f"invalid selection ID {selection_id!r}")
    directory = artifact_path(store.root, f"selections/{selection_id}")
    path = artifact_path(directory, "selection.json")
    if not path.is_file():
        path = artifact_path(directory, "payload.json")
    check()
    try:
        raw = path.read_bytes()
        saved = decode_json(raw)
        if not isinstance(saved, dict):
            raise ValueError("expected a JSON object")
    except FileNotFoundError as exc:
        raise ResultError("HASH_MISMATCH", f"missing selection {selection_id}") from exc
    except (OSError, ValueError) as exc:
        raise ResultError("SCHEMA_MISMATCH", f"selection {selection_id}: {exc}") from exc
    if saved.get("schema", saved.get("schema_id")) != "caelab.selection.v1":
        raise ResultError("SCHEMA_MISMATCH", "expected caelab.selection.v1")
    entity = {"point": "node", "element": "element"}.get(location["association"])
    aliases = {"node": ("node", "nodes", "node_ids"), "element": ("element", "elements", "element_ids")}
    if saved.get("entity_kind") not in aliases.get(entity, ()):
        raise ResultError("OBSERVABLE_MISMATCH", "selection entity kind")
    run_id, mesh_revision = saved.get("run_id"), saved.get("mesh_revision")
    expected_revision = receipt.get("source_mesh_revision") or receipt["source_input_revision"]
    if ((run_id is None and mesh_revision is None)
            or (run_id is not None and run_id != receipt["source_run_id"])
            or (mesh_revision is not None and mesh_revision != expected_revision)):
        raise ResultError("SOURCE_MISMATCH", "selection run or mesh revision")
    file_sha = hashlib.sha256(raw).hexdigest()
    if "sha256" in selection and file_sha != selection["sha256"]:
        raise ResultError("HASH_MISMATCH", "saved selection digest")
    payload_ref = saved.get("payload_ref")
    reference = _selection_reference(selection)
    if payload_ref is None:
        payload = saved.get("ids")
        if reference is not None:
            verified_path, _ = _selection_payload(directory, reference, check)
            if verified_path != path:
                raise ResultError("HASH_MISMATCH", "caller selection artifact differs from the saved selection")
    else:
        if not isinstance(payload_ref, dict) or "ids" in saved:
            raise ResultError("SCHEMA_MISMATCH", "invalid selection payload reference")
        payload_path, payload = _selection_payload(directory, payload_ref, check)
        if reference is not None:
            checked, _ = _selection_payload(directory, reference, check)
            if checked != payload_path:
                raise ResultError("HASH_MISMATCH", "caller selection artifact differs from the saved payload")
    ids = payload.get("ids") if isinstance(payload, dict) else payload
    if not isinstance(ids, (list, tuple)):
        raise ResultError("SCHEMA_MISMATCH", "selection IDs must be a list")
    digest = _selection_digest(saved, payload)
    _verify_selection_revision(saved, digest)
    _verify_selection_revision(selection, digest, required=False)
    payload_sha = file_sha if path.name == "payload.json" and payload_ref is None else None
    if "payload_sha256" in selection and selection["payload_sha256"] != payload_sha:
        raise ResultError("HASH_MISMATCH", "saved selection payload bytes changed")
    if payload_sha is not None and not pinning and "payload_sha256" not in selection and reference is None:
        raise ResultError("HASH_MISMATCH", "single-file selection has no payload byte digest")
    return ids, digest, payload_sha


def _legacy_selection_payload(store, folder, receipt, selection, selection_id, reference, location, check):
    if selection_id is not None and (not isinstance(selection_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", selection_id)):
        raise ResultError("PATH_ESCAPE", f"invalid selection ID {selection_id!r}")
    if not isinstance(reference, Mapping):
        raise ResultError("SCHEMA_MISMATCH", "invalid legacy selection reference")
    digest, path = reference.get("sha256"), reference.get("path")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ResultError("HASH_MISMATCH", "legacy selection has no payload byte digest")
    source = selection.get("selection_source", selection.get("entity_selection_ref", {}).get("selection_source"))
    explicit_ref = _selection_reference(selection) is not None
    if source in ("store", "run_store"):
        roots = (store.root,)
    elif source == "operation" or explicit_ref:
        roots = (folder,)
    else:
        roots = (folder, store.root)
    directories = []
    for root in roots:
        if selection_id is not None and isinstance(path, str) and "/" not in path:
            directories.append(artifact_path(root, f"selections/{selection_id}"))
            if not explicit_ref:
                continue  # A historical digest without a path pins the selected ID's payload.
        directories.append(root)
    for directory in directories:
        try:
            _, payload = _selection_payload(directory, reference, check)
        except ResultError as exc:
            if exc.code == "HASH_MISMATCH" and isinstance(exc.__cause__, FileNotFoundError):
                continue
            raise
        except ValueError as exc:
            raise ResultError("SCHEMA_MISMATCH", "invalid legacy selection payload") from exc
        if not isinstance(payload, dict):
            return payload
        schema = payload.get("schema", payload.get("schema_id"))
        if schema not in (None, "caelab.selection.v1"):
            raise ResultError("SCHEMA_MISMATCH", "expected caelab.selection.v1")
        entity_kinds = {"point": ("node", "nodes", "node_ids"), "element": ("element", "elements", "element_ids")}
        if "entity_kind" in payload and payload["entity_kind"] not in entity_kinds.get(location["association"], ()):
            raise ResultError("OBSERVABLE_MISMATCH", "selection entity kind")
        expected_revision = receipt.get("source_mesh_revision") or receipt["source_input_revision"]
        if (payload.get("run_id") not in (None, receipt["source_run_id"])
                or payload.get("mesh_revision") not in (None, expected_revision)):
            raise ResultError("SOURCE_MISMATCH", "selection run or mesh revision")
        return payload.get("ids")
    raise ResultError("HASH_MISMATCH", "legacy selection payload is missing or its bytes changed")


def _selection(store, folder, receipt, selection, location, check, *, legacy=False, legacy_inline=False):
    ids = selection.get("ids")
    kind = selection.get("kind")
    entity = {"point": "node", "element": "element"}.get(location["association"])
    selection_id = _selection_id(selection)
    reference = _legacy_payload_reference(selection, selection_id) if legacy else None
    if reference is not None or selection_id is not None:
        if ids is not None:
            raise ResultError("OBSERVABLE_MISMATCH", "selection has two ID lists")
        if reference is not None:
            ids = _legacy_selection_payload(store, folder, receipt, selection, selection_id, reference, location, check)
        else:
            ids, digest, _ = _saved_selection(store, receipt, selection, location, check)
            _verify_selection_revision(selection, digest)
    elif ids is not None:
        _verify_selection_revision(selection, _selection_digest(selection, ids), required=not legacy_inline)
    if ids is None and selection:
        raise ResultError("HASH_MISMATCH", "selection does not identify a pinned payload")
    if ids is not None and not isinstance(ids, (list, tuple)):
        raise ResultError("SCHEMA_MISMATCH", "selection IDs must be a list")
    expected = f"{entity}_ids" if entity else None
    if kind not in (None, expected) or ("count" in selection and selection["count"] != len(ids)):
        raise ResultError("OBSERVABLE_MISMATCH", "selection association or count")
    return ids


def _operator(ref):
    op = ref.operator.get("id")
    if (not isinstance(op, str) or ref.operator.get("version", "1") != "1"
            or ref.operator.get("params", {}) or set(ref.operator) - {"id", "version", "params"}):
        raise ResultError("UNSUPPORTED_OBSERVABLE", "unregistered operator or parameters")
    return op


def _validate_semantics(ref, location, basis, measure, shear, units, geometry, binding, item):
    if any(ref.location.get(key, "none" if key == "integration_point" else None) != expected
           for key, expected in location.items()) or ref.geometry_state != geometry:
        raise ResultError("SEMANTIC_MISMATCH", "result location or geometry state")
    for key in ("integration_point", "ip"):
        if key in ref.location and ref.location[key] != location.get("integration_point", "none"):
            raise ResultError("SEMANTIC_MISMATCH", "unsupported integration point")
    if "layer" not in location and ref.location.get("layer") not in (None, "", "none"):
        raise ResultError("SEMANTIC_MISMATCH", "field does not have a shell layer")
    if ref.measure.casefold() != measure.casefold() or ref.shear_convention != shear:
        raise ResultError("MEASURE_UNKNOWN", "result measure or shear convention is not verified")
    if ref.eligibility.get("fit") or ref.eligibility.get("fit_eligible"):
        raise ResultError("SEMANTIC_MISMATCH", "reader profile does not authorize fitting")
    for key in ("dimension", "unit_dimension"):
        if key in ref.units and ref.units[key] != units.get("dimension"):
            raise ResultError("SEMANTIC_MISMATCH", "result unit dimension differs from the field")
    if ref.units.get("symbol", ref.units.get("unit", "unknown")) != units["symbol"]:
        raise ResultError("UNIT_UNKNOWN", "result unit differs from the dataset declaration")
    if "scale_to_si" in ref.units and ref.units["scale_to_si"] != units.get("scale_to_si"):
        raise ResultError("UNIT_UNKNOWN", "result unit scale differs from the dataset declaration")
    requested_basis = ref.basis.get("kind")
    orientation = ref.basis.get("orientation_sha256")
    if "orientation_sha256" in ref.basis and (
            not isinstance(orientation, str) or not re.fullmatch(r"[0-9a-f]{64}", orientation)
            or requested_basis != "element_local" or location["association"] != "element"
            or binding is not None or orientation != item.get("orientation_sha256")):
        raise ResultError("SEMANTIC_MISMATCH", "orientation does not match the field basis")
    if requested_basis != basis and not (basis == "element_local" and requested_basis == "global"):
        raise ResultError("UNSUPPORTED_BASIS", str(requested_basis))
    if binding is not None and ref.component != binding["component"]:
        raise ResultError("OBSERVABLE_MISMATCH", "history column component")


def _verified_reader(receipt, legacy_manifest, check):
    profile = receipt["adapter"]["id"]
    if receipt["adapter"]["version"] != "1" or profile not in {*_SPATIAL_READERS, "OC-TH4-1"}:
        raise ResultError("UNSUPPORTED_CAPABILITY", "unregistered numeric reader")
    adapter_sha = receipt["adapter"].get("code_sha256")
    top_sha = receipt.get("adapter_code_sha256")
    expected_reader = receipt.get("reader_code_sha256", receipt.get("adapter_code_sha256", adapter_sha))
    recorded = [value for value in (receipt.get("reader_code_sha256"), top_sha, adapter_sha) if value is not None]
    if expected_reader is None and recorded:
        expected_reader = recorded[0]
    active_reader = converters.reader_code_sha256(profile, check)
    original_reader = legacy_manifest and _original_reader(receipt)
    if (any(value != recorded[0] for value in recorded[1:])
            or not original_reader and active_reader != expected_reader):
        raise ResultError("HASH_MISMATCH", "active reader code differs from the operation receipt")
    return profile, original_reader, active_reader, expected_reader


def read_result(store: RunStore, ref: ResultRefV1, *, check_cancelled=None, live_stale=None) -> NumericResultV1:
    """Read the pinned numeric selection with the reference preserved verbatim."""
    check = check_cancelled or no_checkpoint
    if isinstance(ref, ResultRefV1) and not ref.eligibility.get("query", True):
        raise ResultError("SEMANTIC_MISMATCH", "Quantity reference is not query-eligible")
    store = owning_store(store)
    resolved = resolve_result_ref(store, ref, check_cancelled=check, live_stale=live_stale)
    folder, receipt, dataset = (resolved[key] for key in ("operation_dir", "operation", "dataset"))
    profile, original_reader, active_reader, expected_reader = _verified_reader(receipt, resolved["legacy_manifest"], check)
    item, location, basis, measure, shear, units, geometry, binding = _semantics(
        store, folder, receipt, dataset, ref.frame_id, ref.field_id, check)
    _validate_semantics(ref, location, basis, measure, shear, units, geometry, binding, item)
    op = _operator(ref)
    normalized = "identity" if op == "values" else op
    base_operator = {"id": "curve_extract", "version": "1", "params": {}} if binding else _CANONICAL_OPERATOR
    base_hash = canonical_sha256(ref.with_operator(base_operator).to_dict(), exclude_keys=())
    requested_hash = canonical_sha256(ref.to_dict(), exclude_keys=())
    coordinates = ()
    audit = {"id": normalized, "version": "1", "params": {}, "base_quantity_ref_sha256": base_hash,
             "requested_quantity_ref_sha256": requested_hash, "base_ref_sha256": base_hash,
             "requested_ref_sha256": requested_hash}
    if original_reader:
        audit.update(reader_code_sha256=active_reader, recorded_reader_code_sha256=expected_reader)
    eroded = ()
    if dataset.dataset_kind == "history":
        if profile != "OC-TH4-1" or op != "curve_extract" or ref.selection:
            raise ResultError("UNSUPPORTED_OBSERVABLE", "history supports curve_extract over the original sample rows")
        values_ref = ArtifactRefV1.from_dict(_history_column(folder, receipt, ref.field_id, check)["values_ref"])
        arrays = []
        for artifact in (item.coordinate_ref, item.source_row_index_ref, values_ref):
            path = _registered_output(folder, receipt, artifact, check)
            arrays.append(read_safe_npy_v2(path, root=folder))
        times, rows, values = arrays
        if (any(array.shape != (item.row_count,) for array in arrays)
                or rows.dtype.kind not in "iu" or not np.array_equal(rows, np.arange(item.row_count))):
            raise ResultError("INVALID_DATASET", "history artifact row counts or source indices")
        opencourant_history._times(times)
        opencourant_history.require_coverage(times, ref.coverage.get("time_interval"))
        coordinates = tuple(map(float, times))
        count = item.row_count
        audit["column_binding"] = binding
    else:
        if profile not in _SPATIAL_READERS or op not in _OPERATORS:
            raise ResultError("UNSUPPORTED_OBSERVABLE", "unregistered spatial reader or operator")
        source = _registered_output(folder, receipt, ArtifactRefV1.from_dict(item["artifact_ref"]), check)
        options = receipt["options"]
        kwargs = {}
        if profile == "OC-ANIM-1":
            kwargs["exact_required_set"] = options.get("exact_required_set")
            kwargs["expected"] = options.get("expected_mesh")
            kwargs["erosion_active_value"] = options.get("erosion_active_value", options.get("active_erosion_status"))
        else:
            kwargs["node_id_policy"] = options.get("node_id_policy")
        grid = _SPATIAL_READERS[profile](source, check_cancelled=check, **kwargs)
        metadata = vtk_fields.sample_metadata(grid)
        if (grid.time != item["time"] and (not original_reader or item["time"] is not None)
                or any(item.get(key) != val for key, val in metadata.items() if key in item or not original_reader)):
            raise ResultError("HASH_MISMATCH", "frame TIME differs from its registered value")
        ids = _selection(store, folder, receipt, ref.selection, location, check,
                         legacy=resolved["legacy_manifest"], legacy_inline=original_reader)
        if location["association"] == "point" and "entity_id" in ref.location:
            entity_id = ref.location["entity_id"]
            if type(entity_id) is not int or entity_id <= 0 or (ids is not None and tuple(ids) != (entity_id,)):
                raise ResultError("SEMANTIC_MISMATCH", "point entity_id differs from the selected IDs")
            ids = (entity_id,)
        values, entity_ids, coverage = vtk_fields.query_field(
            grid, ref.field_id, ids=ids, component=ref.component, operator=op, basis=ref.basis["kind"],
            units={"unit": units["symbol"], "components": ref.units.get("components")}, check_cancelled=check,
            include_coverage=True)
        count = coverage["total"]
        eroded = coverage["eroded_ids"]
        values_ref = None
        audit.update(entity_ids=entity_ids, shape=values.shape, frame_time=grid.time, **metadata)
        if eroded:
            audit["eroded_ids"] = eroded
    if "expected" in ref.coverage and ref.coverage["expected"] != count:
        raise ResultError("COVERAGE_INCOMPLETE", "valid sample count differs from expected coverage")
    check()
    reason_codes = (*(("MEASURE_UNKNOWN",) if measure == "unknown" else ()),
                    *(("ERODED_ELEMENTS",) if eroded else ()))
    return NumericResultV1(ref, tuple(map(float, np.ravel(values))), values_ref, coordinates,
                           {"total": count, "valid": count - len(eroded), "expected": count,
                            "missing": len(eroded), "eroded": len(eroded)},
                           resolved["availability"], reason_codes=reason_codes, operator_provenance=audit)


def _declared_unit(units, unit_source):
    symbol = units.get("symbol")
    return (isinstance(symbol, str) and symbol.strip().casefold() not in ("", "unknown")
            and isinstance(unit_source, str) and unit_source.strip().casefold() not in ("", "unknown"))


@dataclass(frozen=True)
class _PinnedRun:
    source: Path
    job: dict
    job_ref: ArtifactRefV1
    receipt_root: Path | None = field(default=None, kw_only=True)

    def declared_unit(self, units):
        return _declared_unit(units, self.job.get("unit_source"))

    def verify(self, check):
        receipts = self.receipt_root or self.source
        verify_artifact(receipts, self.job_ref, check=check)
        sidecar = self.job["snapshot"].get("input_snapshot", {})
        if sidecar and (sidecar.get("path") != operations.INPUT_SNAPSHOT
                        or sha256_file(artifact_path(receipts, operations.INPUT_SNAPSHOT), check) != sidecar.get("sha256")):
            raise ResultError("HASH_MISMATCH", "input snapshot changed")
        operations.verify_original_decks(self.source, self.job, check)
        check()


@dataclass(frozen=True)
class PinnedVTU(_PinnedRun):
    """One native frame and its immutable sources, held only for the current read."""
    frd: ArtifactRefV1
    vtu: ArtifactRefV1
    asset_root: Path
    copies: tuple[ArtifactRefV1, ...]
    grid: vtk_fields.FieldGrid
    manifest: DatasetManifestV1
    fields: dict

    @property
    def frame(self):
        frame, = self.manifest.frames
        return frame

    @property
    def coordinates(self):
        return {"frame_index": self.frame["frame_index"], **vtk_fields.sample_metadata(self.grid)}

    @property
    def supports_norm(self):
        units = _unit(self.job, "length")
        return ("DISP" in self.fields and self.declared_unit(units)
                and ("components" not in units or isinstance(units["components"], (list, tuple))
                     and tuple(units["components"]) == (units["symbol"],) * 3))

    @property
    def consistent_displacement_unit(self):
        """Check the original declaration before _unit normalizes the dimension."""
        raw = self.job["units"].get("length")
        symbol = _unit(self.job, "length")["symbol"]
        return (self.supports_norm and bool(re.fullmatch(r"[^\W\d_][\w./*^-]{0,31}", symbol))
                and (not isinstance(raw, Mapping) or (raw.get("dimension", "length") == "length"
                                                      and raw.get("unit", symbol) == symbol)))

    def verify(self, check):
        for ref in (self.frd, self.vtu):
            verify_artifact(self.source, ref, check=check)
        for ref in self.copies:
            verify_artifact(self.asset_root, ref, check=check)
        super().verify(check)

    def native_ref(self, field, component, selection):
        # The operation here is the real solver job. No POST operation or files are created.
        frame_id = self.frame["frame_id"]
        _, location, basis, measure, shear, units, geometry, _ = _semantics(
            None, self.source, self.job, self.manifest, frame_id, field, no_checkpoint)
        if selection:
            selection = {**selection, "revision_sha256": _selection_digest(selection, selection["ids"])}
        return ResultRefV1(
            source_run_id=self.job["id"], source_node_id=self.job["node_id"],
            source_receipt_sha256=self.job_ref.sha256, source_receipt_ref=self.job_ref,
            operation_id=self.job["id"], operation_manifest_sha256=self.job_ref.sha256,
            dataset_id=NATIVE_VTU_ID, dataset_manifest_sha256=canonical_sha256(self.manifest.to_dict(), exclude_keys=()),
            source_artifacts=(self.frd, self.vtu), frame_id=frame_id, field_id=field, component=component,
            selection=selection, location=location, basis={"kind": basis}, measure=measure,
            shear_convention=shear, units=units, geometry_state=geometry, operator=_CANONICAL_OPERATOR,
            coverage={}, eligibility={"fit": False, "reason_codes": ["PROFILE_NOT_PHYSICALLY_VERIFIED"]})


def _pinned_file(source, job, evidence, asset_root, relative, role, check):
    path = artifact_path(source, relative)
    ref = operations.artifact(source, path, role, path.suffix[1:], _NATIVE_PRODUCER, check=check)
    stored = f"{evidence['id']}/data/{relative}"
    copies = [item for item in evidence["files"] if item.get("stored_path") == stored]
    if (len(copies) != 1 or copies[0].get("role") != role
            or copies[0].get("verification") != "recorded_match" or copies[0].get("size") != ref.size
            or any(copies[0].get(key) != ref.sha256 for key in ("sha256", "expected_sha256"))
            or any(snapshot.get("artifacts", {}).get(relative) != ref.sha256
                   or snapshot.get("outputs", {}).get(relative, ref.sha256) != ref.sha256
                   for snapshot in (job["snapshot"], evidence["input_manifest"]))):
        raise ResultError("HASH_MISMATCH", "attached file and native run disagree")
    copy = replace(ref, path=stored)
    if path != artifact_path(asset_root, stored):
        verify_artifact(asset_root, copy, check=check)
    return ref, copy


def _global_nodal_basis(source, job, check):
    # CCX *NODE FILE defaults to GLOBAL=YES. With a nodal transform and a
    # local request anywhere (including inherited steps), the VTU alone
    # cannot establish a common global basis for all nodes.
    transform = local = False
    for path in operations.snapshot_deck_paths(source, job):
        with path.open("rb") as stream:
            for index, raw in enumerate(stream):
                if not index % 2048:
                    check()
                line = b"".join(raw.upper().split())
                keyword, _, params = line.partition(b",")
                transform |= keyword == b"*TRANSFORM"
                if keyword in (b"*NODEFILE", b"*NODEOUTPUT"):
                    local |= b"GLOBAL=NO" in params
    return not (transform and local)


def _native_fields(reader, frame, grid, global_basis, check):
    """Verify native rows and component semantics before allowing the VTU calculator."""
    if ("NativeNodeId" not in grid.point_data or not np.array_equal(grid.node_ids, list(reader.nodes))
            or not np.array_equal(grid.points, list(reader.nodes.values()))):
        raise ResultError("SOURCE_CHANGED", "FRD and VTU node identities disagree")
    profiles = {}
    nodal = vtk_fields.nodal_fields(grid)
    for field in frame.fields:
        check()
        name = field.name
        labels = tuple(item["name"] for item in field.stored)
        if name not in nodal or field.result_type != 1 or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
            continue
        if (len(labels) == 1 and field.stored[0]["type"] == 1
                and not name.startswith(("2DELEM_", "3DELEM_"))):
            projection = "selected-node-scalar-v1"
        elif (global_basis and name == "DISP" and labels == ("D1", "D2", "D3")
              and all(c["type"] == 2 and c["row"] == i and c["column"] == 0
                      for i, c in enumerate(field.stored, 1))):
            projection = "selected-node-vector-v1"
        else:
            continue
        missing = [np.nan] * len(labels)
        values = np.asarray([field.values.get(node, missing) for node in reader.nodes])
        if (grid.component_names.get(name) != labels
                or not np.array_equal(grid.point_data[name], values, equal_nan=True)
                or not np.array_equal(vtk_fields.valid_field_rows(grid.point_data, name),
                                      np.isfinite(values).all(axis=1))):
            raise ResultError("HASH_MISMATCH", "FRD and VTU components or coverage disagree")
        profiles[name] = {"projection": projection, "components": list(labels)}
    if not profiles:
        raise ResultError("UNSUPPORTED_FIELD", "no verified scalar or displacement samples")
    return profiles


def _verify_frd_selection(reader, evidence, frame, check):
    """Match the saved FRD section, leaving the independent final DAT sample alone."""
    idx = evidence["frame_index"]
    if evidence.get("requested_frame_index") is None and idx != len(reader.frames) - 1:
        raise ResultError("SOURCE_CHANGED", "default attachment does not select the final FRD frame")
    native = reader.frames[idx]
    ordinal = any(b.metadata["value"] <= a.metadata["value"] for a, b in zip(reader.frames, reader.frames[1:]))
    coordinate = idx if ordinal else native.metadata["value"]
    if frame.get("pvd_timestep") != coordinate:
        raise ResultError("SOURCE_CHANGED", "native PVD coordinate differs from the FRD frame")
    selected = {**native.metadata, "index": idx, "pvd_timestep": coordinate,
                "fields": [results._field_metadata(field, reader.nodes, check) for field in native.fields],
                "summary": results._summary(native, reader.nodes, check)}
    expected = format_native_evidence(evidence, {"frames": [selected]})

    def frd_section(text):
        lines = text.splitlines() if isinstance(text, str) else []
        markers = [i for i, line in enumerate(lines) if line.startswith("FRD ")]
        return lines[markers[0]:markers[-1] + 1] if markers else []

    stored = frd_section(evidence.get("summary_text"))
    if not stored or stored != frd_section(expected):
        raise ResultError("SOURCE_CHANGED", "saved FRD selection or summary disagrees with the attached frame")


def _pinned_run(store, evidence, asset_root, check):
    check()
    if (store is None or asset_root is None or evidence.get("source_kind") not in {"native_run", "run"}
            or evidence.get("solver_id") != "calculix"
            or not isinstance(evidence.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", evidence["id"])):
        raise ResultError("UNSUPPORTED_CAPABILITY", "no pinned native CalculiX run")
    source, path, job = operations.source_record(store, evidence.get("run_id"), merge_snapshot=False)
    job_ref = operations.artifact(source, path, "source_receipt", "json", _NATIVE_PRODUCER, check=check)
    if read_object(path) != job:
        raise ResultError("SOURCE_CHANGED", "run receipt changed during pinning")
    return _bind_run(source, job, job_ref, evidence, check)


def _bind_run(source, job, job_ref, evidence, check, *, receipt_root=None):
    if (job.get("id") != evidence["run_id"] or job.get("state") != "completed" or evidence.get("process_state") != "completed"
            or type(job.get("returncode")) is not int or job["returncode"] != 0
            or any(job.get(key) != evidence.get(key)
                   for key in ("solver_id", "node_id", "input_revision", "units", "unit_source"))
            or not isinstance(evidence.get("input_manifest"), Mapping)
            or job["snapshot"].get("input_snapshot") != evidence["input_manifest"].get("input_snapshot")
            or operations.source_fingerprint(job) != operations.source_fingerprint(
                {**job, "snapshot": evidence["input_manifest"]})):
        raise ResultError("SOURCE_CHANGED", "attached evidence and native run disagree")
    if receipt_root is None or job["snapshot"].get("input_snapshot"):
        job = with_input_snapshot(job, artifact_path(receipt_root or source, operations.INPUT_SNAPSHOT))
    operations.verify_original_decks(source, job, check)
    decks = list(operations._deck_entries(job["snapshot"]))
    if (not decks or not job.get("input_revision") or decks[0]["source_sha256"] != job["input_revision"]
            or any(snapshot.get("input_revision", job["input_revision"]) != job["input_revision"]
                   for snapshot in (job["snapshot"], evidence["input_manifest"]))):
        raise ResultError("SOURCE_CHANGED", "unverified solver input revision")
    return _PinnedRun(source, job, job_ref, receipt_root=receipt_root)


def pin_evidence_vtu(store, evidence, asset_root, *, check=no_checkpoint) -> PinnedVTU:
    """Verify the exact attached CCX frame without re-exporting FRD or scheduling a conversion."""
    _require_attached_frame(evidence)
    run = _pinned_run(store, evidence, asset_root, check)
    pinned = _read_attached_vtu(run, evidence, asset_root, check)
    pinned.verify(check)
    return pinned


def _require_attached_frame(evidence):
    idx = evidence.get("frame_index")
    requested = evidence.get("requested_frame_index")
    if (type(idx) is not int or idx < 0 or evidence.get("parse_state") not in ("readable", "partial")
            or requested is not None and (type(requested) is not int or requested != idx)):
        raise ResultError("UNSUPPORTED_CAPABILITY", "no pinned native CalculiX frame")


def _read_attached_vtu(pinned_run, evidence, asset_root, check):
    idx = evidence["frame_index"]
    source, job, job_ref = pinned_run.source, pinned_run.job, pinned_run.job_ref
    if job.get("parse_state") not in ("readable", "partial"):
        raise ResultError("SOURCE_CHANGED", "unreadable native frame")
    result = job.get("result", {})
    frames = result.get("frames", [])
    matches = [item for item in frames if item.get("index") == idx]
    if len(matches) != 1 or any(type(item.get("index")) is not int for item in frames):
        raise ResultError("MISSING_DATASET", "no unique native frame")
    frame = matches[0]
    relative = frame.get("vtu_file")
    files = result.get("exchange_files", [])
    if (not isinstance(relative, str) or not relative.endswith(".vtu")
            or not isinstance(files, list) or files.count(relative) != 1
            or sum(item.get("vtu_file") == relative for item in frames) != 1):
        raise ResultError("MISSING_DATASET", "no unique VTU for this native frame")
    frd, frd_copy = _pinned_file(source, job, evidence, asset_root, "model.frd", "frd", check)
    vtu, vtu_copy = _pinned_file(source, job, evidence, asset_root, relative, "exchange", check)
    with artifact_path(asset_root, frd_copy.path).open(encoding="utf-8") as stream:
        reader = results._Reader(stream, check)
        reader.read()
    grid = vtk_fields.read_vtu(artifact_path(asset_root, vtu_copy.path), check_cancelled=check)
    _, frame_index = vtk_fields._scalar(grid, "FrameIndex")
    if idx >= len(reader.frames) or type(frame_index) is not int or frame_index != idx:
        raise ResultError("SOURCE_CHANGED", "FRD and VTU frame indices disagree")
    native = reader.frames[idx]
    for key in ("step", "increment", "value", "analysis_type", "kode"):
        _, actual = vtk_fields._scalar(grid, "Native_" + key)
        if (actual is None or type(actual) is not type(frame.get(key))
                or actual != frame[key] or actual != native.metadata[key]):
            raise ResultError("SOURCE_CHANGED", "FRD, job and VTU frame coordinates disagree")
    _verify_frd_selection(reader, evidence, frame, check)
    fields = _native_fields(reader, native, grid, _global_nodal_basis(source, job, check), check)
    for field in native.fields:
        if field.name in fields:
            records = [item for item in frame.get("fields", ()) if item["name"] == field.name]
            if (len(records) != 1 or records[0].get("components") != field.components
                    or records[0].get("result_type") != field.result_type):
                raise ResultError("SOURCE_CHANGED", "native field registration and FRD disagree")
    item = {"frame_id": relative, "frame_index": idx, "artifact_ref": vtu.to_dict(),
            **vtk_fields.sample_metadata(grid), "time": grid.time, "geometry_state": "reference",
            "fields": sorted(fields), "element_fields": []}
    manifest = DatasetManifestV1(NATIVE_VTU_ID, "field", frames=(item,))
    copies = (frd_copy, vtu_copy) if pinned_run.receipt_root is None else ()
    return PinnedVTU(source, job, job_ref, frd, vtu, asset_root, copies, grid, manifest, fields,
                     receipt_root=pinned_run.receipt_root)


def matching_vtu_frame(pinned, receipt, dataset, *, check=no_checkpoint):
    """Resolve a converted VTU by source path and bytes, never by dataset order."""
    native = pinned.frame
    sources = [item for item in receipt["source_artifacts"] if item["path"] == pinned.vtu.path]
    matches = [frame for frame in dataset.frames if frame["artifact_ref"]["sha256"] == pinned.vtu.sha256]
    if (receipt["adapter"]["id"] != "VTU-1" or dataset.dataset_kind != "field"
            or receipt["source_run_id"] != pinned.job["id"] or receipt["source_node_id"] != pinned.job["node_id"]
            or receipt["units"] != pinned.job["units"]
            or len(sources) != 1 or sources[0]["sha256"] != pinned.vtu.sha256 or sources[0]["role"] != "frame_input"
            or len(matches) != 1):
        raise ResultError("OBSERVABLE_MISMATCH", "dataset does not contain the exact attached VTU")
    item = matches[0]
    aliases = {pinned.vtu.path, Path(pinned.vtu.path).name, str(native["frame_index"])}
    if (item["frame_id"] not in aliases or sum(frame["frame_id"] in aliases for frame in dataset.frames) != 1
            or item["geometry_state"] != "reference" or item["time"] != native["time"]
            or any(item.get(k) != value or type(item.get(k)) is not type(value)
                   for k, value in vtk_fields.sample_metadata(pinned.grid).items())
            or not set(pinned.fields).issubset(item["fields"])):
        raise ResultError("OBSERVABLE_MISMATCH", "dataset frame differs from the attached native coordinates")
    _verified_reader(receipt, operations._completed_manifest(receipt)[1] is None, check)
    return item["frame_id"]


def read_pinned_field(store, pinned, field, *, component, operator, selection, projections,
                      operation_id=None, check=no_checkpoint) -> NumericResultV1:
    """Read only verified native nodal values, retaining IDs and missing rows."""
    numeric, _, _ = read_pinned_projection(
        store, pinned, field, component=component, operator=operator, selection=selection,
        projections=projections, operation_id=operation_id, check=check,
    )
    return numeric


def read_pinned_projection(store, pinned, field, *, component, operator, selection, projections,
                           operation_id=None, check=no_checkpoint) -> tuple[NumericResultV1, ResultRefV1, str]:
    """Keep the base reference and registered projection of this exact field read."""
    check()
    profile = pinned.fields.get(field)
    if not profile or operator not in _OPERATORS:
        raise ResultError("UNSUPPORTED_FIELD", "unsupported nodal field or operator")
    if profile["projection"] not in projections:
        raise ResultError("POLICY_DENIED", "nodal projection is not allowed")
    vector = len(profile["components"]) == 3
    if operator == "norm":
        if not vector or component != "vector":
            raise ResultError("UNSUPPORTED_OBSERVABLE", "norm requires the verified vector component")
    elif (vector and (component or "").casefold() not in {"x", "y", "z", "d1", "d2", "d3"}
          or not vector and component is not None):
        raise ResultError("UNSUPPORTED_FIELD", "select a single stored component")
    if operation_id is None:
        base = pinned.native_ref(field, component, selection)
        status = "stale" if pinned.job.get("stale") else "available"
    else:
        folder, receipt, dataset, stale = load_completed_operation(store, pinned.job["id"], operation_id, check=check)
        frame_id = matching_vtu_frame(pinned, receipt, dataset, check=check)
        base = _operation_ref(store, folder, receipt, dataset, frame_id, field, component=component,
                              selection=selection)
        status = "stale" if stale else "available"
    op = "identity" if operator == "values" else operator
    ref = base.with_operator({"id": op, "version": "1", "params": {}})
    grid = pinned.grid
    rows = dict(zip(map(int, grid.node_ids), vtk_fields.valid_field_rows(grid.point_data, field)))
    ids = selection.get("ids", list(rows))
    if (not ids or any(type(node) is not int or node not in rows for node in ids) or len(set(ids)) != len(ids)):
        raise ResultError("OBSERVABLE_MISMATCH", "unknown, invalid or repeated node IDs")
    valid = [node for node in ids if rows[node]]
    aggregate = op in {"min", "max", "mean"}
    if not valid and aggregate:
        raise ResultError("COVERAGE_INCOMPLETE", "no finite samples for this aggregate")
    units = ref.units
    if op == "norm" and not pinned.supports_norm:
        raise ResultError("UNIT_UNKNOWN", "norm requires three matching component units")
    values = ()
    if valid:
        result, entities = vtk_fields.query_field(
            grid, field, ids=valid, component=None if op == "norm" else component, operator=op,
            basis=ref.basis["kind"], units={"unit": units["symbol"], "components": units.get("components")},
            check_cancelled=check)
        values = tuple(map(float, np.ravel(result)))
        if tuple(valid) != entities or len(values) != (1 if aggregate else len(valid)):
            raise ResultError("OBSERVABLE_MISMATCH", "nodal values and selected IDs disagree")
    if not aggregate:
        by_id = dict(zip(valid, values))
        values = tuple(by_id.get(node) for node in ids)
    if operation_id is not None:
        resolve_result_ref(store, ref, check_cancelled=check)
    pinned.verify(check)
    reasons = []
    if not pinned.declared_unit(units):
        reasons.append("UNIT_UNKNOWN")
    if ref.measure == "unknown":
        reasons.append("MEASURE_UNKNOWN")
    if len(valid) != len(ids):
        reasons.append("COVERAGE_INCOMPLETE")
    base_hash = canonical_sha256(base.to_dict(), exclude_keys=())
    requested_hash = canonical_sha256(ref.to_dict(), exclude_keys=())
    audit = {"id": op, "version": "1", "params": {}, "base_quantity_ref_sha256": base_hash,
             "requested_quantity_ref_sha256": requested_hash, "base_ref_sha256": base_hash,
             "requested_ref_sha256": requested_hash, "entity_ids": [] if aggregate else ids,
             "frd_sha256": pinned.frd.sha256,
             "vtu_sha256": pinned.vtu.sha256, "job_sha256": pinned.job_ref.sha256,
             **pinned.coordinates}
    counts = {"total": len(ids), "valid": len(valid), "expected": len(ids), "missing": len(ids) - len(valid)}
    numeric = NumericResultV1(ref, values, None, (), counts, status, reason_codes=tuple(reasons), operator_provenance=audit)
    return numeric, base, profile["projection"]


def _displacement_root(root):
    # Check the caller's root and its parents too. Resolving a junction first
    # would hide a redirect outside the saved discussion.
    root = Path(root).absolute()
    return artifact_path(Path(root.anchor), root.relative_to(root.anchor).as_posix())


def _displacement_receipts(root, ref, check):
    """Read the exact job and only its declared input snapshot, never a path from the job."""
    receipt = ref.source_receipt_ref
    if receipt != ArtifactRefV1("source_receipt:job.json", "source_receipt", "job.json",
                                ref.source_receipt_sha256, receipt.size, "json", _NATIVE_PRODUCER):
        raise ResultError("SOURCE_CHANGED", "unexpected native receipt reference")
    path = artifact_path(root, "job.json")
    if path.stat().st_size != receipt.size:
        raise ResultError("HASH_MISMATCH", "job receipt size changed")
    check()
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != receipt.sha256:
        raise ResultError("HASH_MISMATCH", "job receipt changed")
    job = decode_json(raw)
    payloads = {}
    sidecar = job["snapshot"].get("input_snapshot")
    if sidecar is not None:
        if sidecar["path"] != operations.INPUT_SNAPSHOT:
            raise ResultError("PATH_ESCAPE", "invalid input snapshot location")
        check()
        snapshot = artifact_path(root, operations.INPUT_SNAPSHOT).read_bytes()
        if (hashlib.sha256(snapshot).hexdigest() != sidecar["sha256"]
                or sidecar.get("size", len(snapshot)) != len(snapshot)):
            raise ResultError("HASH_MISMATCH", "input snapshot changed")
        payloads[operations.INPUT_SNAPSHOT] = snapshot
    payloads["job.json"] = raw
    return job, payloads


def _attached_decks(run, evidence, check):
    """Bind the original and executed decks already checked by verify_original_decks."""
    files = {}
    for item in evidence["files"]:
        files.setdefault(item["stored_path"], []).append(item)
    for index, deck in enumerate(operations._deck_entries(run.job["snapshot"])):
        check()
        role = "include" if index else "input"
        for path, digest, label in (
            (deck["source_copy"], deck["source_sha256"], role),
            (deck["execution_path"], deck["execution_sha256"], "execution_" + role),
        ):
            items = files.get(f"{evidence['id']}/data/{path}", [])
            # A legacy execution may use the original deck in place.
            if path == deck["source_copy"] == deck["execution_path"]:
                label = role
            if (len(items) != 1 or items[0]["role"] != label or items[0]["verification"] != "recorded_match"
                    or items[0]["sha256"] != digest or items[0]["expected_sha256"] != digest
                    or type(items[0]["size"]) is not int
                    or items[0]["size"] != artifact_path(run.source, path).stat().st_size):
                raise ResultError("HASH_MISMATCH", "attached input deck and native receipt disagree")


def _retain_displacement_receipts(root, source, payloads, check):
    for relative, raw in payloads.items():
        check()
        target = artifact_path(_displacement_root(root), relative)
        target.parent.mkdir(exist_ok=True, parents=True)
        check()
        target = artifact_path(_displacement_root(root), relative)
        try:
            with target.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if (target.samefile(artifact_path(source, relative)) or target.stat().st_size != len(raw)
                    or target.read_bytes() != raw):
                raise ResultError("HASH_MISMATCH", "stored receipt is not an independent matching copy")


def _displacement_source(evidence, asset_root, numeric, check, *, store=None):
    def checkpoint():
        try:
            check()
        except Exception as error:
            raise results._Abort(error) from error

    try:
        checkpoint()
        _require_attached_frame(evidence)
        ref = numeric.ref
        if (not isinstance(numeric, NumericResultV1) or ref.dataset_id != NATIVE_VTU_ID or ref.field_id != "DISP"
                or not re.fullmatch("[0-9a-f]{32}", evidence["id"])
                or not re.fullmatch("[0-9a-f]{32}", evidence["run_id"]) or evidence["run_id"] != ref.source_run_id
                or evidence["source_kind"] not in {"native_run", "run"} or evidence["solver_id"] != "calculix"):
            raise ResultError("SOURCE_CHANGED", "no attached native displacement")
        selection = ref.to_dict()["selection"]
        selection.pop("revision_sha256")
        if (set(selection) - {"kind", "ids"} or selection.get("kind", "node_ids") != "node_ids"
                or len(selection["ids"]) != 1):
            raise ResultError("OBSERVABLE_MISMATCH", "expected one explicitly selected node")

        root = _displacement_root(asset_root)
        data = artifact_path(root, f"{evidence['id']}/data")
        archive = artifact_path(root, f"{evidence['id']}/numeric/{ref.source_receipt_sha256}")
        receipts = archive
        if store is not None:
            receipts = artifact_path(_displacement_root(store.root), ref.source_run_id)
            if archive.is_relative_to(receipts) or receipts.is_relative_to(archive):
                raise ResultError("PATH_ESCAPE", "source and destination must be independent")
        job, payloads = _displacement_receipts(receipts, ref, checkpoint)
        run = _bind_run(data, job, ref.source_receipt_ref, evidence, checkpoint, receipt_root=receipts)
        if operations.INPUT_SNAPSHOT in payloads:
            snapshot = run.job["snapshot"]
            if (snapshot.get("input_snapshot_sha256") != job["snapshot"]["input_snapshot"]["sha256"]
                    or any(snapshot.get(key) != job["snapshot"].get(key)
                           for key in ("artifacts", "outputs", "input_snapshot"))):
                raise ResultError("HASH_MISMATCH", "input snapshot changed the receipt identity")
        _attached_decks(run, evidence, checkpoint)
        pinned = _read_attached_vtu(run, evidence, root, checkpoint)
        actual, _, _ = read_pinned_projection(
            None, pinned, "DISP", component=ref.component, operator="identity", selection=selection,
            projections=("selected-node-vector-v1",), check=checkpoint,
        )
        if (actual.status != "available" or actual.reason_codes or not pinned.consistent_displacement_unit
                or canonical_sha256(actual.to_dict(), exclude_keys=()) != canonical_sha256(numeric.to_dict(), exclude_keys=())):
            raise ResultError("SOURCE_CHANGED", "attached node and recorded displacement disagree")
        if store is not None:
            # Close the gap between tool dispatch and archival. Reopening
            # never touches the solver directory or the original user paths.
            operations.verify_original_decks(receipts, run.job, checkpoint)
            for output in (pinned.frd, pinned.vtu):
                verify_artifact(receipts, output, check=checkpoint)
            _retain_displacement_receipts(archive, receipts, payloads, checkpoint)
        checkpoint()
    except results._Abort as abort:
        raise abort.error
    except ResultError as exc:
        if exc.availability:
            raise
        raise ResultError(exc.code, exc.detail, availability="corrupt") from exc
    except FileNotFoundError as exc:
        raise ResultError("MISSING_DATASET", "missing archived dependency", availability="source_unavailable") from exc
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        raise ResultError("SOURCE_CHANGED", "invalid displacement source", availability="corrupt") from exc


def freeze_displacement_source(store, evidence, asset_root, numeric, *, check=no_checkpoint) -> None:
    """Retain only the local native receipts missing from an existing attachment."""
    if store is None:
        raise ResultError("MISSING_DATASET", "no native run store", availability="source_unavailable")
    _displacement_source(evidence, asset_root, numeric, check, store=store)


def verify_archived_displacement(evidence, asset_root, numeric, *, check=no_checkpoint) -> None:
    """Replay one selected native displacement from the discussion assets alone."""
    _displacement_source(evidence, asset_root, numeric, check)


_DAT_SIZE_LIMIT = 32 * 1024 * 1024
_DAT_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_DAT_AXIS_HEADER = re.compile(
    r"(?:forces|total force)\s*\(\s*fx\s*,\s*fy\s*,\s*fz\s*\)"
    r"|(?:displacements|total displacement)\s*\(\s*vx\s*,\s*vy\s*,\s*vz\s*\)", re.I)
_DAT_BLOCK = re.compile(r"(.+?)\s+for set\s+([a-z0-9_][a-z0-9_.-]{0,79})\s+and time\s+"
                        + _DAT_NUMBER, re.I | re.ASCII)
_DAT_COORDINATE = re.compile(r"(?:S T E P\s+[0-9]+(?:\s+INCREMENT\s+[0-9]+)?|INCREMENT\s+[0-9]+)")
_DAT_ROW = re.compile(rf"(?:[0-9]+\s+)?{_DAT_NUMBER}\s+{_DAT_NUMBER}\s+{_DAT_NUMBER}")


def _check_dat_records(path, check):
    """The general DAT reader tolerates ignored text. A verified total cannot."""
    pending = False
    in_block = False
    with path.open(encoding="utf-8") as stream:
        for number, raw in enumerate(stream):
            if not number % 1024:
                check()
            if len(raw) > 1024:
                raise ResultError("INVALID_DAT", "oversized DAT record")
            if not raw.endswith("\n"):
                raise ResultError("INCOMPLETE_DAT", "unterminated DAT record")
            if len(raw.splitlines()) != 1:
                raise ResultError("INVALID_DAT", "ambiguous DAT line separator")
            line = raw.strip()
            if not line:
                continue
            if _DAT_COORDINATE.fullmatch(line):
                pending = True
                in_block = False
            elif match := _DAT_BLOCK.fullmatch(line):
                if not _DAT_AXIS_HEADER.fullmatch(match[1]):
                    raise ResultError("UNSUPPORTED_DAT", "unverified DAT quantity or axes")
                pending = False
                in_block = True
            elif not in_block or not _DAT_ROW.fullmatch(line):
                raise ResultError("INVALID_DAT", "unrecognized DAT record")
    if pending:
        raise ResultError("INCOMPLETE_DAT", "final DAT frame has no data")


def _dat_force_unit(record):
    units = _unit(record, "force")
    raw = record["units"].get("force")
    if (not _declared_unit(units, record.get("unit_source"))
            or isinstance(raw, Mapping) and (raw.get("dimension", "force") != "force"
                                             or raw.get("unit", units["symbol"]) != units["symbol"])
            or not re.fullmatch(r"[^\W\d_][\w./*^-]{0,31}", units["symbol"])
            or "components" in units and units["components"] != [units["symbol"]] * 3):
        raise ResultError("UNIT_UNKNOWN", "a consistent force unit is required")
    return units


def _checked_dat(path, evidence, check, *, rows=None):
    _check_dat_records(path, check)
    dat = (results._collect_dat(path, check) if rows is None
           else results._collect_dat(path, check, total_force_rows=rows))
    if (dat["status"] != "readable" or dat["warnings"] or dat["unsupported_blocks"]
            or not dat["frame"] or dat["frame"]["value"] is None):
        raise ResultError("INVALID_DAT", "last DAT frame not fully readable")
    expected = format_native_evidence(evidence, {"dat": dat}).splitlines()
    saved = evidence["summary_text"].splitlines()
    # A relocated copy has no live job. Match the stored owner, run and
    # solver input revision in the evidence header as well as the DAT section.
    if ([line for line in expected if line.startswith("DAT ")] != [line for line in saved if line.startswith("DAT ")]
            or rows is not None and saved[:3] != expected[:3]):
        raise ResultError("SOURCE_CHANGED", "DAT differs from the attached summary")
    return dat


def _bounded_dat_totals(evidence, dat, ref, units, job_sha256, check):
    sets = {name: values["total_force"] for name, values in dat["sets"].items() if "total_force" in values}
    if not sets:
        raise ResultError("MISSING_TOTAL_FORCE", "no final DAT force totals")
    count = len(sets)
    output = {
        "status": "verified", "source": "model.dat", "quantity": "total_force", "selection": "final_frame",
        "evidence_id": evidence["id"], "run_id": evidence["run_id"], "frame": dat["frame"],
        "units": {"symbol": units["symbol"], "dimension": "force"}, "unit_source": evidence["unit_source"],
        "sets": {}, "counts": {"total": count, "valid": count, "returned": 0}, "truncated": True,
        "dat_sha256": ref.sha256, "job_sha256": job_sha256, "size_bytes": ref.size, "fit": False,
    }
    for name, values in sets.items():
        check()
        if len(output["sets"]) == 16:
            break
        output["sets"][name] = dict(zip(("x", "y", "z"), values, strict=True))
        output["counts"]["returned"] = len(output["sets"])
        output["truncated"] = len(output["sets"]) < count
        if len(json.dumps(output, ensure_ascii=False, allow_nan=False)) > 4096:
            del output["sets"][name]
            output["counts"]["returned"] -= 1
            output["truncated"] = True
            break
    if not output["sets"]:
        raise ResultError("DAT_OUTPUT_LIMIT", "no complete set fits the evidence budget")
    return output


def pin_evidence_dat_totals(store, evidence, asset_root, *, check=no_checkpoint) -> dict:
    """Read only original set totals from the last DAT frame, independently of FRD."""
    try:
        files = [item for item in evidence["files"] if item.get("role") == "dat"]
        if len(files) != 1 or type(files[0].get("size")) is not int:
            raise ResultError("MISSING_DATASET", "no unique attached DAT")
        if files[0]["size"] >= _DAT_SIZE_LIMIT:
            raise ResultError("DAT_SIZE_LIMIT_32_MIB", "DAT exceeds the verified reader budget")
        pinned = _pinned_run(store, evidence, asset_root, check)
        if artifact_path(pinned.source, "model.dat").stat().st_size >= _DAT_SIZE_LIMIT:
            raise ResultError("DAT_SIZE_LIMIT_32_MIB", "DAT exceeds the verified reader budget")
        ref, copy = _pinned_file(pinned.source, pinned.job, evidence, asset_root, "model.dat", "dat", check)
        units = _dat_force_unit(pinned.job)
        path = artifact_path(asset_root, copy.path)
        dat = _checked_dat(path, evidence, check)
        if canonical_sha256(finite_summary(dat), exclude_keys=()) != canonical_sha256(
                pinned.job["result"]["dat"], exclude_keys=()):
            raise ResultError("SOURCE_CHANGED", "DAT differs from the solver receipt")
        output = _bounded_dat_totals(evidence, dat, ref, units, pinned.job_ref.sha256, check)
        verify_artifact(asset_root, copy, check=check)
        verify_artifact(pinned.source, ref, check=check)
        pinned.verify(check)
        return output
    except (TimeoutError, RuntimeError):
        raise
    except ResultError as exc:
        return {"status": "unverified", "reason": exc.code}
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
        return {"status": "unverified", "reason": "INVALID_DAT"}


def _archived_dat_ref(evidence):
    if (evidence["source_kind"] not in {"native_run", "run"} or evidence["solver_id"] != "calculix"
            or evidence["process_state"] != "completed" or not re.fullmatch("[0-9a-f]{32}", evidence["id"])
            or not re.fullmatch("[0-9a-f]{32}", evidence["run_id"])
            or not re.fullmatch("[0-9a-f]{64}", evidence["input_revision"])):
        raise ResultError("SOURCE_CHANGED", "missing native CalculiX origin")
    stored = f"{evidence['id']}/data/model.dat"
    files = [item for item in evidence["files"] if item.get("role") == "dat" or item.get("stored_path") == stored]
    if len(files) != 1 or files[0]["role"] != "dat" or files[0]["stored_path"] != stored:
        raise ResultError("MISSING_DATASET", "no unique attached DAT")
    item, manifest = files[0], evidence["input_manifest"]
    if type(item["size"]) is not int or item["size"] <= 0:
        raise ResultError("INVALID_DAT", "invalid attached DAT size")
    if item["size"] >= _DAT_SIZE_LIMIT:
        raise ResultError("DAT_SIZE_LIMIT_32_MIB", "DAT exceeds the verified reader budget")
    if (item["verification"] != "recorded_match" or item["expected_sha256"] != item["sha256"]
            or manifest.get("input_revision", evidence["input_revision"]) != evidence["input_revision"]
            or manifest["artifacts"]["model.dat"] != item["sha256"]
            or manifest.get("outputs", {}).get("model.dat", item["sha256"]) != item["sha256"]):
        raise ResultError("HASH_MISMATCH", "attached DAT and recorded run disagree", availability="corrupt")
    return ArtifactRefV1("dat:model.dat", "dat", stored, item["sha256"], item["size"], "dat", _NATIVE_PRODUCER)


def verified_dat_rows(evidence, asset_root, totals, *, check=no_checkpoint) -> dict:
    """Locate the final force rows from a verified delivery in the retained DAT.

    The caller verifies delivery and its job hash against the original request.
    No live job or FRD is consulted. Row numbers are one-based and component
    tokens retain the solver's original precision, signs and exponents.
    """
    def checkpoint():
        # Keep callback failures distinct from malformed data, including in
        # _collect_dat's own OSError/ValueError recovery.
        try:
            check()
        except Exception as error:
            raise results._Abort(error) from error

    try:
        checkpoint()
        root = Path(asset_root)
        ref = _archived_dat_ref(evidence)
        units = _dat_force_unit(evidence)
        if (totals["evidence_id"] != evidence["id"] or totals["run_id"] != evidence["run_id"]
                or totals["dat_sha256"] != ref.sha256 or totals["size_bytes"] != ref.size
                or not re.fullmatch("[0-9a-f]{64}", totals["job_sha256"])):
            raise ResultError("SOURCE_CHANGED", "delivery and attachment disagree")
        path = verify_artifact(root, ref, check=checkpoint)
        rows = {}
        dat = _checked_dat(path, evidence, checkpoint, rows=rows)
        expected = _bounded_dat_totals(evidence, dat, ref, units, totals["job_sha256"], checkpoint)
        if canonical_sha256(expected, exclude_keys=()) != canonical_sha256(totals, exclude_keys=()):
            raise ResultError("SOURCE_CHANGED", "delivered totals do not match the attached final DAT frame")
        verify_artifact(root, ref, check=checkpoint)
        return {name: rows[name] for name in expected["sets"]}
    except results._Abort as abort:
        raise abort.error
    except (ResultError, TimeoutError, RuntimeError):
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
        raise ResultError("INVALID_DAT", "unreadable DAT attachment or delivery") from exc
