"""Frozen-bundle entrypoint for CAELab Prep GUI, CLI, and isolated diagnostics."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from apps.workbench_qt.desktop_entry import configure_install_registry


def _run_prep_diagnostics(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="CAELabPrep --caelab-prep-diagnostics", allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path, help="New absolute output directory")
    args = parser.parse_args(argv)
    output = args.output
    try:
        if not output.is_absolute() or not output.parent.is_dir():
            raise ValueError("An absolute new directory with an existing parent is required.")
        output.mkdir(exist_ok=False)
    except (OSError, ValueError) as exc:
        print(f"Prep diagnostics output rejected: {exc}", file=sys.stderr)
        return 2

    report: dict = {
        "schema_version": 1,
        "status": "starting",
        "runtime": {
            "frozen": bool(getattr(sys, "frozen", False)),
            "executable": sys.executable,
            "bundle_root": getattr(sys, "_MEIPASS", None),
        },
        "checks": {},
        "errors": [],
    }
    out_json = output / "prep-diagnostics.json"
    checks = report["checks"]
    errors = report["errors"]
    try:
        import vtk
        checks["vtk_import"] = bool(vtk.vtkVersion.GetVTKVersion())
        report["runtime"]["vtk_version"] = vtk.vtkVersion.GetVTKVersion()

        import numpy as np
        from caelab_prep.adapters.mesher_v3 import kernel_bridge
        checks["native_loaded"] = bool(kernel_bridge.is_native_loaded())
        if not checks["native_loaded"]:
            raise RuntimeError("Mesher V3 native C++ kernel DLL failed to load.")
        xy = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]], dtype=float)
        smoothed = kernel_bridge.quad_smooth(xy, np.array([[0, 1, 2, 3]], dtype=np.int32), np.array([True, True, True, True]), 1)
        checks["native_quad_smooth"] = smoothed.shape == (4, 2)

        from caelab_prep.adapters.mesher_v3 import pipeline
        import gmsh
        report["runtime"]["gmsh_version"] = gmsh.GMSH_API_VERSION
        with tempfile.TemporaryDirectory(prefix="prep_diag_cad_") as tmp:
            step_path = Path(tmp) / "단순 상자.step"
            gmsh.initialize()
            try:
                gmsh.option.setNumber("General.Terminal", 0)
                gmsh.model.add("box_diag")
                gmsh.model.occ.addBox(0.0, 0.0, 0.0, 10.0, 10.0, 10.0)
                gmsh.model.occ.synchronize()
                gmsh.write(str(step_path))
                checks["gmsh_step_export"] = step_path.is_file() and step_path.stat().st_size > 0
            finally:
                gmsh.finalize()
            mesh_out = Path(tmp) / "v3_out"
            res = pipeline.generate(
                step_path,
                mesh_out,
                target_size=5.0,
                order=1,
                mode="conformal",
                solver_target="calculix",
                allow_tet_fallback=False,
            )
            checks["mesher_v3_generate"] = bool(
                res.blocks and len(res.blocks) > 0 and len(res.node_tags) > 0
            )

            from caelab_prep.application.session import PrepSession
            rad_path = Path(tmp) / "box_0000.rad"
            rad_path.write_text(
                "/BEGIN\nBox\n      2024         0\n         Mg        mm         s\n"
                "/NODE\n         1               0.0               0.0               0.0\n"
                "         2              10.0               0.0               0.0\n"
                "         3              10.0              10.0               0.0\n"
                "         4               0.0              10.0               0.0\n"
                "         5               0.0               0.0              10.0\n"
                "         6              10.0               0.0              10.0\n"
                "         7              10.0              10.0              10.0\n"
                "         8               0.0              10.0              10.0\n"
                "/MAT/LAW1/1\nSteel\n   7.85e-09\n    210000       0.3\n"
                "/PROP/SOLID/1\nSolid\n         1         4         0         0         0         0      1000         1                   0\n"
                "/PART/1\nPart1\n         1         1         0\n"
                "/BRICK/1\n         1         1         2         3         4         5         6         7         8\n"
                "/END\n",
                encoding="utf-8",
            )
            session = PrepSession()
            session.open_rad(str(rad_path))
            mat_id = next(c["id"] for c in session.list_cards() if c["keyword"] == "/MAT/LAW1/1")
            prop_id = next(c["id"] for c in session.list_cards() if c["keyword"] == "/PROP/SOLID/1")
            adopted = session.adopt_mesh_candidate(res.to_native_mesh(), material_id=mat_id, property_id=prop_id)
            checks["prep_session_adopt"] = bool(adopted and session.list_cards())

        required = (
            "vtk_import",
            "native_loaded",
            "native_quad_smooth",
            "gmsh_step_export",
            "mesher_v3_generate",
            "prep_session_adopt",
        )
        ok = all(checks.get(k) is True for k in required)
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        ok = False

    report["status"] = "passed" if ok else "failed"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    configure_install_registry()
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--caelab-prep-diagnostics":
        return _run_prep_diagnostics(args[1:])
    if not args:
        args = ["gui"]
    from caelab_prep.cli import main as prep_main

    return int(prep_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
