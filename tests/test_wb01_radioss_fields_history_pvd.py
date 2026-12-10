"""WB-01 regression checks and raw-converter oracles for the UC-2 fixture."""

import csv
from pathlib import Path
import shutil
import subprocess
import sys
from xml.etree import ElementTree as ET

import numpy as np
import pytest

from caelab.connections import PROGRAMS, ProgramStatus
from caelab.native.radioss import _find_anim_to_vtk, _find_converter, collect_radioss_results
from caelab.project import file_revision
from caelab.result_readers import vtk_fields


@pytest.mark.parametrize("active_shell,covered_shell", [(True, True), (False, True), (True, False)])
def test_mixed_cell_fields_do_not_treat_family_padding_as_stress(tmp_path, active_shell, covered_shell):
    legacy = """# vtk DataFile Version 3.0
synthetic mixed animation
ASCII
DATASET UNSTRUCTURED_GRID
FIELD FieldData 1
TIME 1 1 double
0.5
POINTS 5 double
0 0 0  1 0 0  0 1 0  0 0 1  2 0 0
CELLS 2 9
3 0 1 2
4 0 1 2 3
CELL_TYPES 2
5 10
POINT_DATA 5
SCALARS NODE_ID int 1
LOOKUP_TABLE default
30 10 20 40 50
VECTORS Displacement double
0 0 0  0 0 0  0 0 0  0 0 0  0 0 0
VECTORS Velocity double
3 4 0  0 0 0  1 0 0  0 2 0  0 0 0
SCALARS Coverage_Velocity int 1
LOOKUP_TABLE default
1 0 1 1 1
CELL_DATA 2
SCALARS PART_ID int 1
LOOKUP_TABLE default
4 9
SCALARS EROSION_STATUS int 1
LOOKUP_TABLE default
ACTIVE_SHELL 1
SCALARS 2DELEM_Von_Mises double 1
LOOKUP_TABLE default
10 1000
SCALARS Coverage_2DELEM_Von_Mises int 1
LOOKUP_TABLE default
COVERED_SHELL 0
SCALARS 3DELEM_Von_Mises double 1
LOOKUP_TABLE default
2000 30
TENSORS 3DELEM_Stress double
1000 1000 1000 1000 1000 1000 1000 1000 1000
1 2 3 2 4 5 3 5 6
"""
    (tmp_path / "source_0001.out").write_text("INTERNAL ENERGY = 24\n", encoding="ascii")
    legacy = legacy.replace("ACTIVE_SHELL", str(int(active_shell))).replace("COVERED_SHELL", str(int(covered_shell)))
    (tmp_path / "sourceA001.vtk").write_text(legacy, encoding="ascii")
    result = collect_radioss_results(tmp_path)
    frame, = result["frames"]
    grid = vtk_fields.read_vtu(tmp_path / frame["vtu_file"])
    assert result["status"] == "readable"
    assert grid.node_ids.tolist() == [10, 20, 30, 40, 50]
    assert grid.point_data["Velocity"][2].tolist() == [3, 4, 0]
    assert np.isnan(grid.point_data["Velocity"][0]).all()
    nodal = 20 if active_shell and covered_shell else 30
    shell = 10 if active_shell and covered_shell else np.nan
    np.testing.assert_equal(grid.point_data["VON_MISES_NODAL"].ravel(), [nodal, nodal, nodal, 30, np.nan])
    np.testing.assert_equal(grid.cell_data["VON_MISES"].ravel(), [shell, 30])
    np.testing.assert_equal(grid.cell_data["2DELEM_Von_Mises"].ravel(), [shell, np.nan])
    np.testing.assert_equal(grid.cell_data["3DELEM_Von_Mises"].ravel(), [np.nan, 30])
    np.testing.assert_equal(grid.cell_data["3DELEM_Stress"][0], np.full(9, np.nan))
    assert grid.cell_data["3DELEM_Stress"][1].tolist() == [1, 2, 5, 2, 4, 3, 5, 3, 6]
    assert grid.cell_data["PART_ID"].ravel().tolist() == [4, 9]
    assert grid.cell_data["EROSION_STATUS"].ravel().tolist() == [int(active_shell), 1]
    assert frame["summary"]["max_velocity"] == 5
    assert frame["summary"]["max_von_mises"] == 30
    fields = {field["name"]: field for field in frame["fields"]}
    assert fields["VON_MISES_NODAL"]["source"] == "cell_mean"
    assert fields["VON_MISES_NODAL"]["coverage"]["record_count"] == 4
    assert fields["3DELEM_Stress"]["coverage"]["record_count"] == 1
    assert [component["name"] for component in fields["3DELEM_Stress"]["components"]] == [
        "SXX", "SXY", "SXZ", "SYX", "SYY", "SYZ", "SZX", "SZY", "SZZ",
    ]


def _check_raw_history(run, oc_home, oracle):
    history, = run.result["history"]["sources"]
    converter = _find_converter("th_to_csv", oc_home)
    assert converter is not None
    shutil.copyfile(run.workdir / history["source_file"], oracle / "inT01")
    titles = run.workdir / f"{history['source_file']}_TITLES"
    if titles.is_file():
        shutil.copyfile(titles, oracle / "inT01_TITLES")
    subprocess.run([str(converter), "inT01", "raw"], cwd=oracle, check=True, capture_output=True, timeout=20)
    csv_path = run.workdir / history["csv_file"]
    assert csv_path.read_bytes() == (oracle / "raw.csv").read_bytes()
    assert run.snapshot["artifacts"][history["csv_file"]] == file_revision(csv_path)
    with (oracle / "raw.csv").open(encoding="ascii", newline="") as source:
        reader = csv.reader(source)
        header = next(reader)
        samples = np.asarray(list(reader), dtype=float)
    assert len(samples) >= 49 and np.all(np.diff(samples[:, 0]) > 0)
    np.testing.assert_array_equal(history["time"], samples[:, 0])
    assert [column["name"] for column in history["series"]] == header[1:samples.shape[1]]
    for index, column in enumerate(history["series"], start=1):
        assert column["column_index"] == index
        np.testing.assert_array_equal(column["values"], samples[:, index])
    series = {column["name"]: column["values"] for column in history["series"]}
    assert series["KINETIC ENERGY"][-1] < series["KINETIC ENERGY"][0]
    assert series["INTERNAL ENERGY"][-1] > series["INTERNAL ENERGY"][0] == 0.0
    assert series["CONTACT ENERGY"][-1] > 0.0
    assert {"HOURGLASS ENERGY", "PLASTIC WORK", "X-MOMENTUM", "Y-MOMENTUM", "Z-MOMENTUM"} <= set(series)


def _check_raw_frame(run, frame, converter, oracle):
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkIOLegacy import vtkUnstructuredGridReader

    raw = oracle / (frame["name"] + ".vtk")
    with raw.open("wb") as output:
        subprocess.run([str(converter), frame["name"]], stdout=output, stderr=subprocess.PIPE,
                       cwd=run.workdir, check=True, timeout=20)
    reader = vtkUnstructuredGridReader()
    reader.SetFileName(str(raw))
    reader.ReadAllScalarsOn()
    reader.ReadAllVectorsOn()
    reader.Update()
    legacy = reader.GetOutput()
    grid = vtk_fields.read_vtu(run.workdir / frame["vtu_file"])
    assert grid.time == frame["time"] == legacy.GetFieldData().GetArray("TIME").GetValue(0)
    nodes = legacy.GetPointData()
    cells = legacy.GetCellData()
    order = np.argsort(vtk_to_numpy(nodes.GetArray("NODE_ID")))
    np.testing.assert_allclose(grid.point_data["DISP"], vtk_to_numpy(nodes.GetArray("Displacement"))[order], rtol=1e-7)
    velocity = vtk_to_numpy(nodes.GetArray("Velocity"))[order]
    np.testing.assert_allclose(grid.point_data["Velocity"], velocity, rtol=1e-7)
    raw_parts = vtk_to_numpy(cells.GetArray("PART_ID"))
    np.testing.assert_array_equal(grid.cell_data["PART_ID"].ravel(), raw_parts)
    assert dict(zip(*np.unique(raw_parts, return_counts=True))) == {1: 576, 2: 720, 3: 720, 4: 1056, 5: 384}
    shell = grid.cell_types == 9
    solid = grid.cell_types == 12
    assert shell.sum() == 2400 and solid.sum() == 1056
    shell_vm = vtk_to_numpy(cells.GetArray("2DELEM_Von_Mises"))
    solid_vm = vtk_to_numpy(cells.GetArray("3DELEM_Von_Mises"))
    vm = np.where(shell, shell_vm, solid_vm)
    np.testing.assert_allclose(grid.cell_data["VON_MISES"].ravel(), vm, rtol=1e-7)
    np.testing.assert_allclose(grid.cell_data["2DELEM_Von_Mises"].ravel()[shell], shell_vm[shell], rtol=1e-7)
    np.testing.assert_allclose(grid.cell_data["3DELEM_Von_Mises"].ravel()[solid], solid_vm[solid], rtol=1e-7)
    assert np.isnan(grid.cell_data["2DELEM_Von_Mises"][solid]).all()
    assert np.isnan(grid.cell_data["3DELEM_Von_Mises"][shell]).all()
    sums = np.zeros(len(grid.points))
    counts = np.zeros(len(grid.points))
    for index, cell in enumerate(grid.cells):
        for point in cell:
            sums[point] += vm[index]
            counts[point] += 1
    np.testing.assert_allclose(grid.point_data["VON_MISES_NODAL"].ravel(), sums / counts, rtol=1e-7)
    fields = {field["name"]: field for field in frame["fields"]}
    assert fields["Velocity"]["summary"]["max_magnitude"] == pytest.approx(np.linalg.norm(velocity, axis=1).max())
    assert fields["VON_MISES"]["summary"]["components"][0]["maximum"] == pytest.approx(float(vm.max()), rel=1e-7)
    assert frame["summary"]["max_von_mises"] == pytest.approx(float(vm.max()), rel=1e-7)
    return grid


def assert_crash_results_match_native_outputs(wb, project, node, run, oc_home, oracle, monkeypatch):
    """Run from the actual UC-2 test after its existing solver assertions."""
    oracle.mkdir()
    frames = run.result["frames"]
    converter = _find_anim_to_vtk(oc_home)
    assert converter is not None
    first = _check_raw_frame(run, frames[0], converter, oracle)
    last = _check_raw_frame(run, frames[-1], converter, oracle)
    assert not np.allclose(first.point_data["Velocity"], last.point_data["Velocity"])
    assert last.cell_data["VON_MISES"].max() > first.cell_data["VON_MISES"].max()
    _check_raw_history(run, oc_home, oracle)
    assert run.result["history"]["sources"][0]["time"][-1] < frames[-1]["time"]

    pvd = run.workdir / "results/results.pvd"
    datasets = ET.parse(pvd).findall("./Collection/DataSet")
    assert len(datasets) == len(frames)
    for dataset, frame in zip(datasets, frames):
        assert float(dataset.attrib["timestep"]) == frame["time"]
        assert pvd.parent / dataset.attrib["file"] == run.workdir / frame["vtu_file"]
    assert run.result["exchange_files"][0] == "results/results.pvd"
    assert run.snapshot["artifacts"]["results/results.pvd"] == file_revision(pvd)
    spec = next(item for item in PROGRAMS if item.id == "paraview")
    monkeypatch.setattr(wb, "programs", lambda: [ProgramStatus(spec, sys.executable)])
    monkeypatch.setattr(wb.jobs, "launch", lambda request: request)
    request = wb.open_native_results(project, node.id)
    assert str(pvd) in request.argv[-1]
    final_vtu = run.workdir / frames[-1]["vtu_file"]
    with final_vtu.open("ab") as target:
        target.write(b"\n")
    with pytest.raises(ValueError, match="해시"):
        wb.open_native_results(project, node.id)
