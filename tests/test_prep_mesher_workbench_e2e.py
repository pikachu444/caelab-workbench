"""WB-12 / WB-09: Multi-part bolted bracket E2E via caelab-prep + caelab-mesher -> CalculiX -> Workbench.

Genuine end-to-end verification:
1. Build a conformal 3-part stacked assembly STEP (BASE_PLATE, GASKET_PAD,
   UPPER_BRACKET) via Gmsh OCC fragment.
2. Generate a conformal 3D mesh headlessly through ``caelab_prep.application.general_mesher``
   (powered by ``caelab_mesher``).
3. Export the solver-ready CalculiX ``*INCLUDE`` file via the official
   ``caelab_prep.application.mesher_solver_gate.write_calculix_mesh_include`` exporter
   with per-part ELSETs.
4. Assign distinct materials per part (steel base, elastomer gasket, aluminium bracket),
   apply split bottom supports (FIXED_LEFT / FIXED_RIGHT -> SUPPORT) and distributed top
   loads, execute CalculiX through ``caelab.workbench.Workbench.submit_native``, and
   verify global and partitioned reaction equilibrium (sum F = 0).

Skip behaviour:
- Skips locally when ``ccx``, ``gmsh``, ``caelab_prep``, or ``caelab_mesher`` is absent.
- Fails loudly when ``CAELAB_REQUIRE_WB12_E2E=1`` is set without any dependency.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import time
from pathlib import Path

import numpy as np
import pytest

_REQUIRE_E2E = os.environ.get("CAELAB_REQUIRE_WB12_E2E") == "1"

_HAS_CCX = bool(
    shutil.which("ccx")
    or shutil.which("ccx.exe")
    or os.environ.get("CAELAB_CCX", "").strip()
)
_HAS_GMSH = importlib.util.find_spec("gmsh") is not None
_HAS_PREP = importlib.util.find_spec("caelab_prep") is not None
_HAS_MESHER = importlib.util.find_spec("caelab_mesher") is not None


def _skip_or_fail(reason: str):
    if _REQUIRE_E2E:
        pytest.fail(f"WB-12 E2E required but: {reason}")
    pytest.skip(reason)


def _create_three_part_assembly_step(step_path: Path) -> Path:
    """Create a conformal 3-part stacked bracket STEP assembly via OCC fragment."""
    import gmsh

    gmsh.initialize(readConfigFiles=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("wb12_three_part_bracket")
        occ = gmsh.model.occ
        base = occ.addBox(0.0, 0.0, 0.0, 60.0, 40.0, 8.0)
        gasket = occ.addBox(0.0, 0.0, 8.0, 60.0, 40.0, 3.0)
        bracket = occ.addBox(0.0, 0.0, 11.0, 60.0, 40.0, 10.0)
        occ.fragment([(3, base), (3, gasket), (3, bracket)], [])
        occ.synchronize()
        solids = gmsh.model.getEntities(3)
        assert len(solids) == 3, f"Expected 3 conformal solids, got {solids}"
        step_path.parent.mkdir(parents=True, exist_ok=True)
        gmsh.write(str(step_path))
        return step_path
    finally:
        gmsh.finalize()


def _role_by_part_z(candidate, part_sets: dict[str, str]) -> dict[str, str]:
    """Identify BASE_PLATE, GASKET_PAD, UPPER_BRACKET ELSET names by z-centroid."""
    coords = {node.id: node.xyz for node in candidate.nodes}
    cells_by_id = {cell.id: cell for cell in candidate.cells}
    part_z: list[tuple[float, str]] = []
    for part in candidate.parts:
        elset = part_sets.get(part.uuid)
        if not elset:
            continue
        zs = [
            coords[nid][2]
            for eid in part.element_ids
            for nid in cells_by_id[eid].node_ids
        ]
        part_z.append((float(np.mean(zs)), elset))
    part_z.sort(key=lambda item: item[0])
    assert len(part_z) == 3, f"Expected 3 solid ELSETs, got {part_z}"
    return {
        "BASE_PLATE": part_z[0][1],
        "GASKET_PAD": part_z[1][1],
        "UPPER_BRACKET": part_z[2][1],
    }


def _build_prep_mesher_deck(work_dir: Path) -> dict:
    """Mesh 3-part assembly via caelab-prep + caelab-mesher and emit CalculiX deck."""
    from caelab_prep.application.general_mesher import (
        GeneralMeshOptions,
        generate_general_mesh_candidate,
    )
    from caelab_prep.application.mesher_solver_gate import write_calculix_mesh_include

    step_path = _create_three_part_assembly_step(work_dir / "three_part_bracket.step")
    mesher_dir = work_dir / "mesher_out"

    candidate = generate_general_mesh_candidate(
        step_path,
        mesher_dir,
        options=GeneralMeshOptions(
            dimension=3,
            strategy="auto",
            order=1,
            calculix=True,
            h_max_rel=0.22,
            declared_unit="mm",
        ),
    )
    assert len(candidate.parts) == 3
    assert len(candidate.cells) > 50

    deck_dir = work_dir / "deck"
    deck_dir.mkdir(parents=True, exist_ok=True)
    mesh_inc = deck_dir / "mesh.inc"
    part_sets = write_calculix_mesh_include(candidate, mesh_inc)
    roles = _role_by_part_z(candidate, part_sets)

    # Identify boundary node sets from candidate node coordinates
    fixed_left = [
        n.id for n in candidate.nodes
        if n.xyz[2] <= 0.05 and n.xyz[0] <= 10.05
    ]
    fixed_right = [
        n.id for n in candidate.nodes
        if n.xyz[2] <= 0.05 and n.xyz[0] >= 49.95
    ]
    support = sorted(set(fixed_left) | set(fixed_right))
    loaded = sorted(n.id for n in candidate.nodes if n.xyz[2] >= 20.95)
    assert fixed_left and fixed_right and support and loaded, (
        f"Empty node sets: left={len(fixed_left)}, right={len(fixed_right)}, loaded={len(loaded)}"
    )

    fx_total = 1200.0
    fz_total = -6000.0
    fx_per = fx_total / len(loaded)
    fz_per = fz_total / len(loaded)

    def _nset_lines(name: str, ids: list[int]) -> list[str]:
        out = [f"*NSET, NSET={name}"]
        for idx in range(0, len(ids), 16):
            out.append(", ".join(str(v) for v in ids[idx:idx + 16]))
        return out

    lines = [
        "*HEADING",
        "WB-12 3-Part Assembly via caelab-prep + caelab-mesher (mm, N, MPa)",
        "*INCLUDE, INPUT=mesh.inc",
        "",
        *_nset_lines("FIXED_LEFT", sorted(fixed_left)),
        *_nset_lines("FIXED_RIGHT", sorted(fixed_right)),
        *_nset_lines("SUPPORT", support),
        *_nset_lines("LOADED", loaded),
        "",
        "*MATERIAL, NAME=MAT_STEEL",
        "*ELASTIC",
        "210000.0, 0.30",
        "*MATERIAL, NAME=MAT_ELASTOMER",
        "*ELASTIC",
        "50.0, 0.45",
        "*MATERIAL, NAME=MAT_AL6061",
        "*ELASTIC",
        "69000.0, 0.33",
        "",
        f"*SOLID SECTION, ELSET={roles['BASE_PLATE']}, MATERIAL=MAT_STEEL",
        f"*SOLID SECTION, ELSET={roles['GASKET_PAD']}, MATERIAL=MAT_ELASTOMER",
        f"*SOLID SECTION, ELSET={roles['UPPER_BRACKET']}, MATERIAL=MAT_AL6061",
        "",
        "*BOUNDARY",
        "SUPPORT, 1, 3, 0.0",
        "",
        "*STEP",
        "*STATIC",
        "1.0, 1.0, 1e-5, 1.0",
        "*CLOAD",
    ]
    for nid in loaded:
        lines.append(f"{nid}, 1, {fx_per:.12f}")
        lines.append(f"{nid}, 3, {fz_per:.12f}")
    lines.extend([
        "*NODE FILE",
        "U",
        "*EL FILE",
        "S",
        "*NODE PRINT, NSET=SUPPORT, TOTALS=ONLY",
        "RF",
        "*NODE PRINT, NSET=FIXED_LEFT, TOTALS=ONLY",
        "RF",
        "*NODE PRINT, NSET=FIXED_RIGHT, TOTALS=ONLY",
        "RF",
        "*END STEP",
    ])

    main_inp = deck_dir / "model.inp"
    main_inp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "main_inp": main_inp,
        "mesh_inc": mesh_inc,
        "fx_total": fx_total,
        "fz_total": fz_total,
        "total_elements": len(candidate.cells),
        "roles": roles,
    }


def test_multipart_bolted_assembly_prep_mesher_calculix_e2e(tmp_path):
    """Conformal 3-part assembly: Prep+Mesher -> CalculiX -> Workbench -> sum F = 0."""
    if not _HAS_CCX:
        _skip_or_fail("ccx not found")
    if not _HAS_GMSH:
        _skip_or_fail("gmsh not installed")
    if not _HAS_PREP:
        _skip_or_fail("caelab_prep not installed")
    if not _HAS_MESHER:
        _skip_or_fail("caelab_mesher not installed")

    from caelab.workbench import Workbench

    info = _build_prep_mesher_deck(tmp_path)
    wb = Workbench()
    try:
        project = wb.new_native_project("WB-12 E2E Prep+Mesher 3부품 조립체")
        node = wb.add_program_node(project, "analysis", "calculix")
        wb.set_node_file(
            project,
            node.id,
            info["main_inp"],
            units={"length": "mm", "force": "N"},
            unit_source="explicit deck",
        )
        wb.save_native_project(project, tmp_path / "e2e_project.json")

        submitted = wb.submit_native(project, node.id, timeout=120.0)
        deadline = time.monotonic() + 130.0
        while time.monotonic() < deadline:
            run = next(r for r in wb.native_runs(project, node.id) if r.id == submitted.id)
            if run.finished_at:
                break
            time.sleep(0.05)
        else:
            pytest.fail("CalculiX run did not finish in time")

        assert run.state == "completed", f"Run failed: {run.error}"
        assert run.parse_state == "readable", f"Parse warnings: {run.result.get('warnings')}"

        frames = run.result.get("frames", [])
        assert len(frames) >= 1

        dat = run.result.get("dat", {})
        assert dat.get("status") == "readable", f"DAT issues: {dat.get('warnings')}"
        sets = dat["sets"]

        f_support = np.array(sets["SUPPORT"]["total_force"], dtype=float)
        f_applied = np.array([info["fx_total"], 0.0, info["fz_total"]], dtype=float)
        global_residual = float(np.linalg.norm(f_support + f_applied))
        assert global_residual < 1.0, (
            f"Global equilibrium residual {global_residual:.4f} N exceeds 1.0 N "
            f"(SUPPORT={f_support.tolist()}, APPLIED={f_applied.tolist()})"
        )

        f_left = np.array(sets["FIXED_LEFT"]["total_force"], dtype=float)
        f_right = np.array(sets["FIXED_RIGHT"]["total_force"], dtype=float)
        assert float(np.linalg.norm(f_left)) > 100.0
        assert float(np.linalg.norm(f_right)) > 100.0
        partition_residual = float(np.linalg.norm(f_left + f_right - f_support))
        assert partition_residual < 1.0, (
            f"Partition residual {partition_residual:.4f} N "
            f"(LEFT={f_left.tolist()}, RIGHT={f_right.tolist()}, SUPPORT={f_support.tolist()})"
        )
    finally:
        wb.close()


def test_mesher_prep_import_integration():
    """Verify that caelab_mesher and caelab_prep public entry points import together."""
    if not _HAS_PREP:
        _skip_or_fail("caelab_prep not installed")
    if not _HAS_MESHER:
        _skip_or_fail("caelab_mesher not installed")

    from caelab_mesher.adapters import gmsh_worker
    from caelab_prep.application.general_mesher import (
        GeneralMeshOptions,
        generate_general_mesh_candidate,
    )

    assert hasattr(gmsh_worker, "__name__")
    assert GeneralMeshOptions().dimension == 3
    assert callable(generate_general_mesh_candidate)
