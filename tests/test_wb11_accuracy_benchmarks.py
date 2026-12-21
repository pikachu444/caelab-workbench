"""Analytical unit checks and native runs for the six WB-11 problems."""

import os
import shutil
import struct
import subprocess
from math import pi
from pathlib import Path

import pytest

from caelab.connections import program_statuses, radioss_run_requests
from caelab.verification import accuracy_benchmarks as wb


def test_closed_forms():
    assert wb.kirsch_ratio(0) == -1
    assert wb.kirsch_ratio(pi/2) == 3
    assert wb.lame(10) == pytest.approx((-30, 50, .00286))
    assert wb.lame(15) == pytest.approx((-70/9, 250/9, .002123333333333333))
    assert wb.lame(20) == pytest.approx((0, 20, .00182))
    assert wb.cantilever() == pytest.approx((-.36, 12))
    assert wb.plate_frequency() == pytest.approx(330.10041152)
    assert wb.euler_load() == pytest.approx(6853.8919452)
    assert wb.IMPACT == pytest.approx(2e-6)
    assert wb.TRANSIT == pytest.approx(40e-6)


def test_signed_errors_and_zero_reference():
    assert wb.Check("signed", -101, -100, .01).passed
    assert not wb.Check("signed", 100, -100, .01).passed
    assert not wb.Check("bad sample", float("nan"), 1, .01).passed
    assert wb.Check("residual", -1, 0, .01, 100).passed
    assert not wb.Check("residual", 1.01, 0, .01, 100).passed
    with pytest.raises(ValueError, match="scale"):
        _ = wb.Check("unscaled", 0, 0, .01).error


@pytest.mark.parametrize("builder, kind, elements, load", [
    (lambda: wb.kirsch_deck(8), "CPE8R", 64, "8,P2,-1."),
    (wb.cylinder_deck, "CAX8R", 20, "1,P4,30.0"),
    (wb.beam_deck, "CPS8R", 120, "363,2,-10.0"),
    (wb.plate_deck, "S8R", 108, "*FREQUENCY"),
    (wb.column_deck, "B32R", 20, "*BUCKLE"),
])
def test_ccx_mesh_and_load(builder, kind, elements, load):
    deck = builder()
    assert deck == builder() and deck.endswith("*END STEP\n")
    lines = deck.splitlines()
    start = lines.index(f"*ELEMENT,TYPE={kind},ELSET=ALL")
    nodes = {int(line.split(",")[0]) for line in lines[1:start]}
    connectivity = lines[start+1:lines.index("*MATERIAL,NAME=MAT")]
    assert len(connectivity) == elements and load in lines
    for line in connectivity:
        _, *cell = map(int, line.split(","))
        assert len(set(cell)) == len(cell) == (3 if kind == "B32R" else 8)
        assert nodes.issuperset(cell)


def test_impact_pair():
    starter, engine = wb.impact_decks()
    assert (starter, engine) == wb.impact_decks()
    assert "/RWALL/PLANE/1" in starter and "/TH/RWALL/1\nReaction\nFNX" in starter
    assert len(starter.split("/BRICK/1\n")[1].split("/GRNOD")[0].splitlines()) == 200
    assert engine.startswith("/RUN/bar/1\n") and "/TFILE/4" in engine
    assert float(engine.splitlines()[1]) > wb.IMPACT + 2*wb.TRANSIT


def test_coasting_bar_cannot_pass_impact(tmp_path):
    # A flat history conserves both energy and momentum without ever touching the wall.
    records = [b""] * 13
    records[3] = struct.pack(">23i", *range(1, 24))
    records[10] = struct.pack(">5i", 1, 102, 0, 1, 1)
    records[11] = records[12] = struct.pack(">i", 1)
    globals_record = struct.pack(">23f", 0, 20, -.008, 0, 0, 1.6e-6, *([0]*17))
    for i in range(511):
        records.extend([struct.pack(">f", i*2e-7), globals_record, struct.pack(">f", 0)])
    path = tmp_path / "barT01"
    with path.open("wb") as stream:
        for record in records:
            size = struct.pack(">I", len(record))
            stream.write(size + record + size)
    failed = {c.name for c in wb.impact_checks(path) if not c.passed}
    assert {"peak IE", "rebound Px", "bar impulse"} <= failed
    assert "worst KE+IE" not in failed and "impulse residual" not in failed
    path.write_bytes(path.read_bytes()[:-12])
    with pytest.raises(ValueError, match="channels"):
        wb.impact_checks(path)


def test_frequency_uses_cycles_and_rejects_bad_modes(tmp_path):
    path = tmp_path / "modal.dat"
    header = "E I G E N V A L U E   O U T P U T\n(RAD/TIME) (CYCLES/TIME)\n"
    path.write_text(header + "1 4260063 2063.992 328.4945 0\n")
    assert wb.first_mode(path, buckling=False).actual == 328.4945
    for row in ("2 4260063 2063.992 328.4945 0", "1 -1 0 0 1", ""):
        path.write_text(header + row)
        with pytest.raises(ValueError, match="first mode"):
            wb.first_mode(path, buckling=False)


def _verify(checks):
    for check in checks:
        print(f"{check.name}: actual={check.actual:.16g} reference={check.reference:.16g} "
              f"error={check.error:.9%} tolerance={check.tolerance:.6%}")
    assert not [check for check in checks if not check.passed]


def _run(argv, folder, env, completion):
    result = subprocess.run(argv, cwd=folder, env={**os.environ, **env}, timeout=60,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    log = result.stdout.decode(errors="replace")
    assert result.returncode == 0 and completion in log and "*ERROR" not in log, log


@pytest.fixture(scope="module")
def ccx():
    native = os.environ.get("CAELAB_CCX") or shutil.which("ccx")
    if native:
        return [native]
    if os.name == "nt" and shutil.which("wsl"):
        probe = subprocess.run(["wsl", "--exec", "which", "ccx"], capture_output=True, timeout=30)
        if probe.returncode == 0:
            return ["wsl", "--exec", "env", "OMP_NUM_THREADS=1", probe.stdout.decode().strip()]
    pytest.skip("CalculiX ccx absent from PATH and WSL. Set CAELAB_CCX to a native executable.")


def _solve(ccx, folder, deck):
    (folder / "case.inp").write_text(deck, encoding="ascii", newline="\n")
    _run([*ccx, "-i", "case"], folder, {"OMP_NUM_THREADS": "1"}, "Job finished")


@pytest.mark.real_solver
def test_actual_ccx_kirsch_convergence(tmp_path, ccx):
    checks = []
    for n in wb.KIRSCH_MESHES:
        folder = tmp_path / str(n)
        folder.mkdir()
        _solve(ccx, folder, wb.kirsch_deck(n))
        checks.append(wb.kirsch_check(folder / "case.frd", n))
    _verify(checks)
    assert all(b.error < a.error for a, b in zip(checks, checks[1:]))


@pytest.mark.real_solver
@pytest.mark.parametrize("builder, check", [
    (wb.cylinder_deck, wb.cylinder_checks),
    (wb.beam_deck, wb.beam_checks),
])
def test_actual_ccx_static(tmp_path, ccx, builder, check):
    _solve(ccx, tmp_path, builder())
    _verify(check(tmp_path / "case.frd"))


@pytest.mark.real_solver
@pytest.mark.parametrize("buckling", [False, True], ids=["plate", "column"])
def test_actual_ccx_mode(tmp_path, ccx, buckling):
    _solve(ccx, tmp_path, wb.column_deck() if buckling else wb.plate_deck())
    _verify([wb.first_mode(tmp_path / "case.dat", buckling=buckling)])


@pytest.mark.real_solver
def test_actual_opencourant_impact(tmp_path, monkeypatch):
    # Also recognize the pinned Windows archive unpacked next to the checkout.
    home = Path(__file__).resolve().parents[2] / ".tools/opencourant-20261011/win64/OpenCourant"
    if os.name == "nt" and home.is_dir() and "CAELAB_OPENCOURANT" not in os.environ:
        monkeypatch.setenv("CAELAB_OPENCOURANT", str(home))
    status = next(s for s in program_statuses() if s.spec.id == "opencourant")
    if not status.path and status.source == "PATH" and not any(map(shutil.which, status.spec.executables)):
        pytest.skip("OpenCourant Starter/Engine absent. Set CAELAB_OPENCOURANT to the installation root.")
    assert status.available, status.reason
    for step, deck in enumerate(wb.impact_decks()):
        (tmp_path / f"bar_000{step}.rad").write_text(deck, encoding="ascii")
    for _, request in radioss_run_requests(status, tmp_path, tmp_path / "bar_0000.rad"):
        _run(request.argv, request.cwd, request.env, "NORMAL TERMINATION")
    _verify(wb.impact_checks(tmp_path / "barT01"))
