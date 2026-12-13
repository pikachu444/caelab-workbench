"""WB-12. Real Prep mesh, native run and project-linked design rerun.

Set CAELAB_PREP_SOURCE to the pinned checkout and install its CAD extra.
The bonded interfaces are an equilibrium control, not friction or bolt preload.
"""
import math
import os
from pathlib import Path
import runpy
import sys
import threading

import pytest

from caelab.mdo import ContinuousVariable, ObjectiveSpec, VariableSpace
from caelab.mdo.optimize import OptimizationConfig
from caelab.mdo.surrogate import SurrogateConfig
from caelab.native.evidence import native_results_file, verify_evidence
from caelab.workbench import Workbench
from test_native_jobs import wait_run


def _assembly_deck(root, prep):
    from caelab_prep.adapters.gmsh_backend import GmshBackend
    from caelab_prep.application.mesh_candidates import read_mesh_candidate
    from caelab_prep.application.mesher_solver_gate import write_calculix_mesh_include

    # Use the same OCC solids as Prep's own solver control. Only the fixture is
    # shared. Workbench supplies its own load, supports and independent checks.
    fixture = runpy.run_path(str(prep / "tests/test_mesher_complex_3d_benchmarks.py"))
    step, volumes = fixture["_write_fixture"]("assembly", root)
    mesh = GmshBackend().generate(step, root / "mesh", 2, dimension=3, minimum_mesh_size=0.4,
                                  curvature_points=20, interface_policy="conformal")
    assert len(volumes) == len(mesh["volumes"]) == 7
    assert sum(i["shared_facets_verified"] > 0 for i in mesh["interface_checks"]) == 10
    # Same persisted candidate and headless exporter as export-calculix.
    candidate = read_mesh_candidate(Path(mesh["assets"]["metadata"]))
    parts = write_calculix_mesh_include(candidate, root / "mesh.inc", length_unit="mm")
    assert len(parts) == 7
    nodes = mesh["mesh"]["nodes"]
    xyz = dict(zip(nodes["ids"], nodes["coordinates"], strict=True))
    fixed = sorted(n for n, p in xyz.items() if abs(p[2]) < 1e-7)
    loaded = sorted(n for n, p in xyz.items() if abs(p[2] - 16) < 1e-7)
    supports = {"LEFT": [n for n in fixed if xyz[n][0] < 15],
                "RIGHT": [n for n in fixed if xyz[n][0] >= 15]}
    assert min(len(loaded), *(len(ids) for ids in supports.values())) >= 3
    assert not set(fixed).intersection(loaded)
    deck = ["*HEADING", "Bonded assembly, mm and N", "*INCLUDE,INPUT=mesh.inc"]
    for i, volume in enumerate(mesh["volumes"]):
        modulus = 2000 if abs(volume["bbox"][2] - 5) < 1e-5 else 200000
        deck.extend([f"*MATERIAL,NAME=M{i}", "*ELASTIC", f"{modulus},0.3",
                     f"*SOLID SECTION,ELSET={parts[volume['uuid']]},MATERIAL=M{i}", ""])
    assert deck.count("2000,0.3") == 1
    for name, ids in {"SUPPORT": fixed, **supports}.items():
        deck.append(f"*NSET,NSET={name}")
        deck.extend(",".join(map(str, ids[i:i+12])) for i in range(0, len(ids), 12))
    deck.extend(["*BOUNDARY", "SUPPORT,1,3"])
    for force in (-500, -1000):
        deck.extend(["*STEP", "*STATIC", "*CLOAD,OP=NEW"])
        deck.extend(f"{n},3,{force / len(loaded):.15g}" for n in loaded)
        deck.extend(["*NODE FILE", "U", "*NODE PRINT,NSET=SUPPORT,TOTALS=YES", "RF"])
        for name in supports:
            deck.extend([f"*NODE PRINT,NSET={name},TOTALS=ONLY", "RF"])
        deck.append("*END STEP")
    path = root / "assembly.inp"
    path.write_text("\n".join(deck) + "\n", encoding="ascii")
    print(f"Prep assembly: {len(xyz)} nodes, {len(loaded)} load nodes, {len(fixed)} fixed")
    return path, loaded, supports


def _equilibrium(run, supports):
    assert run.state == "completed" and run.returncode == 0, run.error
    assert run.parse_state == "readable", run.result["warnings"]
    assert [f["step"] for f in run.result["frames"]] == [1, 2]
    dat = run.result["dat"]
    assert dat["status"] == "readable", dat["warnings"]
    assert dat["frame"]["value"] == 2.0
    sets = dat["sets"]
    # RF is a reaction here because only constrained nodes are included and
    # all applied forces act on a separate, disjoint rib node set.
    rows = {int(n): v for n, v in sets["SUPPORT"]["nodal_forces"].items()}
    assert set(rows) == set(supports["LEFT"] + supports["RIGHT"])
    totals = []
    for name, ids in supports.items():
        total = sets[name]["total_force"]
        independently_summed = [math.fsum(rows[n][i] for n in ids) for i in range(3)]
        assert math.dist(total, independently_summed) < 1e-3
        totals.append(total)
    reaction = [math.fsum(axis) for axis in zip(*totals, strict=True)]
    residual = math.dist(reaction, (0, 0, 1000))
    print(f"Step 2, support resultants {totals} N, residual {residual:g} N (limit 0.001 N)")
    assert residual < 1e-3  # 1 ppm at 1000 N, including DAT output rounding
    assert math.dist(reaction, sets["SUPPORT"]["total_force"]) < 1e-3


def _evaluate(service, submit, *args):
    done = threading.Event()
    submit(*args, on_finished=lambda *_: done.set())
    assert done.wait(360), "CalculiX batch did not finish"
    for row in service.study.records:
        assert row.status == "COMPLETED", row.error_message


def test_prep_bolted_assembly_native_study_and_result_delivery(tmp_path, monkeypatch):
    root = os.environ.get("CAELAB_PREP_SOURCE")
    if not root:
        pytest.skip("Requires CAELAB_PREP_SOURCE and Prep CAD dependencies for WB-12")
    import gmsh  # Required in this CI job, including Prep's optional fixture import.
    import caelab_prep

    prep = Path(root).resolve()
    assert Path(caelab_prep.__file__).resolve().is_relative_to(prep / "src")
    print(f"Gmsh {gmsh.__version__}")
    path, loaded, supports = _assembly_deck(tmp_path, prep)
    before = path.read_bytes()
    wb = Workbench()
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", "calculix")
    post = wb.add_program_node(project, "results", "paraview")
    expert = wb.add_program_node(project, "expert", "expert")
    wb.connect_nodes(project, node.id, post.id)
    wb.connect_nodes(project, post.id, expert.id, source_role="input")
    units = {"length": "mm", "force": "N", "stress": "MPa"}
    wb.set_node_file(project, node.id, path, units=units)
    saved = wb.save_native_project(project, tmp_path / "assembly.json")
    service = None
    try:
        original = wb.submit_native(project, node.id, timeout=120)
        _equilibrium(wait_run(wb, project, original.id, timeout=150), supports)
        evidence = wb.capture_native_evidence(project, node.id, tmp_path / "assets", frame_index=0)
        assert evidence["run_id"] == original.id and evidence["frame_index"] == 0
        service = wb.create_mdo_study(project=project, node_id=node.id)
        service.parameterize([dict(token="GASKET", source_path=str(path), expected_line="2000,0.3",
                                   line_number=before.decode().splitlines().index("2000,0.3")+1,
                                   old_literal="2000", occurrence=1)])
        variable = ContinuousVariable(id="gasket", name="Gasket modulus", unit="MPa",
                                      lower=2000, upper=4000, initial=2000)
        service.configure(VariableSpace(variables=(variable,)),
                          [ObjectiveSpec(id="stiffness", response_id="uz", sense="MAX")], [],
                          {"uz": "mm"}, {"uz": dict(source="FRD", field="DISP", component="D3",
                                                    node_ids=loaded, reduction="mean")})
        points = [service.add_point({"gasket": e}).point_id for e in range(2000, 4001, 400)]
        _evaluate(service, service.submit, points)
        values = [service.point_details(p).observations["uz"] for p in points]
        print(f"Loaded rib mean D3 from 2000 to 4000 MPa: {values} mm")
        assert all(a < b < 0 for a, b in zip(values, values[1:]))
        assert service.point_details(points[-1]).is_pareto
        # Optimize a response surface, then explicitly confirm its proposal on
        # CalculiX. No claim of engineering qualification or a global optimum.
        service.train(config=SurrogateConfig(method="prs", seed=11))
        result = service.optimize(OptimizationConfig(algorithm="de", seed=11, max_iterations=4,
                                                     population_size=8, max_evaluations=40))
        assert result.predicted_archive
        predicted = max((r for r in service.study.records if r.mode == "SURROGATE"),
                        key=lambda r: r.observations["uz"])
        assert not predicted.run_id and not service.is_verified(predicted.point_id)
        _evaluate(service, service.confirm, [predicted.point_id])
        confirmed = service.study.records[-1]
        assert confirmed.source_point_id == predicted.point_id and service.is_verified(confirmed.point_id)
        assert values[0] < confirmed.observations["uz"] < 0
        print(f"Confirmed E={confirmed.physical_values['gasket']:g} MPa, "
              f"D3={confirmed.observations['uz']:g} mm (predicted {predicted.observations['uz']:g})")
        assert path.read_bytes() == before
        assert [r.id for r in wb.native_runs(project, node.id)] == [original.id]
        service.apply(service.prepare_apply(confirmed.point_id))
        assert path.read_bytes() != before and path.with_suffix(".inp.bak").read_bytes() == before
        assert wb.selected_native_run(project, node.id).stale
        assert [r.id for r in wb.native_runs(project, node.id)] == [original.id]
        _evaluate(service, service.rerun_current)
        rerun = service.point_details(service.current_rerun_id)
        assert rerun.observations["uz"] == pytest.approx(confirmed.observations["uz"], rel=1e-6)
        assert wb.selected_native_run(project, node.id).id == original.id
        assert {r.id for r in wb.native_runs(project, node.id)} == {original.id, rerun.run_id}
        service.save()
    finally:
        if service is not None:
            service.close()
        wb.close()

    wb = Workbench()
    project = wb.open_native_project(saved)
    service = wb.create_mdo_study(project=project, node_id=node.id)
    try:
        assert service.current_rerun_id == rerun.point_id
        assert wb.selected_native_run(project, node.id).id == original.id
        wb.select_native_run(project, node.id, rerun.run_id)
        current = wb.selected_native_run(project, node.id)
        assert current.input_path == str(path) and not current.stale and current.units == units
        _equilibrium(current, supports)
        result = service.result_file(current=True)
        assert result == native_results_file(current) == current.workdir / "results/results.pvd"
        # Stop at the actual launch request, without requiring a graphical display.
        monkeypatch.setenv("CAELAB_PARAVIEW", str(Path(sys.executable).resolve()))
        monkeypatch.setattr(wb.jobs, "launch", lambda request: request)
        assert "--data=" + str(result) in wb.open_native_results(project, post.id).argv
        assert wb.open_native_expert(project, expert.id).argv[-2:] == ["--run-id", current.id]
        latest = wb.capture_native_evidence(project, expert.id, tmp_path / "assets", frame_index=1)
        assert (latest["run_id"], latest["frame_index"], latest["units"]) == (current.id, 1, units)
        assert verify_evidence(evidence, tmp_path / "assets") == []
        assert verify_evidence(latest, tmp_path / "assets") == []
    finally:
        service.close()
        wb.close()
