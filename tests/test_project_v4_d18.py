"""Focused acceptance tests for Stage 1 W1: D06-v4 Project Schema & D18 LinearElastic / PrepLive Bridge."""

from __future__ import annotations

import hashlib
from importlib.metadata import EntryPoint
import json
from pathlib import Path
import socketserver
import sys
import threading
import uuid

import numpy as np
import pytest

from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QFormLayout, QMessageBox

from apps.workbench_qt.material_study import (
    ExperimentImportDialog,
    MaterialStudyWindow,
    NewStudyDialog,
    PrepMaterialApplyDialog,
)
from apps.workbench_qt.project_window import ProjectWindow
from caelab.jobs import LaunchRecord
from caelab.materials import (
    CalibrationStudyService,
    ComparisonSpec,
    ExperimentChannelSpec,
    MaterialStudyError,
    ObservableSpec,
    QuantityUnitSpec,
    default_registry,
)
from caelab.materials.contracts import (
    AdapterIdentity,
    CapabilityReport,
    ModelDescriptorV1,
    ObservableCapability,
    ParameterSpec,
)
from caelab.materials.evaluator import _dispatch_adapter_execution
from caelab.materials.prep_live import DESCRIPTOR_FORMAT, PROTOCOL_VERSION, PrepLiveClient
from caelab.materials.registry import (
    AdapterRegistry,
    EvaluationPlan,
    MaterialEvaluationRequest,
    MaterialExportPlan,
    NativeRunContext,
)
from caelab.project import (
    SCHEMA_VERSION,
    FileReference,
    NativeProject,
    ProgramNode,
    load_native_project,
    save_native_project,
)


def _qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest", "-platform", "offscreen"])
    return app


def _write_uniaxial_csv(path: Path, *, E: float = 210_000.0, nu: float = 0.30, n: int = 12) -> None:
    eps = np.linspace(0.0002, 0.0024, n)
    sigma = E * eps
    eps_lat = -nu * eps
    lines = ["strain,stress,lat_strain"]
    for ex, sx, ey in zip(eps, sigma, eps_lat):
        lines.append(f"{ex:.8g},{sx:.8g},{ey:.8g}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_shear_csv(path: Path, *, E: float = 210_000.0, nu: float = 0.30, n: int = 8) -> None:
    g = E / (2.0 * (1.0 + nu))
    gamma = np.linspace(0.0002, 0.003, n)
    tau = g * gamma
    lines = ["gamma,tau"]
    for gam, s in zip(gamma, tau):
        lines.append(f"{gam:.8g},{s:.8g}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _obs_stress() -> ObservableSpec:
    return ObservableSpec(
        id="axial_stress",
        quantity_kind="stress",
        unit="MPa",
        measure="cauchy",
        component_order=("axial_stress",),
    )


def _obs_lat() -> ObservableSpec:
    return ObservableSpec(
        id="transverse_strain",
        quantity_kind="strain",
        unit="",
        measure="engineering",
        component_order=("transverse_strain",),
    )


def _obs_shear() -> ObservableSpec:
    return ObservableSpec(
        id="shear_stress",
        quantity_kind="stress",
        unit="MPa",
        measure="cauchy",
        component_order=("shear_stress",),
        shear_convention="engineering",
    )


def _seed_elastic_study(svc: CalibrationStudyService, u_csv: Path, s_csv: Path | None = None, hold_csv: Path | None = None) -> None:
    comps: list[ComparisonSpec] = []
    svc.import_experiment(
        u_csv,
        experiment_id="u_train",
        channels=[
            ExperimentChannelSpec(
                observable_id="axial_stress",
                observable=_obs_stress(),
                column_name="stress",
                source_unit="MPa",
                independent_column="strain",
                independent_unit="",
            ),
            ExperimentChannelSpec(
                observable_id="transverse_strain",
                observable=_obs_lat(),
                column_name="lat_strain",
                source_unit="",
                independent_column="strain",
                independent_unit="",
            ),
        ],
        unit_specs={
            "strain": QuantityUnitSpec("", "strain"),
            "stress": QuantityUnitSpec("MPa", "stress"),
            "lat_strain": QuantityUnitSpec("", "strain"),
        },
        conditions={},
        split="train",
        replicate_group="u-g1",
        expected_revision=svc.snapshot().document_revision,
    )
    comps.append(
        ComparisonSpec(
            id="u_train_stress",
            experiment_id="u_train",
            observable_id="axial_stress",
            split="train",
            scale=200.0,
            weight=0.5,
            required_for_fit=True,
            acceptance_limit=1e-2,
            sample_weights_policy="uniform",
        )
    )
    comps.append(
        ComparisonSpec(
            id="u_train_lat",
            experiment_id="u_train",
            observable_id="transverse_strain",
            split="train",
            scale=1e-3,
            weight=0.5,
            required_for_fit=True,
            acceptance_limit=1e-2,
            sample_weights_policy="uniform",
        )
    )

    if s_csv is not None:
        svc.import_experiment(
            s_csv,
            experiment_id="s_train",
            channels=[
                ExperimentChannelSpec(
                    observable_id="shear_stress",
                    observable=_obs_shear(),
                    column_name="tau",
                    source_unit="MPa",
                    independent_column="gamma",
                    independent_unit="",
                ),
            ],
            unit_specs={"gamma": QuantityUnitSpec("", "strain"), "tau": QuantityUnitSpec("MPa", "stress")},
            conditions={},
            split="train",
            replicate_group="s-g1",
            expected_revision=svc.snapshot().document_revision,
        )
        comps.append(
            ComparisonSpec(
                id="s_train_tau",
                experiment_id="s_train",
                observable_id="shear_stress",
                split="train",
                scale=100.0,
                weight=0.5,
                required_for_fit=True,
                acceptance_limit=1e-2,
                sample_weights_policy="uniform",
            )
        )

    if hold_csv is not None:
        svc.import_experiment(
            hold_csv,
            experiment_id="u_hold",
            channels=[
                ExperimentChannelSpec(
                    observable_id="axial_stress",
                    observable=_obs_stress(),
                    column_name="stress",
                    source_unit="MPa",
                    independent_column="strain",
                    independent_unit="",
                ),
            ],
            unit_specs={"strain": QuantityUnitSpec("", "strain"), "stress": QuantityUnitSpec("MPa", "stress")},
            conditions={},
            split="holdout",
            replicate_group="u-hold",
            expected_revision=svc.snapshot().document_revision,
        )
        comps.append(
            ComparisonSpec(
                id="u_hold_stress",
                experiment_id="u_hold",
                observable_id="axial_stress",
                split="holdout",
                scale=200.0,
                weight=1.0,
                required_for_fit=False,
                required_for_validation=True,
                acceptance_limit=1e-2,
                sample_weights_policy="uniform",
            )
        )

    svc.configure(
        parameters=svc.parameters(),
        comparisons=comps,
        assessment_policy={"selection_policy": {"mode": "training_only"}},
        expected_revision=svc.snapshot().document_revision,
    )


class _LoopbackPrepServer:
    """Minimal loopback TCP line-JSON server matching PrepLiveClient protocol."""

    def __init__(self, tmp_path: Path) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.fail_commit = False
        self.committed_requests: list[dict] = []
        self.handle = {"document_id": "doc-1", "document_epoch": 1, "revision": 10}
        self.drop_once = False
        self.no_delivery = False
        self.receipts = {}
        self.cards = [
            {
                "ref": {"native_scope": "/MAT/LAW1/7", "material_id": 7, "keyword": "/MAT/LAW1"},
                "keyword": "/MAT/LAW1",
                "label": "Steel_Base",
                "group": "material",
                "icon": "material",
            }
        ]
        self.token = "secret-live-token"
        self.server_id = str(uuid.uuid4())
        outer = self

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                raw_line = self.rfile.readline()
                if not raw_line:
                    return
                req = json.loads(raw_line.decode("utf-8"))
                req_id = req.get("id")
                if req.get("token") != outer.token:
                    resp = {"id": req_id, "error": {"code": "unauthorized", "message": "bad token"}}
                    self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                    return
                method = str(req.get("method") or "")
                params = dict(req.get("params") or {})
                outer.calls.append((method, params))

                if method == "document.describe":
                    result = {"handle": dict(outer.handle), "server_id": outer.server_id}
                elif method == "document.cards":
                    result = {"handle": dict(outer.handle), "cards": list(outer.cards)}
                elif method == "material.prepare_apply":
                    outer.evaluation_digest = params["evaluation_digest"]
                    p = params.get("parameters") or {}
                    e_val = float(p.get("E", {}).get("value", 210000.0))
                    nu_val = float(p.get("nu", {}).get("value", 0.3))
                    rho_val = float(p.get("rho", {}).get("value", 7.85e-9))
                    base_sha = hashlib.sha256(b"baseline").hexdigest()
                    cand_sha = hashlib.sha256(f"{e_val}:{nu_val}:{rho_val}".encode("utf-8")).hexdigest()
                    result = {
                        "plan_id": str(uuid.uuid4()),
                        "supported": True,
                        "reason_codes": [],
                        "changes_preview": [
                            {"diff": f"- E=200000.0, nu=0.29\n+ E={e_val:.6g}, nu={nu_val:.6g}, rho={rho_val:.6g}"}
                        ],
                        "handle": dict(outer.handle),
                        "baseline_hashes": {"card_sha256": base_sha},
                        "candidate_hashes": {"card_sha256": cand_sha},
                        "work_units": {"mass": "Mg", "length": "mm", "time": "s", "stress": "MPa"},
                    }
                elif method == "material.commit_apply":
                    if outer.fail_commit:
                        resp = {"id": req_id, "error": {"code": "document_conflict", "message": "stale revision"}}
                        self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                        return
                    if outer.no_delivery:
                        return
                    if req_id in outer.receipts:
                        self.wfile.write(outer.receipts[req_id])
                        return
                    outer.committed_requests.append(params)
                    outer.handle["revision"] += 1
                    result = {
                        "status": "committed",
                        "reason_codes": [],
                        "applied_hashes": params["candidate_hashes"],
                        "evaluation_digest": outer.evaluation_digest,
                        "provenance": params["provenance"],
                        "handle_after": dict(outer.handle),
                        "command_id": f"1:{outer.handle['revision']}",
                    }
                else:
                    resp = {"id": req_id, "error": {"code": "method_not_found", "message": method}}
                    self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
                    return

                payload = (json.dumps({"id": req_id, "result": result}) + "\n").encode("utf-8")
                if method == "material.commit_apply":
                    outer.receipts[req_id] = payload
                    if outer.drop_once:
                        outer.drop_once = False
                        return
                self.wfile.write(payload)

        class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True

        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.descriptor_path = tmp_path / "prep_live.json"
        self.descriptor_path.write_text(
            json.dumps(
                {
                    "format": DESCRIPTOR_FORMAT,
                    "version": PROTOCOL_VERSION,
                    "host": "127.0.0.1",
                    "port": self.httpd.server_address[1],
                    "token": self.token,
                    "server_id": self.server_id,
                }
            ),
            encoding="utf-8",
        )

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_project_schema_v4_backcompat_save_as_and_open_edit_lock(tmp_path: Path):
    assert SCHEMA_VERSION == 4

    for legacy_ver in (1, 2, 3):
        legacy_dir = tmp_path / f"v{legacy_ver}"
        legacy_dir.mkdir()
        (legacy_dir / "demo.runs").mkdir()
        legacy_file = legacy_dir / "demo.caelab.json"
        legacy_file.write_text(
            json.dumps(
                {
                    "schema_version": legacy_ver,
                    "name": f"Legacy v{legacy_ver}",
                    "run_store": "demo.runs",
                    "run_store_expected": True,
                    "nodes": {},
                    "connections": [],
                }
            ),
            encoding="utf-8",
        )
        loaded = load_native_project(legacy_file)
        assert loaded.name == f"Legacy v{legacy_ver}"

    proj_dir = tmp_path / "v4_orig"
    proj_dir.mkdir()
    proj = NativeProject(name="ElasticProject")
    study_path = proj_dir / "steel.caemat.json"
    with CalibrationStudyService.create(study_path, name="SteelStudy", model="A-ELA-ISO-1", adapter="1.0.0") as svc:
        study_id = svc.snapshot().study_id

    proj.nodes["res-1"] = ProgramNode(id="res-1", kind="research", program_id="caelab_material_study")
    proj_file = proj_dir / "elastic.caelab.json"
    save_native_project(proj, proj_file)
    proj.nodes["res-1"].files["material_study"] = FileReference(str(study_path.resolve()))
    save_native_project(proj, proj_file)

    raw_saved = json.loads(proj_file.read_text(encoding="utf-8"))
    assert raw_saved["schema_version"] == 4
    mat_ref = raw_saved["nodes"]["res-1"]["files"]["material_study"]
    assert mat_ref["study_id"] == study_id

    copy_file = tmp_path / "v4_copy" / "elastic_copy.caelab.json"
    save_native_project(proj, copy_file)
    reloaded_copy = load_native_project(copy_file)
    copied_mat = Path(reloaded_copy.nodes["res-1"].files["material_study"].path)
    assert copied_mat.is_file()
    assert copied_mat != study_path
    assert (copied_mat.parent / f"{copied_mat.name.removesuffix('.caemat.json')}.caemat-data").is_dir()

    reopened = load_native_project(proj_file)
    with CalibrationStudyService.open(study_path, read_only=False):
        with pytest.raises(ValueError, match="STUDY_OPEN_FOR_EDIT"):
            save_native_project(reopened, tmp_path / "v4_blocked" / "blocked.caelab.json")


def test_project_window_research_box_launch_and_toolbox(tmp_path: Path, monkeypatch):
    _qt_app()
    proj_file = tmp_path / "win_proj" / "proj.caelab.json"
    proj_file.parent.mkdir()
    proj = NativeProject(name="WinMat")
    save_native_project(proj, proj_file)

    window = ProjectWindow()
    assert window.open_project(proj_file, confirm=False) is True
    launches = []

    def fake_launch(req):
        launches.append(req)
        return LaunchRecord(id=1, request=req, state="opened")

    monkeypatch.setattr(window.workbench.jobs, "launch", fake_launch)
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.Save)
    box = window.add_box("research", "caelab_material_study")
    monkeypatch.setattr(NewStudyDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    window.open_box(box)
    assert not launches and not window.project.nodes[box.node_id].files
    assert not (window.project.run_store / "materials" / box.node_id).exists()

    def choose_elastic(dialog):
        assert dialog.model_combo.currentData() == "B-VIS-TRS-1"
        dialog.model_combo.setCurrentIndex(dialog.model_combo.findData("A-ELA-ISO-1"))
        dialog.name_edit.setText("탄성 동정")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(NewStudyDialog, "exec", choose_elastic)
    window.open_selected()

    assert len(launches) == 1
    req = launches[0]
    assert req.program_id == "caelab_material_study"
    assert "apps.workbench_qt.material_study" in req.argv
    assert "--project" in req.argv and "--node" in req.argv
    mat_ref = window.project.nodes[box.node_id].files["material_study"]
    assert Path(mat_ref.path).is_file()
    with CalibrationStudyService.open(mat_ref.path) as opened:
        assert opened._descriptor().model_id == "A-ELA-ISO-1" and opened.name == "탄성 동정"
        original_id = opened.study_id
        csv_file = tmp_path / "tensile.csv"
        _write_uniaxial_csv(csv_file, E=210_000, nu=.30)
        _seed_elastic_study(opened, csv_file)
        evaluation = opened.evaluate({"E": 210000., "nu": .30, "rho": 7.85e-9},
                                     expected_revision=opened.snapshot().document_revision)
        opened.save(view_state={"selected_eval_id": evaluation.evaluation_id})
    monkeypatch.setattr(NewStudyDialog, "exec", lambda self: pytest.fail("opened an existing study as new"))
    window._dirty = False
    assert window.open_project(proj_file, confirm=False)
    window.open_box(window.boxes[box.node_id])
    assert len(launches) == 2
    target = window.project.nodes[box.node_id].files["material_study"]
    with CalibrationStudyService.open(target.path) as reopened:
        assert reopened.study_id == original_id
        assert reopened.evaluation(evaluation.evaluation_id).physical_parameters["E"] == 210000.

    window._dirty = False
    window.close()


def test_linear_elastic_calibration_card_export_and_split_capabilities(tmp_path: Path):
    reg = default_registry()
    prony = reg.get("B-VIS-TRS-1", None)
    elastic = reg.get("A-ELA-ISO-1", None)

    prony_cap = prony.capabilities(prony.descriptor(), None)
    assert prony_cap.supports_report_export is True
    assert prony_cap.supports_native_card is False
    assert prony_cap.supports_apply is False

    ela_cap = elastic.capabilities(elastic.descriptor(), None)
    assert ela_cap.supports_report_export is True
    assert ela_cap.supports_native_card is True
    assert ela_cap.supports_apply is True

    u_train = tmp_path / "uniaxial_train.csv"
    s_train = tmp_path / "shear_train.csv"
    u_hold = tmp_path / "uniaxial_holdout.csv"
    _write_uniaxial_csv(u_train, E=205_000.0, nu=0.29, n=12)
    _write_shear_csv(s_train, E=205_000.0, nu=0.29, n=8)
    _write_uniaxial_csv(u_hold, E=205_000.0, nu=0.29, n=9)

    study_path = tmp_path / "steel.caemat.json"
    with CalibrationStudyService.create(study_path, name="SteelCal", model="A-ELA-ISO-1", adapter="1.0.0") as svc:
        _seed_elastic_study(svc, u_train, s_train, u_hold)
        perturbed = []
        for p in svc.parameters():
            if p.id == "E":
                perturbed.append(
                    ParameterSpec(
                        id=p.id, name=p.name, unit=p.unit, lower=p.lower, upper=p.upper,
                        default=175_000.0, transform=p.transform, role=p.role,
                    )
                )
            elif p.id == "nu":
                perturbed.append(
                    ParameterSpec(
                        id=p.id, name=p.name, unit=p.unit, lower=p.lower, upper=p.upper,
                        default=0.24, transform=p.transform, role=p.role,
                    )
                )
            else:
                perturbed.append(p)
        svc.configure(
            parameters=perturbed,
            comparisons=svc.comparisons(),
            assessment_policy=svc.assessment_policy(),
            expected_revision=svc.snapshot().document_revision,
        )
        campaign = svc.optimize(expected_revision=svc.snapshot().document_revision)
        first_diag = svc.evaluation(campaign.evaluation_ids[0]).diagnostics if campaign.evaluation_ids else ()
        assert campaign.state == "completed", f"optimize failed: {campaign}; first_diag={first_diag}"
        assert campaign.selected_ids, f"no selected evaluation: {campaign}"
        sel_id = campaign.selected_ids[0]

        eval_art = svc.evaluation(sel_id)
        assert eval_art.physical_parameters["E"] == pytest.approx(205_000.0, rel=1e-2)
        assert eval_art.physical_parameters["nu"] == pytest.approx(0.29, rel=2e-2)

        out_dir = tmp_path / "exported_cards"
        out_dir.mkdir()
        exp_receipt = svc.export(sel_id, out_dir, expected_revision=svc.snapshot().document_revision)
        assert exp_receipt.export_id
        assert exp_receipt.evaluation_id == sel_id
        assert len(exp_receipt.artifacts) >= 3
        rad_file = out_dir / "radioss_law1.rad"
        inp_file = out_dir / "calculix_elastic.inp"
        rpt_file = out_dir / "linear_elastic_report.json"
        assert "/MAT/LAW1" in rad_file.read_text(encoding="utf-8")
        assert "*ELASTIC" in inp_file.read_text(encoding="utf-8")
        assert json.loads(rpt_file.read_text(encoding="utf-8"))["supports_native_card"] is True

        single_rad = tmp_path / "steel.rad"
        svc.export(sel_id, single_rad, expected_revision=svc.snapshot().document_revision)
        assert "/MAT/LAW1" in single_rad.read_text(encoding="utf-8")


def test_prep_live_prepare_commit_and_conflict_failure(tmp_path: Path):
    srv = _LoopbackPrepServer(tmp_path)
    try:
        u_csv = tmp_path / "tensile.csv"
        _write_uniaxial_csv(u_csv, E=210_000.0, nu=0.31)
        study_path = tmp_path / "live_steel.caemat.json"
        with CalibrationStudyService.create(study_path, name="LiveSteel", model="A-ELA-ISO-1", adapter="1.0.0") as svc:
            _seed_elastic_study(svc, u_csv)
            eval_receipt = svc.evaluate({"E": 210_000.0, "nu": 0.31, "rho": 7.85e-9}, expected_revision=svc.snapshot().document_revision)
            eval_id = eval_receipt.evaluation_id
            assert eval_id is not None

            client = PrepLiveClient(srv.descriptor_path)
            handle, cards = client.list_material_cards()
            assert len(cards) == 1

            plan = svc.prepare_apply(
                eval_id,
                {"target": cards[0]["ref"], "handle": handle},
                expected_revision=svc.snapshot().document_revision,
                connection=client,
            )
            assert plan.supported is True
            assert plan.profile_id == "radioss_law1_elastic_v1"

            srv.fail_commit = True
            with pytest.raises(MaterialStudyError) as conflict_exc:
                svc.commit_apply(plan, expected_revision=svc.snapshot().document_revision, connection=client)
            assert conflict_exc.value.code == "REVISION_MISMATCH"
            srv.fail_commit = False

            receipt = svc.commit_apply(plan, expected_revision=svc.snapshot().document_revision, connection=client)
            assert receipt.status == "committed"
            assert receipt.command_id == "1:11"
            assert len(srv.committed_requests) == 1
            sent = srv.committed_requests[0]
            assert isinstance(sent.get("provenance"), dict)
            for prov_key in (
                "study_id",
                "evaluation_id",
                "selection_id",
                "content_revision",
                "parameter_set_sha256",
                "holdout_status",
                "source_fingerprint",
            ):
                assert sent["provenance"].get(prov_key), f"missing provenance field {prov_key}"
    finally:
        srv.close()


def test_entry_points_plugin_discovery_and_native_run_hook(tmp_path: Path, monkeypatch):
    dummy_identity = AdapterIdentity(
        id="caelab.dummy_native",
        version="0.1.0",
        implementation_sha256="a" * 64,
    )
    param_spec = ParameterSpec(
        id="k", name="k", unit="MPa", lower=1.0, upper=1e6, default=10.0, transform="linear", role="free"
    )
    obs_cap = ObservableCapability(
        observable_id="axial_stress",
        value_kinds=("real",),
        representations=("scalar",),
        locations=("material_point",),
        supported_units=("MPa",),
    )

    class _DummyPluginAdapter:
        @property
        def identity(self) -> AdapterIdentity:
            return dummy_identity

        def descriptor(self) -> ModelDescriptorV1:
            return ModelDescriptorV1(
                model_id="X-PLG-NATIVE-1",
                model_revision="1",
                family="elastic",
                name="DummyPlugin",
                parameter_specs=(param_spec,),
                observable_capabilities=(obs_cap,),
                level="native_fe",
                supports_export=True,
                supports_apply=False,
                supports_report_export=True,
                supports_native_card=False,
            )

        def capabilities(self, model=None, environment=None) -> CapabilityReport:
            return CapabilityReport(
                adapter=dummy_identity,
                model_id="X-PLG-NATIVE-1",
                model_revision="1",
                level="native_fe",
                supported=True,
                can_run=True,
                differentiable=False,
                observable_capabilities=(obs_cap,),
                supports_export=True,
                supports_apply=False,
                supports_report_export=True,
                supports_native_card=False,
            )

        def validate(self, model, parameters, experiments, numerical_settings=None):
            return ()

        def plan(self, request):
            return EvaluationPlan(
                plan_id="plan-native-1",
                evaluation_id=request.evaluation_id,
                request_id=request.request_id,
                study_revision=request.study_revision,
                model_id="X-PLG-NATIVE-1",
                model_revision="1",
                adapter=dummy_identity,
                kind="native_run",
                execution_phase=request.execution_phase,
                physical_parameters=request.physical_parameters,
            )

        def execute(self, plan, request, *, data_root, study_id, cancel_event=None):
            raise AssertionError("in-process execute must not run for kind='native_run'")

        def collect(self, plan, artifacts, *, data_root, study_id):
            raise NotImplementedError

        def export(self, evaluation_artifact, *, destination=None):
            raise NotImplementedError

    ep = EntryPoint(
        name="dummy_plugin",
        value=f"{__name__}:_make_dummy_adapter",
        group="caelab.material_adapters",
    )
    import importlib.metadata as im

    monkeypatch.setattr(im, "entry_points", lambda group=None: (ep,) if group == "caelab.material_adapters" else ())
    setattr(sys.modules[__name__], "_make_dummy_adapter", lambda: _DummyPluginAdapter())

    reg = AdapterRegistry()
    reg.discover_entry_points("caelab.material_adapters")
    loaded_adapter = reg.get("X-PLG-NATIVE-1", None)
    assert loaded_adapter.descriptor().model_id == "X-PLG-NATIVE-1"

    req = MaterialEvaluationRequest(
        request_id="req-native-1",
        evaluation_id="eval-native-1",
        study_id="study-native",
        study_revision="rev-1",
        model_descriptor=loaded_adapter.descriptor(),
        parameter_specs=(param_spec,),
        physical_parameters={"k": 10.0},
        experiments=(),
        numerical_settings={"mode": "native"},
        execution_phase="exploration",
    )
    plan = loaded_adapter.plan(req)

    with pytest.raises(MaterialStudyError) as missing_exc:
        _dispatch_adapter_execution(
            loaded_adapter,
            plan,
            req,
            data_root=tmp_path,
            study_id="study-native",
            native_runner=None,
        )
    assert missing_exc.value.code == "BACKEND_UNAVAILABLE"

    observed_contexts: list[NativeRunContext] = []

    def fake_native_runner(in_plan: EvaluationPlan, in_req: MaterialEvaluationRequest, *, context: NativeRunContext):
        observed_contexts.append(context)
        return {"status": "ok", "run_id": "native-run-1"}

    res = _dispatch_adapter_execution(
        loaded_adapter,
        plan,
        req,
        data_root=tmp_path,
        study_id="study-native",
        native_runner=fake_native_runner,
    )
    assert res["run_id"] == "native-run-1"
    assert len(observed_contexts) == 1
    assert observed_contexts[0].run_store_root == tmp_path / "native_runs"


def test_new_study_action_keeps_original_until_both_choices_are_confirmed(tmp_path, monkeypatch):
    _qt_app()
    target = tmp_path / "steel.caemat.json"
    win = MaterialStudyWindow()
    try:
        original = win.service.study_id
        monkeypatch.setattr(NewStudyDialog, "exec", lambda _: QDialog.DialogCode.Rejected)
        win.act_new.trigger()
        assert win.service.study_id == original and not target.exists()

        def elastic(dialog):
            dialog.model_combo.setCurrentIndex(dialog.model_combo.findData("A-ELA-ISO-1"))
            dialog.name_edit.setText("인장 시험")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(NewStudyDialog, "exec", elastic)
        destinations = iter(["", str(target)])
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (next(destinations), ""))
        win.act_new.trigger()
        assert win.service.study_id == original and not target.exists()
        win.act_new.trigger()
        created = win.service.study_id
        assert created != original and win.study_title_label.text() == "인장 시험"
    finally:
        win.close()
    with CalibrationStudyService.open(target) as reopened:
        assert reopened.study_id == created
        assert reopened._descriptor().model_id == "A-ELA-ISO-1"
        assert {p.id for p in reopened.parameters()} == {"E", "nu", "rho"}


@pytest.mark.parametrize("restart", [False, True])
def test_prep_apply_dialog_preserves_uncertain_commit_without_reapplying(tmp_path, monkeypatch, restart):
    _qt_app()
    monkeypatch.delenv("CAELAB_PREP_LIVE_DESCRIPTOR", raising=False)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, text: warnings.append(title))
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.No)
    server = _LoopbackPrepServer(tmp_path)
    server.drop_once = True
    path = tmp_path / "steel.caemat.json"
    csv = tmp_path / "steel.csv"
    _write_uniaxial_csv(csv)
    try:
        with CalibrationStudyService.create(path, name="Steel", model="A-ELA-ISO-1") as svc:
            _seed_elastic_study(svc, csv)
            eid = svc.evaluate({"E": 205_000., "nu": .31, "rho": 7.85e-9},
                               expected_revision=svc.snapshot().document_revision).evaluation_id
            dlg = PrepMaterialApplyDialog(svc, eid, connection=server.descriptor_path)
            assert dlg.prepare_preview()
            diff = dlg.preview_edit.toPlainText()
            dlg.btn_commit.click()
            assert warnings == ["적용 여부 미확인"]
            assert dlg.apply_receipt is None and len(server.committed_requests) == 1
            assert not dlg.btn_prepare.isEnabled() and "영수증" in dlg.btn_commit.text()
            assert not dlg.load_material_cards() and not dlg.prepare_preview()
            dlg.close()
            if not restart:
                server.handle["revision"] = 12  # Undo in Prep.
                dlg = PrepMaterialApplyDialog(svc, eid)
                assert dlg.preview_edit.toPlainText() == diff
                dlg.btn_commit.click()
                assert dlg.recovered and dlg.apply_receipt.command_id == "1:11"
                assert dlg.apply_receipt.handle_after["revision"] == 11 and server.handle["revision"] == 12
                assert not dlg.commit_prepared()
                dlg.close()
        with CalibrationStudyService.open(path) as reopened:
            assert bool(reopened.pending_apply_status(eid)) == restart
            if restart:
                before = list(server.calls)
                dlg = PrepMaterialApplyDialog(reopened, eid, connection=server.descriptor_path)
                assert "미확인" in dlg.unit_summary_label.text() and not dlg.btn_commit.isEnabled()
                assert not dlg.commit_prepared() and not dlg.load_material_cards()
                assert server.calls == before
                monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
                assert dlg.load_material_cards() and not dlg.btn_commit.isEnabled()
                assert dlg.prepare_preview() and dlg.btn_commit.isEnabled()
                dlg.close()
        assert len(server.committed_requests) == 1
        assert server.token not in path.read_text(encoding="utf8")
    finally:
        server.close()


def test_select_one_of_two_unconfirmed_card_edits_and_reopen_receipt(tmp_path, monkeypatch):
    _qt_app()
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    server = _LoopbackPrepServer(tmp_path)
    server.cards.append(dict(server.cards[0], ref={"native_scope": "/MAT/LAW1/8", "material_id": 8,
                                                   "keyword": "/MAT/LAW1"}, label="Plate"))
    server.drop_once = True
    path = tmp_path / "steel.caemat.json"
    csv = tmp_path / "steel.csv"
    _write_uniaxial_csv(csv)
    try:
        with CalibrationStudyService.create(path, name="Steel", model="A-ELA-ISO-1") as svc:
            _seed_elastic_study(svc, csv)
            eid = svc.evaluate({"E": 205_000., "nu": .31, "rho": 7.85e-9},
                               expected_revision=svc.snapshot().document_revision).evaluation_id
            dlg = PrepMaterialApplyDialog(svc, eid, connection=server.descriptor_path)
            assert dlg.prepare_preview() and not dlg.commit_prepared()
            first = svc.pending_apply_status(eid)["request_id"]
            assert dlg.load_material_cards()
            dlg.card_combo.setCurrentIndex(1)
            server.no_delivery = True
            assert dlg.prepare_preview() and not dlg.commit_prepared()
            second = svc.pending_apply_status(eid)["request_id"]
            dlg.close()
            assert first != second and len(server.committed_requests) == 1
            server.no_delivery = False
            dlg = PrepMaterialApplyDialog(svc, eid)
            assert "/MAT/LAW1/8" in dlg.apply_history.currentText()
            dlg.apply_history.setCurrentIndex(2)
            assert "/MAT/LAW1/7" in dlg.apply_history.currentText()
            assert dlg.commit_prepared() and dlg.recovered
            assert svc.pending_apply_status(eid)["request_id"] == second
        with CalibrationStudyService.open(path) as reopened:
            dlg = PrepMaterialApplyDialog(reopened, eid)
            assert "미확인" in dlg.apply_history.currentText() and not dlg.btn_commit.isEnabled()
            dlg.apply_history.setCurrentIndex(2)
            assert "개정 11" in dlg.preview_edit.toPlainText() and "1:11" in dlg.preview_edit.toPlainText()
            assert not dlg.btn_commit.isEnabled()
            dlg.close()
            other = reopened.evaluate({"E": 207_000., "nu": .31, "rho": 7.85e-9},
                                      expected_revision=reopened.snapshot().document_revision).evaluation_id
        before = path.read_bytes(), list(server.calls)
        monkeypatch.setenv("CAELAB_PREP_LIVE_DESCRIPTOR", str(server.descriptor_path))
        inspected = []

        def inspect(dlg):
            inspected.append(dlg.apply_history.currentText())
            assert not dlg.btn_load_cards.isEnabled() and not dlg.btn_commit.isEnabled()
            assert not dlg.prepare_preview() and not dlg.commit_prepared() and not dlg.load_material_cards()
            dlg.apply_history.setCurrentIndex(2)
            inspected.append(dlg.preview_edit.toPlainText())
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(PrepMaterialApplyDialog, "exec", inspect)
        win = MaterialStudyWindow(study_path=path, read_only=True)
        try:
            from PySide6.QtCore import Qt

            table = win.history_table
            indices = {table.item(i, 0).data(Qt.ItemDataRole.UserRole): i for i in range(table.rowCount())}
            for selected in (eid, other, eid):
                table.selectRow(indices[selected])
                assert win.btn_apply_prep.isEnabled() == win.act_apply_prep.isEnabled() == (selected == eid)
            win.act_apply_prep.trigger()
            assert "미확인" in inspected[0] and "개정 11" in inspected[1]
        finally:
            win.close()
        assert before == (path.read_bytes(), server.calls)
        assert len(server.committed_requests) == 1
    finally:
        server.close()


def test_elastic_csv_scales_follow_the_selected_channels_and_units(tmp_path, monkeypatch):
    _qt_app()
    csv = tmp_path / "sample.csv"
    _write_uniaxial_csv(csv)
    path = tmp_path / "example.caemat.json"
    with CalibrationStudyService.create(path, name="Elastic", model="A-ELA-ISO-1"):
        pass
    win = MaterialStudyWindow(study_path=path)
    try:
        def edit(dlg):
            assert dlg.kind_combo.currentData() == "uniaxial"
            dlg.val2_col_combo.setCurrentText("lat_strain")
            assert not dlg.aux_scale_spin.isHidden()
            assert dlg.build_import_kwargs()["scales"] == {"axial_stress": 100., "transverse_strain": .001}
            dlg.dep_unit_combo.setCurrentText("Pa")
            dlg.scale_spin.setValue(.25)
            dlg.dep_unit_combo.setCurrentText("GPa")
            assert dlg.scale_spin.value() == 2.5e-10
            dlg.dep_unit_combo.setCurrentText("Pa")
            assert dlg.scale_spin.value() == .25
            dlg.dep_unit_combo.setCurrentText("MPa")
            dlg.scale_spin.setValue(200.)
            dlg.aux_scale_spin.setValue(.0001)
            for unit, stress in (("GPa", .2), ("kPa", 200_000.), ("Pa", 2e8), ("MPa", 200.)):
                dlg.dep_unit_combo.setCurrentText(unit)
                assert unit in dlg.scale_label.text()
                assert dlg.build_import_kwargs()["scales"] == {"axial_stress": stress, "transverse_strain": .0001}
            dlg.val2_col_combo.setCurrentIndex(0)
            assert dlg.aux_scale_spin.isHidden()
            assert dlg.build_import_kwargs()["scales"] == {"axial_stress": 200.}
            dlg.val2_col_combo.setCurrentText("lat_strain")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(csv), ""))
        monkeypatch.setattr(ExperimentImportDialog, "exec", edit)
        warnings = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
        win.on_import_csv()
        assert not warnings
        dialog = ExperimentImportDialog(csv, win)
        dialog.val2_col_combo.setCurrentText("lat_strain")
        dialog.kind_combo.setCurrentIndex(dialog.kind_combo.findData("shear"))
        assert dialog.aux_scale_spin.isHidden()
        assert set(dialog.build_import_kwargs()["scales"]) == {"shear_stress"}
        dialog.close()
    finally:
        win.close()
    with CalibrationStudyService.open(path, read_only=True) as svc:
        comps = svc.comparisons()
        assert {c.observable_id: c.scale for c in comps} == {"axial_stress": 200., "transverse_strain": .0001}
        assert all(c.acceptance_limit is None and c.weight == .5 for c in comps)


def test_offscreen_elastic_dialogs_and_provenance(tmp_path: Path, monkeypatch):
    from PySide6.QtCore import Qt

    _qt_app()
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, text, *_args, **_kw: warnings.append((str(title), str(text))) or QMessageBox.StandardButton.Ok,
    )
    u_csv = tmp_path / "elastic.csv"
    _write_uniaxial_csv(u_csv, E=210_000.0, nu=0.30)

    study_path = tmp_path / "gui_elastic.caemat.json"
    with CalibrationStudyService.create(study_path, name="GuiElastic", model="A-ELA-ISO-1", adapter="1.0.0") as svc:
        _seed_elastic_study(svc, u_csv)
        eval_receipt = svc.evaluate({"E": 210_000.0, "nu": 0.30, "rho": 7.85e-9}, expected_revision=svc.snapshot().document_revision)
        eval_id = eval_receipt.evaluation_id
    assert eval_id is not None

    win = MaterialStudyWindow(study_path=study_path)
    try:
        roots = [win.study_tree.topLevelItem(i) for i in range(win.study_tree.topLevelItemCount())]
        initial = next(item for item in roots if item.text(0).startswith("매개변수 초기값"))
        e_row = next(i for i in range(win.param_table.rowCount())
                     if win.param_table.item(i, 0).data(Qt.ItemDataRole.UserRole) == "E")
        assert initial.child(e_row).text(0).startswith("E = ")
        assert float(win.param_table.item(e_row, 7).text()) == 210_000.0
        plotted = {}
        for index in range(win.plot_selector.count()):
            win.plot_selector.setCurrentIndex(index)
            channel = win.plot_selector.currentData()
            assert channel[:2] == ("channel", "u_train")
            assert len(win.ax_curve.lines) == 2 and len(win.ax_resid.lines) >= 1
            assert all(data[2] == channel[2] for data in win._plot_channels.values())
            assert win.ax_curve.get_xscale() == win.ax_resid.get_xscale() == "linear"
            plotted[channel[2]] = (win.ax_curve.get_ylabel(), np.array(win.ax_curve.lines[1].get_ydata()))
        assert "MPa" in plotted["axial_stress"][0]
        assert "횡방향 변형률" in plotted["transverse_strain"][0] and "MPa" not in plotted["transverse_strain"][0]
        np.testing.assert_allclose(plotted["transverse_strain"][1], -.30 * plotted["axial_stress"][1] / 210000.)
        imp = ExperimentImportDialog(u_csv, win)
        kinds = [imp.kind_combo.itemData(i) for i in range(imp.kind_combo.count())]
        assert kinds == ["uniaxial", "shear"]
        assert imp._temp_required is False
        imp.close()

        captured_rows: list[list[tuple[str, str]]] = []

        def inspect_exec(dialog):
            form = dialog.findChild(QFormLayout)
            captured_rows.append(
                [
                    (
                        form.itemAt(r, QFormLayout.ItemRole.LabelRole).widget().text(),
                        form.itemAt(r, QFormLayout.ItemRole.FieldRole).widget().text(),
                    )
                    for r in range(form.rowCount())
                ]
            )
            return QDialog.DialogCode.Rejected

        monkeypatch.setattr(QDialog, "exec", inspect_exec)
        win.act_provenance.trigger()
        assert len(captured_rows) == 1
        row_map = dict(captured_rows[0])
        assert row_map["보고서 내보내기"] == "지원"
        assert row_map["솔버 카드 내보내기"] == "지원"
        assert row_map["열린 문서 적용"] == "지원"
        assert win.btn_apply_prep.isEnabled() is True
        assert win.btn_export.text() == "물성 카드 · 보고서 내보내기…"

        # Triggering act_apply_prep opens PrepMaterialApplyDialog cleanly
        opened_apply_dialogs: list[PrepMaterialApplyDialog] = []
        monkeypatch.setattr(
            QDialog,
            "exec",
            lambda dialog: (opened_apply_dialogs.append(dialog) or QDialog.DialogCode.Rejected)
            if isinstance(dialog, PrepMaterialApplyDialog)
            else QDialog.DialogCode.Rejected,
        )
        win.act_apply_prep.trigger()
        assert len(opened_apply_dialogs) == 1

        # Prony TRS window disables direct Prep apply
        prony_win = MaterialStudyWindow()
        try:
            assert prony_win.btn_apply_prep.isEnabled() is False
            assert prony_win.btn_export.text() == "보고서 내보내기…"
        finally:
            prony_win.close()

        srv = _LoopbackPrepServer(tmp_path)
        try:
            dlg = PrepMaterialApplyDialog(win.service, eval_id, win, connection=PrepLiveClient(srv.descriptor_path))
            assert dlg.load_material_cards() is True, f"load_material_cards warnings={warnings}"
            assert dlg.prepare_preview() is True, f"prepare_preview warnings={warnings}"
            assert dlg.btn_commit.isEnabled() is True
            assert "/MAT/LAW1" in dlg.card_combo.currentText()
            assert dlg.commit_prepared() is True, f"commit_prepared warnings={warnings}"
            assert dlg.apply_receipt is not None and dlg.apply_receipt.command_id == "1:11"
            dlg.close()
        finally:
            srv.close()
    finally:
        win.close()


def test_w1_codex_qa_regressions(tmp_path: Path, monkeypatch):
    from apps.workbench_qt.material_study import _project_study_reference
    from caelab.artifact_refs import canonical_sha256
    from caelab.materials.adapters.linear_elastic import LinearElasticAdapter
    from caelab.materials.contracts import ObservableSpec

    _qt_app()

    # 1. Prep Apply converts non-canonical revision units (GPa, kg/m**3 -> MPa, Mg/mm^3)
    # 2. Provenance source_fingerprint hashes ONLY evaluation revision experiments, not later CSVs
    csv_a = tmp_path / "exp_a.csv"
    csv_b = tmp_path / "exp_b.csv"
    _write_uniaxial_csv(csv_a, E=210_000.0, nu=0.30)
    _write_uniaxial_csv(csv_b, E=205_000.0, nu=0.31)
    srv = _LoopbackPrepServer(tmp_path)
    try:
        study_path = tmp_path / "unit_prov.caemat.json"
        gpa_params = [
            ParameterSpec(id="E", name="E", unit="GPa", lower=0.001, upper=1000.0, default=210.0, transform="log", role="free"),
            ParameterSpec(id="nu", name="nu", unit="", lower=0.001, upper=0.495, default=0.30, transform="linear", role="free"),
            ParameterSpec(id="rho", name="rho", unit="kg/m**3", lower=100.0, upper=25000.0, default=7850.0, transform="log", role="fixed"),
        ]
        with CalibrationStudyService.create(study_path, name="UnitProv", model="A-ELA-ISO-1", adapter="1.0.0") as svc:
            svc.configure(
                parameters=gpa_params,
                comparisons=svc.comparisons(),
                expected_revision=svc.snapshot().document_revision,
            )
            svc.import_experiment(
                csv_a,
                experiment_id="exp_a",
                channels=[
                    ExperimentChannelSpec(
                        observable_id="axial_stress",
                        observable=_obs_stress(),
                        column_name="stress",
                        source_unit="MPa",
                        independent_column="strain",
                        independent_unit="",
                    )
                ],
                unit_specs={"strain": QuantityUnitSpec("", "strain"), "stress": QuantityUnitSpec("MPa", "stress")},
                conditions={},
                split="train",
                replicate_group="g-a",
                expected_revision=svc.snapshot().document_revision,
            )
            svc.configure(
                parameters=svc.parameters(),
                comparisons=[
                    ComparisonSpec(
                        id="cmp_a",
                        experiment_id="exp_a",
                        observable_id="axial_stress",
                        split="train",
                        scale=200.0,
                        weight=1.0,
                        required_for_fit=True,
                        acceptance_limit=1e-2,
                        sample_weights_policy="uniform",
                    )
                ],
                expected_revision=svc.snapshot().document_revision,
            )
            eval_a = svc.evaluate(
                {"E": 210.0, "nu": 0.30, "rho": 7850.0},
                expected_revision=svc.snapshot().document_revision,
            )
            exp_a_sha = svc.experiments()[0].source_ref.sha256

            # Import CSV B AFTER eval_a was produced
            svc.import_experiment(
                csv_b,
                experiment_id="exp_b",
                channels=[
                    ExperimentChannelSpec(
                        observable_id="axial_stress",
                        observable=_obs_stress(),
                        column_name="stress",
                        source_unit="MPa",
                        independent_column="strain",
                        independent_unit="",
                    )
                ],
                unit_specs={"strain": QuantityUnitSpec("", "strain"), "stress": QuantityUnitSpec("MPa", "stress")},
                conditions={},
                split="validation",
                replicate_group="g-b",
                expected_revision=svc.snapshot().document_revision,
            )
            assert len(svc.experiments()) == 2

            prep_res = svc.prepare_apply(
                eval_a.evaluation_id,
                target={"object_id": 1, "kind": "MAT/LAW1", "native_scope": "/MAT/LAW1/1"},
                connection=srv.descriptor_path,
                expected_revision=svc.snapshot().document_revision,
            )
            assert prep_res.plan_id
            sent = [p for m, p in srv.calls if m == "material.prepare_apply"][-1]
            assert sent["parameters"]["E"]["unit"] == "MPa"
            assert sent["parameters"]["E"]["value"] == pytest.approx(210_000.0)
            assert sent["parameters"]["rho"]["unit"] == "Mg/mm^3"
            assert sent["parameters"]["rho"]["value"] == pytest.approx(7.85e-9)
            expected_fp = canonical_sha256([exp_a_sha], exclude_keys=())
            assert sent["source_fingerprint"] == expected_fp
    finally:
        srv.close()

    # 3. External absolute material_study path in project file reopens cleanly via _project_study_reference
    proj_dir = tmp_path / "proj"
    ext_dir = tmp_path / "external_studies"
    proj_dir.mkdir()
    ext_dir.mkdir()
    ext_study = ext_dir / "steel.caemat.json"
    with CalibrationStudyService.create(ext_study, name="ExtSteel", model="A-ELA-ISO-1", adapter="1.0.0") as ext_svc:
        ext_id = ext_svc.study_id
    proj_file = proj_dir / "workbench.caelab.json"
    save_native_project(
        NativeProject(
            name="ExtProj",
            nodes={
                "study": ProgramNode(
                    id="study",
                    kind="research",
                    program_id="caelab_material_study",
                    files={"material_study": FileReference(path=str(ext_study.resolve()), study_id=ext_id)},
                )
            },
            connections=[],
        ),
        proj_file,
    )
    resolved_path, resolved_sid = _project_study_reference(str(proj_file), "study")
    assert resolved_path == ext_study.resolve()
    assert resolved_sid == ext_id

    # 4. Class-based entry point discovery instantiates MaterialAdapter class without TypeError
    monkeypatch.setattr(
        sys.modules["importlib.metadata"],
        "entry_points",
        lambda *, group: [EntryPoint(name="cls_ep", value="caelab.materials.adapters.linear_elastic:LinearElasticAdapter", group=group)],
    )
    reg = AdapterRegistry()
    discovered = reg.discover_entry_points()
    assert any(d.startswith("A-ELA-ISO-1:") for d in discovered)

    # 5a. ExperimentImportDialog prefers strain / shear_strain / gamma over time_s
    tsv_csv = tmp_path / "time_strain_stress.csv"
    tsv_csv.write_text("time_s,strain,stress\n0,0,0\n1,0.001,210\n", encoding="utf-8")
    shear_csv1 = tmp_path / "time_shear_strain.csv"
    shear_csv1.write_text("time_s,shear_strain,shear_stress\n0,0,0\n1,0.001,80\n", encoding="utf-8")
    shear_csv2 = tmp_path / "time_gamma.csv"
    shear_csv2.write_text("time_s,gamma,tau_xy\n0,0,0\n1,0.001,80\n", encoding="utf-8")
    imp_study = tmp_path / "imp.caemat.json"
    with CalibrationStudyService.create(imp_study, name="ImpTest", model="A-ELA-ISO-1", adapter="1.0.0"):
        pass
    imp_win = MaterialStudyWindow(study_path=imp_study)
    try:
        for csv_file, expected_ind in (
            (tsv_csv, "strain"),
            (shear_csv1, "shear_strain"),
            (shear_csv2, "gamma"),
        ):
            imp_dlg = ExperimentImportDialog(csv_file, imp_win)
            assert imp_dlg.ind_col_combo.currentText() == expected_ind
            imp_dlg.close()
    finally:
        imp_win.close()

    # 5b. LinearElasticAdapter.execute rejects shear_convention='unknown' instead of silent engineering shear
    sh_csv = tmp_path / "shear_unknown.csv"
    sh_csv.write_text("strain,tau\n0.0,0.0\n0.001,1.0\n", encoding="utf-8")
    with CalibrationStudyService.create(tmp_path / "sh_unk.caemat.json", name="ShearUnk", model="A-ELA-ISO-1", adapter="1.0.0") as sh_svc:
        sh_svc.import_experiment(
            sh_csv,
            experiment_id="sh1",
            channels=[
                ExperimentChannelSpec(
                    observable_id="shear_stress",
                    observable=ObservableSpec(
                        id="shear_stress",
                        quantity_kind="stress",
                        unit="MPa",
                        measure="cauchy",
                        component_order=("shear_stress",),
                        shear_convention="unknown",
                    ),
                    column_name="tau",
                    source_unit="MPa",
                    independent_column="strain",
                    independent_unit="",
                )
            ],
            unit_specs={"strain": QuantityUnitSpec("", "strain"), "tau": QuantityUnitSpec("MPa", "stress")},
            conditions={},
            split="train",
            replicate_group="g-sh",
            expected_revision=sh_svc.snapshot().document_revision,
        )
        sh_svc.configure(
            parameters=sh_svc.parameters(),
            comparisons=[
                ComparisonSpec(
                    id="cmp_sh",
                    experiment_id="sh1",
                    observable_id="shear_stress",
                    split="train",
                    scale=100.0,
                    weight=1.0,
                    required_for_fit=True,
                    acceptance_limit=1e-2,
                    sample_weights_policy="uniform",
                )
            ],
            expected_revision=sh_svc.snapshot().document_revision,
        )
        rec = sh_svc.evaluate({"E": 2600.0, "nu": 0.3, "rho": 7.85e-9}, expected_revision=sh_svc.snapshot().document_revision)
        assert rec.state == "failed"
        assert rec.observation.get("reason") == "INVALID_CONFIGURATION"
