"""Collect OpenRadioss listings and publish frame VTUs from decoded animations."""
from __future__ import annotations

from collections import Counter
from functools import cache
from itertools import accumulate, count
import math
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np

from ..result_readers import ResultError, opencourant_history, vtk_fields
from .results import _array, _write_xml


_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?"
_ENERGY_LABELS = {
    "kinetic_energy": r"KINETIC(?:\s+ENERGY)?",
    "internal_energy": r"INTERNAL(?:\s+ENERGY)?",
    "hourglass_energy": r"HOURGLASS(?:\s+ENERGY)?",
    "total_energy": r"TOTAL(?:\s+ENERGY)?",
    "energy_error": r"(?:TOTAL\s+)?ENERGY\s+ERROR",
}
_FAILURES = (
    (re.compile(r"\bNEGATIVE\s+VOLUME\b", re.I), "negative volume"),
    (re.compile(r"\bRUNAWAY\s+(?:ENERGY|ERROR)\b", re.I), "runaway energy/error"),
    (re.compile(r"\b(?:ERROR|ABNORMAL)\s+TERMINATION\b", re.I), "error termination"),
    (re.compile(r"\bFATAL\s+(?:ERROR|MESSAGE)\b", re.I), "fatal error"),
)


def parse_radioss_starter(path: Path) -> dict:
    """Return the keyword blocks present in a Radioss Starter deck."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    blocks: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("/") or stripped.startswith("//"):
            continue
        keyword = stripped.split()[0].rstrip("/").upper()
        if keyword and keyword not in blocks:
            blocks.append(keyword)
    return {"path": str(Path(path)), "blocks": blocks, "text": text}


def _parse_cycle_table_header(header_line: str) -> list[str]:
    raw_tokens = re.findall(r"\S+", header_line.upper())
    cols: list[str] = []
    i = 0
    while i < len(raw_tokens):
        tok = raw_tokens[i]
        if tok == "K-ENERGY" and i + 1 < len(raw_tokens) and raw_tokens[i + 1] in ("T", "R"):
            cols.append(f"K-ENERGY_{raw_tokens[i + 1]}")
            i += 2
        elif tok == "TOTAL" and i + 1 < len(raw_tokens) and raw_tokens[i + 1] == "MASS":
            cols.append("TOTAL_MASS")
            i += 2
        elif tok == "MASS" and i + 1 < len(raw_tokens) and raw_tokens[i + 1] == "ADDED":
            cols.append("MASS_ADDED")
            i += 2
        else:
            cols.append(tok)
            i += 1
    return cols


def parse_radioss_output(path: Path) -> dict[str, float]:
    """Extract the last explicitly labelled global-energy values or cycle-table KPIs from an Engine listing."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    values: dict[str, float] = {}
    has_explicit_energy = False
    for key, label in _ENERGY_LABELS.items():
        pattern = re.compile(rf"{label}(?:\s*\([^)]*\))?\s*(?:=|:)?\s*({_NUMBER})\s*%?", re.I)
        matches = pattern.findall(text)
        if matches:
            value = float(matches[-1].replace("D", "E").replace("d", "e"))
            if math.isfinite(value):
                values[key] = value
                has_explicit_energy = True

    # Parse OpenRadioss standard Engine cycle table lines:
    # CYCLE TIME TIME-STEP ELEMENT ERROR I-ENERGY K-ENERGY T K-ENERGY R EXT-WORK [MAS.ERR]
    # Enforce preceding header validation and defense against corrupted/incomplete trailing rows.
    in_cycle_table = False
    cycle_header_cols: list[str] = []
    last_valid_cycle: dict[str, float] | None = None
    cycle_table_corrupted = False

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        # Header detection
        if (
            re.search(r"\bCYCLE\b", stripped, re.I)
            and re.search(r"\bTIME\b", stripped, re.I)
            and re.search(r"\b(?:I-ENERGY|ERROR|K-ENERGY)\b", stripped, re.I)
        ):
            in_cycle_table = True
            cycle_table_corrupted = False
            cycle_header_cols = _parse_cycle_table_header(stripped)
            continue

        # Section end detection
        if (
            re.search(r"\b(?:NORMAL|ERROR)\s+TERMINATION\b", stripped, re.I)
            or re.search(r"\bELAPSED\s+TIME\b", stripped, re.I)
            or stripped.startswith("---")
            or stripped.startswith("===")
            or re.search(r"\bTOTAL NUMBER OF CYCLES\b", stripped, re.I)
        ):
            in_cycle_table = False
            continue

        if in_cycle_table:
            row_tokens = re.findall(r"\S+", stripped)
            if not row_tokens:
                continue

            # Check if line begins with a cycle number (digits)
            if re.match(r"^\d+$", row_tokens[0]):
                # Detect corrupted values: NaN, Inf, ***
                if any(re.search(r"(?:NaN|Inf|\*{3,})", tok, re.I) for tok in row_tokens):
                    last_valid_cycle = None
                    cycle_table_corrupted = True
                    continue

                # Truncated row check: if row has fewer tokens than expected columns
                if len(row_tokens) < len(cycle_header_cols):
                    last_valid_cycle = None
                    cycle_table_corrupted = True
                    continue

                try:
                    elem_idx = cycle_header_cols.index("ELEMENT") if "ELEMENT" in cycle_header_cols else None
                    col_values: dict[str, str] = {}
                    if elem_idx is not None:
                        num_after = len(cycle_header_cols) - 1 - elem_idx
                        if len(row_tokens) < elem_idx + num_after + 1:
                            last_valid_cycle = None
                            cycle_table_corrupted = True
                            continue
                        for c, tok in zip(cycle_header_cols[:elem_idx], row_tokens[:elem_idx]):
                            col_values[c] = tok
                        col_values["ELEMENT"] = " ".join(row_tokens[elem_idx : len(row_tokens) - num_after])
                        for c, tok in zip(cycle_header_cols[elem_idx + 1 :], row_tokens[len(row_tokens) - num_after :]):
                            col_values[c] = tok
                    else:
                        for c, tok in zip(cycle_header_cols, row_tokens):
                            col_values[c] = tok

                    c_val = float(col_values["CYCLE"])
                    t_val = float(col_values["TIME"].replace("D", "E").replace("d", "e"))

                    entry: dict[str, float] = {
                        "printed_cycle": c_val,
                        "printed_time": t_val,
                    }

                    if "ERROR" in col_values:
                        err_str = col_values["ERROR"].rstrip("%").replace("D", "E").replace("d", "e")
                        entry["energy_error"] = float(err_str)

                    if "I-ENERGY" in col_values:
                        entry["internal_energy"] = float(col_values["I-ENERGY"].replace("D", "E").replace("d", "e"))

                    kt = None
                    kr = None
                    if "K-ENERGY_T" in col_values:
                        kt = float(col_values["K-ENERGY_T"].replace("D", "E").replace("d", "e"))
                        entry["kinetic_energy_t"] = kt
                    if "K-ENERGY_R" in col_values:
                        kr = float(col_values["K-ENERGY_R"].replace("D", "E").replace("d", "e"))
                        entry["kinetic_energy_r"] = kr

                    if kt is not None and kr is not None:
                        entry["kinetic_energy"] = kt + kr
                    elif kt is not None:
                        entry["kinetic_energy"] = kt
                    elif "K-ENERGY" in col_values:
                        entry["kinetic_energy"] = float(col_values["K-ENERGY"].replace("D", "E").replace("d", "e"))

                    if "EXT-WORK" in col_values:
                        entry["external_work"] = float(col_values["EXT-WORK"].replace("D", "E").replace("d", "e"))

                    if "MAS.ERR" in col_values:
                        entry["mass_error"] = float(col_values["MAS.ERR"].replace("D", "E").replace("d", "e"))

                    if all(math.isfinite(v) for v in entry.values()):
                        last_valid_cycle = entry
                        cycle_table_corrupted = False
                    else:
                        last_valid_cycle = None
                        cycle_table_corrupted = True
                except (ValueError, TypeError, KeyError):
                    last_valid_cycle = None
                    cycle_table_corrupted = True

    if last_valid_cycle and not cycle_table_corrupted:
        values["printed_cycle"] = last_valid_cycle["printed_cycle"]
        values["printed_time"] = last_valid_cycle["printed_time"]

        # Only populate energy metrics from cycle table if no explicit energy scalar labels were present
        if not has_explicit_energy:
            for k in ("internal_energy", "kinetic_energy", "kinetic_energy_t", "kinetic_energy_r", "energy_error"):
                if k in last_valid_cycle:
                    values[k] = last_valid_cycle[k]

        for diag_key in ("external_work", "mass_error"):
            if diag_key in last_valid_cycle and diag_key not in values:
                values[diag_key] = last_valid_cycle[diag_key]

        if "cycle" not in values:
            values["cycle"] = last_valid_cycle["printed_cycle"]
        if "time" not in values:
            values["time"] = last_valid_cycle["printed_time"]

    total_cycles_match = re.search(r"TOTAL NUMBER OF CYCLES\s*:\s*(\d+)", text, re.I)
    if total_cycles_match:
        try:
            values["total_cycles"] = float(total_cycles_match.group(1))
        except (ValueError, TypeError):
            pass

    return values


def detect_radioss_failure(text: str, *, return_code: int | None = None) -> str | None:
    if return_code not in (None, 0):
        return f"OpenRadioss exited with return code {return_code}"
    for pattern, description in _FAILURES:
        if pattern.search(text):
            return description
    return None


def _read_ascii_animation(path: Path, checkpoint) -> tuple[dict[int, tuple[float, float, float]], dict[int, tuple[int, ...]]]:
    nodes: dict[int, tuple[float, float, float]] = {}
    cells: dict[int, tuple[int, ...]] = {}
    next_id = 1
    with path.open("rb") as stream:
        if not re.search(rb"(?im)^\s*(?:NODE|TETRA|TET4)[\s,]", stream.read(4096)):
            return {}, {}
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            checkpoint()
            fields = re.split(r"[\s,]+", line.strip())
            try:
                if fields[0].upper() == "NODE" and len(fields) == 5:
                    nodes[int(fields[1])] = tuple(float(value) for value in fields[2:5])
                elif fields[0].upper() in {"TETRA", "TET4"} and len(fields) in {5, 6}:
                    cell_id = int(fields[1]) if len(fields) == 6 else next_id
                    cells[cell_id] = tuple(int(value) for value in fields[-4:])
                    next_id = max(next_id, cell_id + 1)
            except ValueError:
                continue
    if any(not all(math.isfinite(v) for v in xyz) for xyz in nodes.values()):
        return {}, {}
    if any(node_id not in nodes for cell in cells.values() for node_id in cell):
        return {}, {}
    return nodes, cells


def _find_converter(tool, installation) -> Path | None:
    from ..connections import _registered_path, _registry

    names = (tool, f"{tool}_win64.exe", f"{tool}.exe", f"{tool}_linux64_gf", f"{tool}_linux64")
    candidates = [installation, os.environ.get("CAELAB_OPENCOURANT")]
    registry, _ = _registry()
    entry = registry.get("programs", {}).get("opencourant")
    registered = registry.get("env", {}).get("CAELAB_OPENCOURANT") or (entry.get("path") if isinstance(entry, dict) else None)
    if isinstance(registered, str):
        try:
            candidates.append(_registered_path(registered, registry))
        except ValueError:
            pass
    for value in filter(None, candidates):
        path = Path(value).expanduser()
        roots = (path, path / "exec", path / "bin") if path.is_dir() else (path.parent, path.parent.parent / "exec")
        for folder in roots:
            for name in names:
                if found := shutil.which(str(folder / name)):
                    return Path(found).resolve()
    return next((Path(found).resolve() for name in names if (found := shutil.which(name))), None)


def _find_anim_to_vtk(installation=None) -> Path | None:
    return _find_converter("anim_to_vtk", installation)


def _frame_ids(arrays, names, size, original_name):
    source = next((arrays[name] for name in names if name in arrays), None)
    if source is None:
        return list(range(1, size + 1)), None
    if source.shape != (size, 1) or source.dtype.kind not in "iu":
        raise ResultError("INVALID_DATASET", f"invalid ID array {names[0]}")
    native = list(map(int, source.ravel()))
    frequencies = Counter(native)
    # Auxiliary entities may have no source ID or share a producer ID.
    # Retain unique IDs and use unused positive IDs for the remaining rows.
    assigned = (i for i in count(1) if i not in frequencies)
    ids = [i if i > 0 and frequencies[i] == 1 else next(assigned) for i in native]
    if ids != native:
        return ids, dict(zip(ids, native))
    original = arrays.get(original_name)
    if original is not None and original.shape == (size, 1) and original.dtype.kind in "iu":
        return ids, dict(zip(ids, map(int, original.ravel())))
    return ids, None


def _write_vtu(path: Path, nodes, cells, *, frame_index=0, time_value=None, displacements=None,
               cell_types=None, source_node_ids=None, source_element_ids=None,
               point_fields=None, cell_fields=None, nodal_source=None, checkpoint=lambda: None) -> None:
    from functools import partial

    array = partial(_array, checkpoint=checkpoint)
    root = ET.Element("VTKFile", type="UnstructuredGrid", version="0.1", byte_order="LittleEndian")
    grid = ET.SubElement(root, "UnstructuredGrid")
    field_data = ET.SubElement(grid, "FieldData")
    array(field_data, "FrameIndex", [frame_index], integer=True).set("NumberOfTuples", "1")
    if nodal_source == "native":
        array(field_data, "RadiossNativeNodalVonMises", [1], integer=True).set("NumberOfTuples", "1")
    if time_value is not None:
        array(field_data, "Native_value", [time_value]).set("NumberOfTuples", "1")
        array(field_data, "Native_analysis_type", [1], integer=True).set("NumberOfTuples", "1")
    piece = ET.SubElement(grid, "Piece", NumberOfPoints=str(len(nodes)), NumberOfCells=str(len(cells)))
    ordered = sorted(nodes)
    point_data = ET.SubElement(piece, "PointData")
    array(point_data, "NativeNodeId", ordered, integer=True)
    if source_node_ids is not None:
        array(point_data, "RadiossNodeId", (source_node_ids[node] for node in ordered), integer=True)
    if displacements is not None:
        array(point_data, "DISP", (value for node in ordered for value in displacements[node]),
              3, component_names=("D1", "D2", "D3"))
    if point_fields:
        source_order = {node: i for i, node in enumerate(nodes)}
        permutation = [source_order[node] for node in ordered]
        for name, (values, components) in point_fields.items():
            array(point_data, name, values[permutation].ravel(), len(components), component_names=components)
    cell_data = ET.SubElement(piece, "CellData")
    array(cell_data, "NativeElementId", cells, integer=True)
    if source_element_ids is not None:
        array(cell_data, "RadiossElementId", (source_element_ids[cell] for cell in cells), integer=True)
    for name, (values, components) in (cell_fields or {}).items():
        array(cell_data, name, values.ravel(), len(components), integer=values.dtype.kind in "iu",
              component_names=components)
    array(ET.SubElement(piece, "Points"), "Coordinates", (value for node in ordered for value in nodes[node]), 3)
    index = {node_id: offset for offset, node_id in enumerate(ordered)}
    cell_node = ET.SubElement(piece, "Cells")
    array(cell_node, "connectivity", (index[node] for cell in cells.values() for node in cell), integer=True)
    array(cell_node, "offsets", accumulate(map(len, cells.values())), integer=True)
    array(cell_node, "types", (10 for _ in cells) if cell_types is None else cell_types, integer=True)
    ET.indent(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_xml(root, path)


_VM_NAMES = ("VON_MISES", "1DELEM_Von_Mises", "2DELEM_Von_Mises", "3DELEM_Von_Mises", "SPHELEM_Von_Mises")
_GPS_VM_NAMES = ("GPS1_Von_Mises", "GPS2_Von_Mises")
_TENSOR_COMPONENTS = ("SXX", "SXY", "SXZ", "SYX", "SYY", "SYZ", "SZX", "SZY", "SZZ")


def _animation_fields(grid, checkpoint):
    point_fields, cell_fields = {}, {}
    velocity_name = next((name for name in ("Velocity", "VELO") if name in grid.point_data), None)
    if velocity_name is not None:
        velocity = grid.point_data[velocity_name]
        if velocity.shape != grid.points.shape:
            raise ResultError("INVALID_DATASET", "invalid velocity vectors")
        valid = vtk_fields.valid_field_rows(grid.point_data, velocity_name)
        velocity = np.where(valid[:, None], velocity, np.nan)
        point_fields["Velocity"] = (velocity, ("V1", "V2", "V3"))

    part_ids = grid.cell_data.get("PART_ID")
    if part_ids is not None:
        if part_ids.shape != (len(grid.cells), 1) or part_ids.dtype.kind not in "iu":
            raise ResultError("INVALID_DATASET", "invalid PART_ID array")
        cell_fields["PART_ID"] = (part_ids, ("ID",))

    masks = grid.family_masks
    active = np.ones(len(grid.cells), dtype=bool)
    if (erosion_name := vtk_fields.erosion_field(grid)) is not None:
        erosion = grid.cell_data[erosion_name]
        if erosion.shape != (len(grid.cells), 1) or erosion.dtype.kind not in "iu":
            raise ResultError("INVALID_DATASET", "invalid erosion status array")
        cell_fields["EROSION_STATUS"] = (erosion, ("STATUS",))
        active = erosion[:, 0] == grid.active_erosion_status
    merged = np.full(len(grid.cells), np.nan)
    for name in _VM_NAMES:
        values = grid.cell_data.get(name)
        if values is None:
            continue
        if values.shape != (len(grid.cells), 1):
            raise ResultError("INVALID_DATASET", f"invalid {name} scalar array")
        valid = active & vtk_fields.valid_field_rows(grid.cell_data, name)
        if name != "VON_MISES":
            valid &= masks[name.split("_", 1)[0]]
            cell_fields[name] = (np.where(valid[:, None], values, np.nan), ("VM",))
        use = valid & ~np.isfinite(merged)
        merged[use] = values[use, 0]

    stored_native_vm = "RadiossNativeNodalVonMises" in grid.field_data
    nodal_names = ["VON_MISES", *_GPS_VM_NAMES]
    nodal_names.insert(1 if stored_native_vm else len(nodal_names), "VON_MISES_NODAL")
    nodal_source = "cell_mean"
    nodal = None
    for name in nodal_names:
        values = grid.point_data.get(name)
        if values is None:
            continue
        if values.shape != (len(grid.points), 1):
            raise ResultError("INVALID_DATASET", f"invalid {name} scalar array")
        values = np.where(vtk_fields.valid_field_rows(grid.point_data, name)[:, None], values, np.nan)
        if name in _GPS_VM_NAMES:
            point_fields[name] = (values, ("VM",))
        if nodal is None:
            nodal = values
            if name != "VON_MISES_NODAL" or stored_native_vm:
                nodal_source = "native"
    if any(name in grid.cell_data for name in _VM_NAMES):
        cell_fields["VON_MISES"] = (merged[:, None], ("VM",))
        if nodal is None:
            totals = np.zeros(len(grid.points))
            counts = np.zeros(len(grid.points), dtype=int)
            for index in np.flatnonzero(np.isfinite(merged)):
                checkpoint()
                points = list(grid.cells[index])
                totals[points] += merged[index]
                counts[points] += 1
            nodal = np.divide(totals, counts, out=np.full_like(totals, np.nan), where=counts > 0)[:, None]
    if nodal is not None:
        point_fields["VON_MISES_NODAL"] = (nodal, ("VM",))

    for arrays, names, target in ((grid.point_data, grid.component_names, point_fields),
                                  (grid.cell_data, grid.cell_component_names, cell_fields)):
        for name, values in arrays.items():
            if "stress" not in name.lower() or values.shape[1] not in (6, 9):
                continue
            defaults = _TENSOR_COMPONENTS if values.shape[1] == 9 else tuple(f"C{i}" for i in range(1, 7))
            components = tuple(label or default for label, default in zip(names.get(name, defaults), defaults))
            valid = vtk_fields.valid_field_rows(arrays, name)
            if target is cell_fields:
                valid &= active & masks.get(name.split("_", 1)[0], active)
                valid &= vtk_fields.shell_layer_mask(
                    grid, name, assume_coverage=grid.profile != "OC-ANIM-1" or "Coverage_" + name in arrays)
                if grid.profile == "OC-ANIM-1" and name == "3DELEM_Stress" and values.shape[1] == 9:
                    values = vtk_fields.native_solid_tensor(values).reshape(-1, 9)
            values = np.where(valid[:, None], values, np.nan)
            target[name] = (values, components)
    return point_fields, cell_fields, nodal_source


def _read_exchange_frame(path: Path, checkpoint, shell_nip):
    legacy = path.suffix.lower() == ".vtk"
    grid = (vtk_fields.read_animation_geometry(path, check_cancelled=checkpoint) if legacy
            else vtk_fields.read_vtu(path, node_id_policy="one_based", check_cancelled=checkpoint))
    node_ids, source_node_ids = _frame_ids(
        grid.point_data, ("NativeNodeId", "NODE_ID", "node_id"), len(grid.points), "RadiossNodeId")
    element_ids, source_element_ids = _frame_ids(
        grid.cell_data, ("NativeElementId", "ELEMENT_ID"), len(grid.cells), "RadiossElementId")
    numbered_layers = [name for name in grid.cell_data if (vtk_fields.shell_layer_number(name) or 0) > 1]
    if numbered_layers:
        native_ids = bool({"NativeElementId", "ELEMENT_ID"} & grid.cell_data.keys())
        require_archive = legacy and any("Coverage_" + name not in grid.cell_data for name in numbered_layers)
        grid.shell_nip_by_id = shell_nip(native_ids, require_archive)
        grid.element_ids = (element_ids if source_element_ids is None
                            else [source_element_ids[element] for element in element_ids])
    displacement = grid.point_data.get("Displacement" if legacy else "DISP")
    points = grid.points
    geometry_state = "deformed" if legacy else "stored"
    if displacement is not None:
        if displacement.shape != points.shape or not np.isfinite(displacement).all():
            raise ResultError("INVALID_DATASET", "invalid displacement vectors")
        if legacy:
            points = grid.reference_points
            if not np.isfinite(points).all():
                raise ResultError("INVALID_DATASET", "non-finite reference geometry")
        geometry_state = "reference"
    point_fields, cell_fields, nodal_source = _animation_fields(grid, checkpoint)
    return (dict(zip(node_ids, points)),
            {element_id: tuple(node_ids[index] for index in cell) for element_id, cell in zip(element_ids, grid.cells)},
            {"time_value": grid.time, "displacements": None if displacement is None else dict(zip(node_ids, displacement)),
             "cell_types": grid.cell_types, "source_node_ids": source_node_ids, "source_element_ids": source_element_ids,
             "point_fields": point_fields, "cell_fields": cell_fields,
             "geometry_state": geometry_state, "nodal_source": nodal_source})


def _frame_fields(options, node_count, cell_count, nodal_source, checkpoint):
    point_fields = dict(options.get("point_fields", {}))
    if (displacement := options.get("displacements")) is not None:
        point_fields = {"DISP": (np.asarray(list(displacement.values())), ("D1", "D2", "D3")), **point_fields}
    fields = []
    summary = {"max_displacement": None, "displacement_node_count": 0, "mesh_node_count": node_count,
               "mesh_element_count": cell_count, "max_velocity": None, "max_von_mises": None,
               "max_cell_von_mises": None, "max_nodal_von_mises": None}
    for association, arrays, coverage in (
        ("point", point_fields, {"mesh_node_count": node_count}),
        ("cell", options.get("cell_fields", {}), {"mesh_element_count": cell_count}),
    ):
        for name, (values, components) in arrays.items():
            checkpoint()
            valid = values[np.isfinite(values).all(axis=1)]
            minimums = valid.min(axis=0).tolist() if len(valid) else [None] * len(components)
            maximums = valid.max(axis=0).tolist() if len(valid) else [None] * len(components)
            bounds = [{"name": component, "minimum": minimum, "maximum": maximum}
                      for component, minimum, maximum in zip(components, minimums, maximums)]
            field = {"name": name, "association": association,
                     "components": [{"name": component, "exist": 0} for component in components],
                     "coverage": {**coverage, "record_count": len(valid)}, "summary": {"components": bounds}}
            if name in {"DISP", "Velocity"}:
                norms = np.hypot.reduce(valid, axis=1)
                maximum = max(norms[np.isfinite(norms)].tolist(), default=None)
                field["summary"]["max_magnitude"] = maximum
                if name == "DISP":
                    summary.update(max_displacement=maximum, displacement_node_count=len(valid))
                else:
                    summary["max_velocity"] = maximum
            if name == "VON_MISES":
                summary["max_cell_von_mises"] = maximums[0]
            elif association == "point" and name in ("VON_MISES_NODAL", *_GPS_VM_NAMES):
                field["source"] = nodal_source
                previous = summary["max_nodal_von_mises"]
                if maximums[0] is not None and (previous is None or maximums[0] > previous):
                    summary["max_nodal_von_mises"] = maximums[0]
            fields.append(field)
    summary["max_von_mises"] = max((summary[key] for key in ("max_cell_von_mises", "max_nodal_von_mises")
                                    if summary[key] is not None), default=None)
    return fields, summary


def _decode_animation(sidecars, checkpoint, shell_nip):
    error = None
    for path in sidecars:
        try:
            return _read_exchange_frame(path, checkpoint, shell_nip), None
        except ResultError as exc:
            error = exc.code
    return None, error


def _frame_name(path):
    return path.stem if path.suffix.lower() in {".vtk", ".vtu"} else path.name


def _frame_order(path):
    name = _frame_name(path)
    return name.casefold().rstrip("0123456789"), int(re.search(r"\d+$", name)[0])


def animation_paths(workdir):
    return sorted((path for path in workdir.iterdir()
                   if path.is_file() and re.fullmatch(r".*A\d{3,}", path.name, re.I)), key=_frame_order)


def _frame_key(path):
    name = _frame_name(path).casefold()
    indexed = re.fullmatch(r"frame-(\d+)", name)
    return f"frame-{int(indexed[1]):06d}" if indexed else name


def _publish_frames(workdir, inputs, animations, sidecars, converter, steps, batch_dir, checkpoint, shell_nip):
    frames, pending, warnings, conversion_errors = [], [], [], []
    geometry_only = False
    used_indices = {int(path.stem[6:]) for path in inputs if not animations and path.stem.lower().startswith("frame-")}
    available_indices = (index for index in count() if index not in used_indices)
    for animation in inputs:
        checkpoint()
        index = (int(animation.stem[6:]) if not animations and animation.stem.lower().startswith("frame-")
                 else next(available_indices))
        relative = f"results/frame-{index:06d}.vtu"
        existing = workdir / relative
        matching = sidecars.get(_frame_key(animation), [])
        fallback = [existing] if animations and existing.is_file() else []
        nodes, cells = _read_ascii_animation(animation, checkpoint) if animations else ({}, {})
        if nodes and cells:
            decoded, error = (nodes, cells, {}), None
        else:
            decoded, error = _decode_animation(matching if converter else [*matching, *fallback], checkpoint, shell_nip)
        if not animations or fallback:
            relative = f"results/decoded/frame-{index:06d}.vtu"
        if decoded is not None:
            frame, warning = _publish_frame(workdir, animation, inputs[-1], index, relative, decoded, checkpoint)
            frames.append(frame)
            if warning:
                geometry_only = True
                warnings.append(warning)
        elif converter is not None:
            output = batch_dir / f"animation-{index}.vtk"
            pending.append((len(steps), animation, index, relative, output, fallback))
            steps.append(_conversion_step([str(converter), animation.name], workdir, output, output))
        elif animations:
            conversion_errors.append(_undecoded(animation, error or "anim_to_vtk executable was not found"))
        else:
            warnings.append(_undecoded(animation, error))
    return frames, pending, warnings, conversion_errors, geometry_only


def _undecoded(animation, error):
    reason = f" ({error})" if error else ""
    return (f"{animation.name}: native animation payload was not decoded{reason}; "
            "use a compatible external postprocessor.")


def _publish_frame(workdir, animation, final, index, relative, decoded, checkpoint):
    nodes, cells, options = decoded
    geometry_state = options.pop("geometry_state", "reference")
    nodal_source = options.get("nodal_source")
    warning = None
    if options and options["displacements"] is None:
        warning = f"{animation.name}: animation geometry is available; no displacement vectors were output."
    _write_vtu(workdir / relative, nodes, cells, frame_index=index, checkpoint=checkpoint, **options)
    fields, summary = _frame_fields(options, len(nodes), len(cells), nodal_source, checkpoint)
    time = options.get("time_value")
    return {"index": index, "time": time, "value": time, "name": animation.name, "is_final": animation == final,
            "geometry_state": geometry_state, "vtu_file": relative, "vtu": relative, "fields": fields,
            "summary": summary}, warning


def _conversion_step(argv, cwd, stdout, output):
    return {"argv": argv, "cwd": str(cwd), "stdout": str(stdout),
            "stderr": str(stdout.with_suffix(".stderr")), "output": str(output)}


def _conversion_issue(receipt):
    if "error" in receipt:
        return f"{receipt.get('code', 'STARTUP_FAILED')}: {receipt['error']}"
    if receipt["returncode"]:
        return f"CONVERTER_EXIT: {receipt['returncode']}"
    return None


def _history_steps(workdir, sources, converter, steps, batch_dir, checkpoint):
    from .converters import _stage_file

    pending = []
    for index, source in enumerate(sources):
        folder = batch_dir / f"history-{index}"
        folder.mkdir()
        _stage_file(source, folder / "inT01", checkpoint)
        titles = workdir / f"{source.name}_TITLES"
        if titles.is_file():
            _stage_file(titles, folder / "inT01_TITLES", checkpoint)
        output = folder / "history.csv"
        pending.append((len(steps), source, index, output))
        steps.append(_conversion_step([str(converter), "inT01", "history"], folder, folder / "converter.log", output))
    return pending


def _publish_history(workdir, source, index, output, checkpoint):
    data = opencourant_history.read_th_csv(output, check_cancelled=checkpoint, positional_headers=True)
    relative = f"results/history-{index:06d}.csv"
    path = workdir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    output.replace(path)
    series = []
    for column, name in enumerate(data["raw_header"][1:], start=1):
        values = data["values"][:, column]
        series.append({"column_index": column, "name": name,
                       "values": np.where(np.isnan(values), None, values).tolist()})
    return {"source_file": source.name, "csv_file": relative, "time": data["times"].tolist(), "series": series}


def _write_pvd(workdir, frames, checkpoint):
    times = [frame["time"] for frame in frames]
    use_time = all(time is not None for time in times) and all(a < b for a, b in zip(times, times[1:]))
    root = ET.Element("VTKFile", type="Collection", version="0.1", byte_order="LittleEndian")
    collection = ET.SubElement(root, "Collection")
    for frame in frames:
        checkpoint()
        timestep = frame["time"] if use_time else frame["index"]
        frame["pvd_timestep"] = timestep
        frame["pvd_coordinate"] = "native_value" if use_time else "frame_index"
        relative = Path(frame["vtu_file"]).relative_to("results").as_posix()
        ET.SubElement(collection, "DataSet", timestep=str(timestep), group="", part="0", file=relative)
    ET.indent(root)
    relative = "results/results.pvd"
    _write_xml(root, workdir / relative)
    return relative


@contextmanager
def _conversion_folder(workdir: Path):
    """Private batch folder that is removed even while a killed converter's
    handles are still closing on Windows."""
    folder = tempfile.mkdtemp(prefix=".rad-convert-", dir=workdir)
    try:
        yield folder
    finally:
        deadline = time.monotonic() + 5
        while True:
            try:
                shutil.rmtree(folder)
                break
            except FileNotFoundError:
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


def collect_radioss_results(workdir: Path, *, check_cancelled=None, converter_installation=None, run_batch=None) -> dict:
    workdir = Path(workdir).resolve()
    checkpoint = check_cancelled or (lambda: None)
    checkpoint()
    shell_warnings: list[str] = []

    @cache
    def load_shell_nip():
        from .converters import _rad_snapshot_metadata
        from .operations import INPUT_SNAPSHOT, artifact_path, read_object, with_input_snapshot

        checkpoint()
        try:
            receipt = read_object(artifact_path(workdir, "job.json"))
            receipt = with_input_snapshot(receipt, artifact_path(workdir, INPUT_SNAPSHOT))
            mesh, _, _ = _rad_snapshot_metadata(workdir, receipt, checkpoint, animation=True, shell_topology_only=True)
            if not mesh or not mesh["shell_nip_by_id"]:
                return {}, "no archived shell integration counts"
        except TimeoutError:
            raise
        except FileNotFoundError:
            return {}, "the archived run receipt or input deck is missing"
        except (OSError, ValueError, KeyError, TypeError) as exc:
            checkpoint()
            return {}, str(exc)
        return {int(element): nip for element, nip in mesh["shell_nip_by_id"].items()}, None

    def shell_nip(native_ids, require_archive):
        counts, error = load_shell_nip() if native_ids else ({}, "native element IDs are missing")
        if require_archive and error and not shell_warnings:
            shell_warnings.append(f"Numbered shell stress coverage could not be verified: {error}")
        return counts

    listings = sorted(workdir.glob("*_0001.out")) or sorted(workdir.glob("*.out"))
    animations = animation_paths(workdir)
    histories = sorted(path for path in workdir.iterdir() if path.name.upper().endswith("T01") and path.is_file())
    rendered = sorted(path for folder in (workdir, workdir / "results") for path in folder.glob("*")
                      if path.suffix.lower() in {".vtk", ".vtu"} and path.is_file())
    sidecars = {}
    for path in rendered:
        sidecars.setdefault(_frame_key(path), []).append(path)
    inputs = (animations or sorted((paths[0] for name, paths in sidecars.items()
                                   if re.fullmatch(r".*a\d{3,}|frame-\d+", name)), key=_frame_order))
    listing_text = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in listings)
    failure = detect_radioss_failure(listing_text)
    energies = parse_radioss_output(listings[-1]) if listings else {}
    internal = energies.get("internal_energy")
    hourglass = energies.get("hourglass_energy")
    if internal is not None and hourglass is not None:
        # Product KPI required by spec.  This is HG/internal, not the distinct
        # HG/total diagnostic used by some Radioss guidance.
        energies["hourglass_ratio"] = hourglass / internal if internal != 0.0 else None
    summary = {**energies, "solver_id": "radioss"}
    warnings: list[str] = []
    conversion_errors: list[str] = []
    history: list[dict] = []

    if failure:
        warnings.append(f"OpenRadioss failure detected: {failure}")
    converter = _find_anim_to_vtk(converter_installation) if animations else None
    history_converter = _find_converter("th_to_csv", converter_installation) if histories else None
    if histories and history_converter is None:
        conversion_errors.append("T01: th_to_csv executable was not found.")
    if run_batch is None:
        from ..jobs import JobManager

        run_batch = JobManager.run_radioss_conversion_batch
    with _conversion_folder(workdir) as folder:
        batch_dir = Path(folder)
        steps = []
        frames, pending, frame_warnings, frame_errors, geometry_only = _publish_frames(
            workdir, inputs, animations, sidecars, converter, steps, batch_dir, checkpoint, shell_nip)
        warnings.extend(frame_warnings)
        conversion_errors.extend(frame_errors)
        pending_history = (_history_steps(workdir, histories, history_converter, steps, batch_dir, checkpoint)
                           if history_converter else [])
        try:
            receipts = run_batch(batch_dir, steps, check_cancelled=checkpoint) if steps else []
        except ResultError as exc:
            receipts = [{"error": str(exc), "code": exc.code} for _ in steps]
        for step, animation, index, relative, output, fallback in pending:
            checkpoint()
            error = _conversion_issue(receipts[step])
            decoded = None
            if error is None:
                decoded, error = _decode_animation([output], checkpoint, shell_nip)
            if decoded is None:
                decoded, _ = _decode_animation(fallback, checkpoint, shell_nip)
                if decoded is None:
                    conversion_errors.append(_undecoded(animation, error))
                    continue
                conversion_errors.append(f"{animation.name}: native animation conversion failed ({error}); saved VTU was used.")
            frame, warning = _publish_frame(workdir, animation, inputs[-1], index, relative, decoded, checkpoint)
            frames.append(frame)
            if warning:
                geometry_only = True
                warnings.append(warning)
        for step, source, index, output in pending_history:
            checkpoint()
            error = _conversion_issue(receipts[step])
            if error is None:
                try:
                    history.append(_publish_history(workdir, source, index, output, checkpoint))
                except ResultError as exc:
                    error = exc.code
            if error is not None:
                conversion_errors.append(f"{source.name}: th_to_csv failed ({error}).")

    frames.sort(key=lambda frame: frame["index"])
    exchange_files = [frame["vtu_file"] for frame in frames]
    if len(frames) > 1:
        exchange_files.insert(0, _write_pvd(workdir, frames, checkpoint))
    exchange_files.extend(source["csv_file"] for source in history)
    warnings.extend(shell_warnings)
    warnings.extend(conversion_errors)

    if not inputs:
        warnings.append("OpenRadioss animation output A### was not found.")
    if not listings:
        warnings.append("OpenRadioss Engine listing was not found; energy KPIs are unavailable.")
    if internal == 0.0 and hourglass is not None:
        warnings.append("Hourglass ratio is undefined because internal energy is zero.")
    status = "failed" if failure or (not inputs and not listings) else "readable"
    if status == "readable" and (not inputs or not listings or not energies or geometry_only or
                                 len(frames) != len(inputs) or conversion_errors or shell_warnings):
        status = "partial"
    primary = inputs[0].relative_to(workdir).as_posix() if inputs else listings[-1].name if listings else None
    return {"status": status, "frames": frames, "exchange_files": exchange_files,
            "native_files": [path.name for path in listings + inputs + histories],
            "primary_native_output": primary,
            "summary": summary, "warnings": warnings, "conversion_errors": conversion_errors,
            "history": {"sources": history}}
