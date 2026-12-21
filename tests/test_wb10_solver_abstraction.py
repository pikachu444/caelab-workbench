"""WB-10 exercises real job ownership with a Python probe, without vendor solvers."""

import os
from pathlib import Path
import sys
import time

import pytest

from caelab.connections import LaunchRequest, PROGRAMS, ProgramSpec, ProgramStatus
from caelab.model_execution import ModelRunAdapter
from caelab.native import adapter as registry
from caelab.native.evidence import native_results_file, recorded_result_reference, verify_evidence
from caelab.native.run_store import NativeRun
from caelab.project import file_revision
from caelab.result_summary import format_summary_ko, summarize_result
from caelab.solvers import CONVERTERS, ResultSet
from caelab.workbench import Workbench
from conftest import cantilever_model


class Probe:
    solver_id = "wb10_probe"
    name = "WB-10"
    input_extensions = (".src",)
    default_units = {"length": "in", "force": "lbf"}
    reaction_components = ("fz", "fx")
    viewer_formats = {"paraview": ("res", "custom.res")}

    def expected_output_names(self):
        return ("custom.res",)

    def build_run_request(self, status, workdir, input_path):
        assert input_path == workdir / "case.src"
        script = (
            "from pathlib import Path; "
            "assert Path('case.src').read_bytes() == b'*RESTART,READ'; "
            "Path('custom.res').write_bytes(b'-4.25'); "
            "Path('model.frd').write_bytes(b'unrelated'); "
            "print('probe complete')"
        )
        return LaunchRequest([sys.executable, "-c", script], workdir, dict(os.environ), self.solver_id)

    def collect_results(self, workdir, *, check_cancelled=None):
        check_cancelled()
        return self.collect_evidence(workdir)

    def collect_evidence(self, workdir):
        path = workdir / "custom.res"
        if not path.exists():
            return {"status": "missing", "frames": []}
        return {"status": "readable", "frames": [{"index": 7, "summary": {"value": float(path.read_bytes())}}]}

    def model_text(self, asset_root, files):
        item = next(f for f in files if f["role"] == "input")
        return "Probe deck " + (asset_root / item["stored_path"]).read_text()


class ProbeConverter:
    id = Probe.solver_id

    def validate(self, model):
        return []

    def write_input(self, model, workdir):
        deck = workdir / "case.src"
        deck.write_bytes(b"*RESTART,READ")
        return deck

    def read_result(self, model, deck, workdir, *, check_cancelled):
        check_cancelled()
        assert deck == workdir / "case.src"
        return ResultSet(self.id, True, reaction_totals={"fx": 0, "fz": float((workdir / "custom.res").read_bytes())})


@pytest.fixture
def wb(monkeypatch):
    monkeypatch.setattr(registry, "_ADAPTERS", registry._ADAPTERS.copy())
    registry.register_solver_adapter(Probe())
    monkeypatch.setitem(CONVERTERS, Probe.solver_id, ProbeConverter())
    bench = Workbench()
    solver = ProgramSpec(Probe.solver_id, Probe.name, "solver", "WB10_PROBE", ())
    viewer = next(spec for spec in PROGRAMS if spec.id == "paraview")
    monkeypatch.setattr(bench, "programs", lambda: [ProgramStatus(spec, sys.executable) for spec in (solver, viewer)])
    yield bench
    assert bench.close()


def wait_for_run(wb, submitted, parse_state="readable"):
    deadline = time.monotonic() + 10
    while wb.native_run_activity(submitted.id).active:
        assert time.monotonic() < deadline, "probe did not finish"
        time.sleep(.01)
    run = wb.native_run_snapshot(submitted.id)
    assert (run.state, run.parse_state) == ("completed", parse_state), run.error
    return run


def test_custom_artifact_reopens_in_workbench_viewer_and_evidence(wb, tmp_path, monkeypatch):
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", Probe.solver_id)
    source = tmp_path / "case.src"
    source.write_bytes(b"*RESTART,READ")  # This would be rejected by the INP snapshotter.
    wb.set_node_file(project, node.id, source)
    wb.save_native_project(project, tmp_path / "project.json")
    run = wait_for_run(wb, wb.submit_native(project, node.id))
    path = run.workdir / "custom.res"
    digest = file_revision(path)
    assert run.snapshot["outputs"] == {"custom.res": digest}
    assert set(run.snapshot["artifacts"]) == {"custom.res", "job.log"}
    assert run.units == Probe.default_units and run.unit_source == "wb10_probe.default_units"
    assert "preserved_frd" not in run.snapshot

    reopened = wb.open_native_project(project.path)
    selected = wb.selected_native_run(reopened, node.id)
    assert selected.id == run.id and not selected.stale
    output = reopened.nodes[node.id].files["output"]
    assert output.revision == digest and Path(output.path) == path
    assert recorded_result_reference(selected, native_format="res") == output
    monkeypatch.setattr(wb.jobs, "launch", lambda request: request)
    assert wb.open_native_results(reopened, node.id).argv[-1] == f"--data={path}"
    with pytest.raises(ValueError, match="후처리 형식"):
        native_results_file(selected, native_format="frd")

    assets = tmp_path / "assets"
    evidence = wb.capture_native_evidence(reopened, node.id, assets, frame_index=7)
    assert verify_evidence(evidence, assets) == []
    assert evidence["units"] == Probe.default_units and evidence["frame_index"] == 7
    assert evidence["model_text"] == "Probe deck *RESTART,READ"
    assert "probe complete" in evidence["log_text"]
    assert '"value": -4.25' in evidence["summary_text"] and "FRD" not in evidence["summary_text"]
    assert {item["role"] for item in evidence["files"]} == {"input", "execution_input", "res", "log"}
    assert all(item["verification"] == "recorded_match" for item in evidence["files"])

    path.write_bytes(b"42")
    with pytest.raises(ValueError, match="해시"):
        wb.open_native_results(reopened, node.id)
    bad = wb.capture_native_evidence(reopened, node.id, assets, frame_index=7)
    assert bad["parse_state"] == "missing" and bad["frame_index"] is None
    assert any(f["verification"] == "mismatch" for f in bad["files"])
    assert verify_evidence(evidence, assets) == []
    wb.set_node_file_units(reopened, node.id, {"force": "kN"})
    assert wb.selected_native_run(reopened, node.id).stale


@pytest.mark.parametrize("system, expected", [(None, Probe.default_units), ("si", {"length": "m", "force": "N"})])
def test_auxiliary_converter_uses_staged_deck_and_model_unit_precedence(wb, tmp_path, system, expected):
    model = cantilever_model()
    model.unit_system = system
    assert ModelRunAdapter(model, ProbeConverter()).expected_output_names()[0] == "custom.res"
    wb.save_project(model, tmp_path)
    run = wait_for_run(wb, wb.submit_model(model, tmp_path, Probe.solver_id))
    assert run.snapshot["execution_input"] == "case.src"
    assert run.units == run.result["summary"]["units"] == expected
    restored = wb.model_run_result(tmp_path, run.id).result
    assert restored.units == expected and restored.reaction_totals == {"fx": 0, "fz": -4.25}
    unit = expected["force"]
    assert f"반력 합 Fz -4.25 {unit}, Fx 0.0 {unit}" in format_summary_ko(run.result["summary"])


def test_manual_evidence_uses_roles_and_explicit_units(wb, tmp_path):
    source, output = tmp_path / "case.src", tmp_path / "renamed.res"
    source.write_bytes(b"*RESTART,READ")
    output.write_bytes(b"8")
    evidence = wb.import_expert_files(tmp_path / "assets", files={"input": source, "res": output},
                                      solver_id=Probe.solver_id, units={"force": "kN"})
    assert evidence["parse_state"] == "readable" and evidence["frame_index"] == 7
    assert evidence["units"] == {"force": "kN"} and evidence["unit_source"] == "user"
    assert not evidence["input_manifest"] and not any("INP" in w for w in evidence["warnings"])


@pytest.mark.parametrize("names, selected, expected", [
    (("step1.res", "step2.res"), "step2.res", ["step2.res"]),
    (("step1.res", "step2.res"), "renamed.res", []),
    (("first/end.res", "last/end.res"), "end.res", []),
])
def test_manual_file_is_never_reused_for_multiple_frames(wb, tmp_path, monkeypatch, names, selected, expected):
    probe = registry.get_solver_adapter(Probe.solver_id)
    monkeypatch.setattr(probe, "expected_output_names", lambda: names)
    observed = []

    def read(folder):
        observed.extend(p.relative_to(folder).as_posix() for p in folder.rglob("*.res"))
        return {"status": "partial" if observed else "missing"}

    monkeypatch.setattr(probe, "collect_evidence", read)
    deck, result = tmp_path / "case.src", tmp_path / selected
    deck.write_bytes(b"source")
    result.write_bytes(b"123")
    evidence = wb.import_expert_files(tmp_path / "assets", files={"input": deck, "res": result},
                                      solver_id=probe.solver_id)
    assert observed == expected
    assert any("구분할 수 없어" in w for w in evidence["warnings"]) == (not expected)


def test_ambiguous_viewer_format_cannot_pick_an_arbitrary_result(wb, tmp_path, monkeypatch):
    probe = registry.get_solver_adapter(Probe.solver_id)
    monkeypatch.setattr(probe, "viewer_formats", {"first": ("res", "a.res"), "second": ("res", "b.res")})
    run = NativeRun("a" * 32, "node", tmp_path, solver_id=probe.solver_id, state="completed",
                    parse_state="readable", finished_at="finished")
    with pytest.raises(ValueError, match="후처리 형식"):
        native_results_file(run, native_format="res")


def test_unknown_solver_never_promotes_a_coincidental_frd(wb, tmp_path):
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", "removed-plugin")
    run = NativeRun("a" * 32, node.id, tmp_path, solver_id=node.program_id, state="completed",
                    parse_state="readable", snapshot={"outputs": {"model.frd": "b" * 64}})
    wb._apply_run_selection(project, node.id, run)
    assert "output" not in node.files


@pytest.mark.parametrize("fatal", [False, True])
def test_codeaster_preserves_dynamic_files_and_only_publishes_readable_primary(wb, tmp_path, monkeypatch, fatal):
    from test_code_aster_native import _write_fixture

    spec = next(s for s in PROGRAMS if s.id == "codeaster")
    monkeypatch.setattr(wb, "programs", lambda: [ProgramStatus(spec, sys.executable)])
    project = wb.new_native_project()
    node = wb.add_program_node(project, "analysis", spec.id)
    source = tmp_path / "study.comm"
    source.write_bytes(b"DEBUT()")
    wb.set_node_file(project, node.id, source)
    wb.save_native_project(project, tmp_path / "project.json")

    def request(status, workdir, deck):
        assert deck == workdir / "study.comm" and deck.read_bytes() == source.read_bytes()
        _write_fixture(workdir / "solution.rmed")
        (workdir / "model.resu").write_text("diagnostics")
        if fatal:
            (workdir / "study.mess").write_text("NO_CONVERGENCE")
        return LaunchRequest([sys.executable, "-c", "pass"], workdir, dict(os.environ), spec.id)

    monkeypatch.setattr(registry.get_solver_adapter(spec.id), "build_run_request", request)
    run = wait_for_run(wb, wb.submit_native(project, node.id), "failed" if fatal else "readable")
    assert wb.selected_native_run(project, node.id).id == run.id
    evidence = wb.capture_native_evidence(project, node.id, tmp_path / "assets")
    assert evidence["parse_state"] == "unsupported" and evidence["units"] == {}
    assert any(f["role"] == "rmed" and f["verification"] == "recorded_match" for f in evidence["files"])
    if fatal:
        assert "output" not in node.files and "primary_native_output" not in run.result
        assert any(f["role"] == "mess" and f["verification"] == "recorded_match" for f in evidence["files"])
    else:
        assert Path(node.files["output"].path) == run.workdir / "solution.rmed"
        assert set(run.snapshot["outputs"]) == {"solution.rmed", "model.resu"}
        assert native_results_file(run, frame_index=0).suffix == ".vtu"


@pytest.mark.parametrize("name", ["job.json", ".start-solver", "custom.res"])
def test_default_staging_rejects_collisions_before_copy(tmp_path, name):
    source = tmp_path / name
    source.write_bytes(b"source")
    with pytest.raises(ValueError, match="충돌"):
        registry.stage_input(Probe(), source, tmp_path / "run", lambda: None)
    assert not (tmp_path / "run").exists()


def test_summary_uses_adapter_labels_only_for_undeclared_success(wb):
    result = ResultSet(Probe.solver_id, True, reaction_totals={"fz": 0})
    assert summarize_result(result)["units"] == Probe.default_units and result.units == {}
    result.units = {"force": "kN"}
    assert summarize_result(result)["units"] == {"force": "kN"}
    result.units, result.success = {}, False
    assert summarize_result(result)["units"] == {}


@pytest.mark.parametrize("totals, expected", [
    ({"fz": -2.5, "fx": 0.0, "fy": 1000}, "Fx 0.0 N, Fy 1,000.0 N, Fz -2.5 N"),
    ({"fx": 0, "fy": 999.996, "fz": 0}, "Fx 0.0 N, Fy 1,000.0 N, Fz 0.0 N"),
    ({"fx": -.003, "fy": None, "fz": 4}, "Fx -0.003 N, Fz 4.0 N"),
    ({"fy": 0}, "Fy 0.0 N"),
    ({"fx": 0, "fy": 0, "fz": 0}, "Fx 0.0 N, Fy 0.0 N, Fz 0.0 N"),
    ({}, ""),
])
def test_summary_all_available_axes_and_no_invented_values(totals, expected):
    result = ResultSet("calculix", True, reaction_totals=totals, units={"force": "N"})
    summary = summarize_result(result)
    assert summary["reaction_totals"] == totals and summary["reaction_totals"] is not totals
    clause = ", 반력 합 " + expected if expected else ""
    assert format_summary_ko(summary) == f"calculix 계산 완료. 최대 변위 미확인{clause}. 검증 상태: {result.verification}."
