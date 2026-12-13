"""The single command path.

GUI, CLI and MCP front-ends all go through this facade: open/save a
project, validate it, and run it through one converter. Opening a
project has no solver or LLM side effects.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from .jobs import Job, JobManager, LaunchRecord, RunActivity
from .project import NativeProject, FileReference, load_native_project, save_native_project
from .model.schema import StructuralModel
from .model.store import load_project, save_project, run_store_expected
from .solvers import get_converter
from .validate.checker import Issue, validate_model
from .native.run_store import NativeRun, RunStore
from .native.input_snapshot import fingerprint
from .native.operations import INPUT_SNAPSHOT, sha256_file, with_input_snapshot

if TYPE_CHECKING:
    from .model_execution import ModelRunResult


def _source_metadata_changed(item: dict) -> bool:
    if not isinstance(item, Mapping):
        return True
    path = item.get("source_path")
    if not path:
        return False
    current = fingerprint(path)
    if current is None:
        return True
    # WSL remounts can assign a different device number to the same file.
    # Keep full device identity for collection races, but not saved-run freshness.
    saved = item.get("stat")
    if (isinstance(saved, dict) and {"st_size", "st_mtime_ns"} <= saved.keys()
            and any(current[key] != saved[key] for key in
                    ("st_size", "st_mtime_ns", "st_ctime_ns", "st_ino") if key in saved)):
        return True
    # JobManager records upstream document hashes under FileReference.revision.
    digest = (item.get("original_sha256") or item.get("source_sha256")
              or item.get("sha256") or item.get("revision"))
    if not digest:
        return False
    try:
        return sha256_file(Path(path)) != digest
    except OSError:
        return True


class Workbench:
    def __init__(self, registry_path: str | Path | None = None) -> None:
        self.jobs = JobManager()
        self.registry_path = registry_path
        self._run_stores = {}

    # -- project ---------------------------------------------------------
    def open_project(self, folder: str | Path) -> StructuralModel:
        return load_project(folder)

    def native_run_activity(self, run_id: str) -> RunActivity | None:
        return self.jobs.native_run_activity(run_id)

    def native_run_snapshot(self, run_id: str) -> NativeRun | None:
        return self.jobs.native_snapshot(run_id)

    def save_project(self, model: StructuralModel, folder: str | Path, *, expected_revision=None) -> Path:
        return save_project(model, folder, expected_revision=expected_revision)

    def _model_run_store(self, folder: str | Path) -> RunStore:
        folder = Path(folder).resolve()
        expected = run_store_expected(folder)
        root = (folder / 'runs').resolve()
        if root in self._run_stores:
            store = self._run_stores[root]
            store.expected = store.expected or expected
        else:
            store = self._run_stores[root] = RunStore(root, expected=expected)
        if store.expected and not root.is_dir():
            raise ValueError(f'기대 실행 저장소가 없습니다: {root}')
        return store

    def submit_model(self, model: StructuralModel, folder: str | Path,
                     solver_id: str = 'calculix', timeout: float = 3600) -> NativeRun:
        store = self._model_run_store(folder)
        if not store.expected:
            raise ValueError('보조 모델을 영구 프로젝트 폴더에 저장한 뒤 계산하세요.')
        converter = get_converter(solver_id)
        status = next((status for status in self.programs() if status.spec.id == solver_id), None)
        if status is None:
            raise ValueError(f'{solver_id} 솔버 프로그램을 찾을 수 없습니다.')
        return self.jobs.submit_model(store, model, converter, status, timeout)

    def model_runs(self, folder: str | Path, model: StructuralModel | None = None) -> list[NativeRun]:
        from .model_execution import MODEL_NODE_ID, model_revision
        store = self._model_run_store(folder)
        if not store.root.is_dir():
            return []
        store.recover()
        revision = model_revision(model if model is not None else load_project(folder))
        records = []
        for stored in store.runs(MODEL_NODE_ID):
            owned = self.jobs.native_snapshot(stored.id)
            run = owned if owned is not None and owned.workdir == stored.workdir else stored
            prepared = run.snapshot.get('auxiliary_model')
            run.stale = bool(prepared and prepared.get('revision') != revision)
            run.stale_reason = '현재 보조 모델 또는 단위 선언이 이 실행과 다릅니다.' if run.stale else ''
            records.append(run)
        return records

    def _model_run(self, folder: str | Path, run_id: str) -> NativeRun:
        from .model_execution import MODEL_NODE_ID
        store = self._model_run_store(folder)
        if not isinstance(run_id, str) or len(run_id) != 32 or any(c not in '0123456789abcdef' for c in run_id):
            raise ValueError('보조 모델 실행 ID가 잘못되었습니다.')
        directory = store.root / run_id
        if directory.resolve().parent != store.root:
            raise ValueError('보조 모델 실행 경로가 저장소 밖을 가리킵니다.')
        stored = store.read(directory / 'job.json')
        if stored.node_id != MODEL_NODE_ID:
            raise ValueError('다른 입력 종류의 실행입니다.')
        owned = self.jobs.native_snapshot(stored.id)
        return owned if owned is not None and owned.workdir == stored.workdir else stored

    def selected_model_run(self, folder: str | Path) -> NativeRun | None:
        from .model_execution import MODEL_NODE_ID
        store = self._model_run_store(folder)
        run_id = store.selected_id(MODEL_NODE_ID)
        return self._model_run(folder, run_id) if run_id is not None else None

    def select_model_run(self, folder: str | Path, run_id: str) -> NativeRun:
        from .model_execution import MODEL_NODE_ID
        run = self._model_run(folder, run_id)
        self._model_run_store(folder).select(MODEL_NODE_ID, run.id)
        return run

    def model_run_result(self, folder: str | Path, run_id: str) -> ModelRunResult:
        from .model_execution import read_model_result
        return read_model_result(self._model_run(folder, run_id))

    def model_run_is_current(self, folder: str | Path, run_id: str, model: StructuralModel) -> bool:
        from .model_execution import model_revision
        run = self._model_run(folder, run_id)
        metadata = run.snapshot.get('auxiliary_model', {})
        return isinstance(metadata, dict) and metadata.get('revision') == model_revision(model)

    # -- native program/file projects -----------------------------------
    def new_native_project(self, name: str = "새 프로젝트") -> NativeProject:
        return NativeProject(name)

    def open_native_project(self, path: str | Path) -> NativeProject:
        project = load_native_project(path)
        self._run_store(project).recover()
        return project

    def save_native_project(self, project: NativeProject, path: str | Path | None = None, *, expected_revision=None) -> Path:
        if expected_revision is not None:
            return save_native_project(project, path, expected_revision=expected_revision)
        return save_native_project(project, path)

    def add_program_node(self, project: NativeProject, kind: str, program_id: str, position=None):
        if position is None:
            existing_positions = [node.position for node in project.nodes.values() if node.position is not None]
            slot = 0
            while True:
                cand_x = 40.0 + 250.0 * (slot % 3)
                cand_y = 40.0 + 150.0 * (slot // 3)
                collides = any(
                    abs(pos[0] - cand_x) < 210 and abs(pos[1] - cand_y) < 98
                    for pos in existing_positions
                )
                if not collides:
                    position = (cand_x, cand_y)
                    break
                slot += 1
        return project.add_node(kind, program_id, position)

    def set_node_program(self, project: NativeProject, node_id: str, program_id: str) -> None:
        from .connections import PROGRAMS
        node = project.nodes[node_id]
        spec = next((item for item in PROGRAMS if item.id == program_id), None)
        allowed = {"geometry": {"cad"}, "preprocessor": {"preprocessor", "cad"},
                   "mesh": {"mesh"}, "analysis": {"solver"}, "results": {"postprocessor"}}
        if spec is None or (spec.role not in allowed.get(node.kind, set())
                            and not (node.kind == "results" and program_id == "prepomax")):
            raise ValueError("선택한 역할에 맞는 프로그램을 지정하세요.")
        if node.program_id == program_id:
            return
        node.program_id = program_id
        if "document" in node.files:
            node.files["document"].stale = True
        project.invalidate(node_id, "프로그램이 변경되었습니다. 편집 문서와 출력을 확인·등록하세요.", include_self=True)

    def set_node_file(self, project: NativeProject, node_id: str, path: str | Path,
                      role="input", units=None, unit_source="user") -> FileReference:
        return project.set_file(node_id, path, role, units, unit_source)

    def connect_nodes(self, project: NativeProject, source_id: str, target_id: str, source_role="output"):
        return project.connect(source_id, target_id, source_role)

    def disconnect_node_input(self, project: NativeProject, node_id: str) -> None:
        project.disconnect_input(node_id)

    def remove_program_node(self, project: NativeProject, node_id: str):
        if node_id not in project.nodes:
            raise ValueError("제거할 프로그램이 없습니다.")
        if project.path is None:
            return project.remove_node(node_id)
        store = self._run_store(project)
        # The controller holds this lease through result reading, in every window.
        lease = store.lease()
        try:
            if any(run.state in {"queued", "preparing", "running"} or run.parse_state == "reading"
                   for run in store.runs()):
                raise ValueError("계산 또는 결과 판독을 끝낸 뒤 프로그램을 제거하세요.")
            return project.remove_node(node_id)
        finally:
            lease.release()

    def restore_program_node(self, project: NativeProject, node_id: str):
        if node_id not in project.removed_nodes:
            raise ValueError("복원할 프로그램이 없습니다.")
        return project.restore_node(node_id)

    def set_node_file_units(self, project: NativeProject, node_id: str,
                            units: dict[str, str], role="input") -> FileReference:
        return project.set_file_units(node_id, units, role)

    def input_file(self, project: NativeProject, node_id: str) -> FileReference | None:
        return project.input_file(node_id)

    def refresh_native_project(self, project: NativeProject) -> list[str]:
        issues = project.refresh()
        for node in project.nodes.values():
            from .native.adapter import supported_solver_ids
            if (node.kind == "analysis" or node.program_id in supported_solver_ids()) and project.path:
                try:
                    self.selected_native_run(project, node.id)
                except (OSError, ValueError) as error:
                    node.state, node.reason = 'failed', str(error)
                    issues.append(str(error))
        return issues

    def _run_store(self, project: NativeProject) -> RunStore:
        if project.path is None:
            raise ValueError("계산 전에 프로젝트를 저장하세요.")
        root = (project.run_store or project.path.with_suffix(".runs")).resolve()
        if root not in self._run_stores:
            self._run_stores[root] = RunStore(root, expected=project.run_store_expected)
        else:
            self._run_stores[root].expected = project.run_store_expected
        store = self._run_stores[root]
        store.live_stale = lambda record: self._native_stale_reason(
            project, record["node_id"], record["solver_id"], record.get("input_path"),
            record.get("units", {}), record.get("unit_source", ""), record["snapshot"])
        return store

    @staticmethod
    def native_prerequisites(project: NativeProject, node_id: str) -> list[FileReference]:
        """Freeze the upstream files for both direct and applied-design runs."""
        import copy
        reference = project.input_file(node_id)
        prerequisites = []
        pending, seen = [node_id], set()
        while pending:
            current = pending.pop()
            for edge in project.connections:
                if edge.target_id == current and edge.source_id not in seen:
                    seen.add(edge.source_id)
                    source = project.input_file(edge.source_id)
                    if source is not None and source is not reference:
                        prerequisites.append(copy.deepcopy(source))
                    document = project.nodes[edge.source_id].files.get("document")
                    if document is not None and document is not reference:
                        prerequisites.append(copy.deepcopy(document))
                    pending.append(edge.source_id)
        return prerequisites

    def submit_native(self, project: NativeProject, node_id: str, timeout=3600) -> NativeRun:
        import copy
        node = project.nodes[node_id]
        from .native.adapter import supported_solver_ids
        if node.kind != "analysis" and node.program_id not in supported_solver_ids():
            raise ValueError("네이티브 계산은 해석 노드에서 실행하세요.")
        reference = project.input_file(node_id)
        if reference is None:
            raise ValueError(f"선택하거나 연결한 {node.program_id} 입력 파일이 없습니다.")
        status = next((status for status in self.programs() if status.spec.id == node.program_id), None)
        if status is None:
            raise ValueError(f"{node.program_id} 솔버 프로그램을 찾을 수 없습니다.")
        prerequisites = self.native_prerequisites(project, node_id)
        run = self.jobs.submit_native(self._run_store(project), node_id, copy.deepcopy(reference), status, timeout, prerequisites)
        self._apply_run_selection(project, node_id, run)
        return run

    def native_runs(self, project: NativeProject, node_id: str | None = None) -> list[NativeRun]:
        store = self._run_store(project)
        store.recover()
        runs = store.runs(node_id)
        for index, stored in enumerate(runs):
            owned = self.jobs.native_snapshot(stored.id)
            run = owned if owned and owned.workdir == stored.workdir else stored
            try:
                snapshot = with_input_snapshot({"snapshot": run.snapshot}, run.workdir / INPUT_SNAPSHOT)["snapshot"]
                reason = self._native_stale_reason(project, run.node_id, run.solver_id, run.input_path,
                                                   run.units, run.unit_source, snapshot)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                reason = f"실행 입력 스냅샷을 읽을 수 없습니다: {exc}"
            run.stale, run.stale_reason = bool(reason), reason
            runs[index] = run
        return runs

    @staticmethod
    def _native_stale_reason(project, node_id, solver_id, input_path, units, unit_source, snapshot):
        node = project.nodes.get(node_id)
        reference = project.input_file(node_id) if node is not None else None
        if node is not None and solver_id != node.program_id:
            return "현재 선택한 솔버와 이 실행의 솔버가 다릅니다."
        if reference is None or reference.path != input_path:
            return "현재 선택 입력이 이 실행의 입력과 다릅니다."
        if reference.stale:
            return "상위 변경으로 현재 입력 덱이 오래되었습니다."
        if reference.units != units or reference.unit_source != unit_source:
            return "입력 단위 선언/출처가 변경되었습니다."
        try:
            if snapshot.get("applied_design"):
                parents = Workbench.native_prerequisites(project, node_id)
                recorded = {(p["source_path"], p["revision"]) for p in snapshot.get("prerequisites", ())}
                if any(p.stale for p in parents) or recorded != {(p.path, p.revision) for p in parents}:
                    return "상위 파일 변경으로 현재 입력 덱이 오래되었습니다."
            changed = any(_source_metadata_changed(item) for group in ("files", "prerequisites")
                          for item in snapshot.get(group, ()))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            changed = True
        if changed:
            return "실행 원본 또는 INCLUDE 파일이 변경/누락되었습니다."
        return ""

    def _apply_run_selection(self, project, node_id, run):
        node = project.nodes[node_id]
        previous = node.files.get("output")
        outputs = run.snapshot.get("outputs", {})
        from .native.adapter import get_solver_adapter
        try:
            expected = get_solver_adapter(run.solver_id).expected_output_names()
        except ValueError:
            expected = ("model.frd", "model.dat")
        primary = run.result.get("primary_native_output")
        if isinstance(primary, str) and primary in outputs:
            expected = (primary, *expected)
        name = next((name for name in expected if outputs.get(name)), None)
        if run.state == "completed" and run.parse_state in {"readable", "partial"} and name:
            reference = FileReference(str(run.workdir / name), outputs[name], dict(run.units), run.unit_source, run.stale)
            if previous != reference:
                project.invalidate(node_id, "선택 실행 또는 결과 출처가 변경되었습니다.")
                node.files["output"] = reference
        elif previous is not None:
            project.invalidate(node_id, "선택 실행에 사용할 수 있는 최신 결과가 없습니다.")
            node.files.pop("output", None)
        if run.state in {"failed", "cancelled", "interrupted"}:
            node.state, node.reason = "failed", run.error
        elif run.stale:
            node.state, node.reason = "stale", run.stale_reason
        elif run.state == "completed":
            node.state, node.reason = "ready", "솔버 실행이 정상 종료되었습니다."

    def select_native_run(self, project: NativeProject, node_id: str, run_id: str) -> None:
        store = self._run_store(project)
        store.select(node_id, run_id)
        self.selected_native_run(project, node_id)

    def selected_native_run(self, project: NativeProject, node_id: str) -> NativeRun | None:
        run_id = self._run_store(project).selected_id(node_id)
        run = next((run for run in self.native_runs(project, node_id) if run.id == run_id), None)
        if run is not None:
            self._apply_run_selection(project, node_id, run)
        return run

    def cancel_native_run(self, run_id: str) -> bool:
        return self.jobs.cancel_native(run_id)

    def submit_batch(self, project: NativeProject, items: Sequence[Any], **kwargs) -> Any:
        import uuid
        kwargs_clean = dict(kwargs)
        batch_id = kwargs_clean.pop("batch_id", None) or uuid.uuid4().hex
        store = kwargs_clean.pop("store", None) or RunStore(project.run_store / "mdo_runs" / batch_id)
        return self.jobs.submit_batch(store, items, batch_id=batch_id, **kwargs_clean)

    def cancel_batch(self, batch_id: str) -> bool:
        return self.jobs.cancel_batch(batch_id)

    def batch_snapshot(self, batch_id: str) -> Any | None:
        return self.jobs.batch_snapshot(batch_id)

    def close(self) -> bool:
        return self.jobs.close()

    def create_mdo_study(self, study=None, *, project=None, node_id=None):
        from .mdo.service import MDOStudyService
        service = MDOStudyService(self, study, project=project, node_id=node_id)
        if project is not None and node_id is not None:
            stored = project.nodes[node_id].files.get("mdo_study")
            if stored is not None:
                return service.open(stored.path)
            source = project.input_file(node_id)
            if source is not None:
                service.open_input(source.path)
                service.save()
        return service

    def open_mdo_study(self, path, *, read_only=False, project=None, node_id=None):
        from .mdo.service import MDOStudyService
        return MDOStudyService(self, project=project, node_id=node_id).open(path, read_only=read_only)

    def launch_mdo_studio(self, study_file=None, project=None, node_id=None):
        from .connections import mdo_launch_request
        if node_id is not None and (project is None or node_id not in project.nodes):
            raise ValueError("MDO Studio needs an existing project node")
        if project is not None and project.path is None:
            raise ValueError("Save the project before opening its independent Studio")
        if project is not None and node_id is not None:
            source = project.input_file(node_id)
            if source and Path(source.path).suffix.lower() != ".inp":
                raise ValueError("MDO Studio requires an exported CalculiX .inp. Export it in the native preprocessor and choose that input.")
        request = mdo_launch_request(study_file, project.path if project else None, node_id)
        if self.registry_path is not None:
            request.env["CAELAB_INSTALL_REGISTRY"] = str(Path(self.registry_path).resolve())
        return self.jobs.launch(request)

    def resolve_evidence_run(self, project: NativeProject, node_id: str) -> NativeRun | None:
        """Follow the selected node's real incoming path to one selected analysis."""
        seen = set()
        while node_id not in seen:
            seen.add(node_id)
            node = project.nodes[node_id]
            from .native.adapter import supported_solver_ids
            if node.kind == 'analysis' or node.program_id in supported_solver_ids():
                return self.selected_native_run(project, node_id)
            edge = next((edge for edge in project.connections if edge.target_id == node_id), None)
            if edge is None:
                return None
            node_id = edge.source_id
        raise ValueError('실행 근거 연결이 순환합니다.')

    def open_native_results(self, project: NativeProject, node_id: str) -> LaunchRecord:
        from .native.evidence import native_results_file
        from .connections import launch_request

        run = self.resolve_evidence_run(project, node_id)
        if run is None:
            raise ValueError('연결된 해석 노드에서 실행을 선택하세요.')
        target = project.nodes[node_id]
        program_id = target.program_id if target.kind == 'results' else 'paraview'
        document = native_results_file(run, native_format='frd') if program_id == 'prepomax' else native_results_file(run)
        status = next((item for item in self.programs() if item.spec.id == program_id), None)
        if status is None:
            raise ValueError(f'{program_id} 후처리 프로그램을 찾을 수 없습니다.')
        return self.jobs.launch(launch_request(status, document))

    def capture_native_evidence(self, project: NativeProject, node_id: str, asset_root: Path, *, frame_index=None) -> dict:
        from .native.evidence import capture_run_evidence

        run = self.resolve_evidence_run(project, node_id)
        if run is None:
            raise ValueError('연결된 해석 노드에서 실행을 선택하세요.')
        return capture_run_evidence(run, asset_root, frame_index=frame_index)

    def read_native_frame(self, run: NativeRun, frame_index: int):
        from .native.frame_view import read_native_frame
        return read_native_frame(run, frame_index)

    def import_expert_files(self, asset_root: Path, **kwargs) -> dict:
        from .native.evidence import import_file_evidence
        return import_file_evidence(asset_root, **kwargs)

    # Independent expert front ends use this facade, without importing a solver UI.
    def expert_templates(self):
        from .assist.experts import TEMPLATES
        return TEMPLATES

    def expert_provider_status(self, provider_id=None):
        from .assist.experts import get_provider
        provider = get_provider(provider_id)
        available, reason = provider.availability()
        return {'id': provider.id, 'name': provider.name, 'available': available,
                'reason': reason or '설정됨 — 실제 호출은 질문을 보낼 때 확인합니다.'}

    def expert_provider_configuration(self):
        import os
        return {key: os.environ.get('CAELAB_EXPERT_' + suffix, '') for key, suffix in
                [('provider_id', 'PROVIDER'), ('endpoint', 'ENDPOINT'), ('model', 'MODEL'), ('api_key', 'API_KEY')]}

    def configure_expert_provider(self, *, endpoint, model, api_key):
        import os
        for key, value in [('ENDPOINT', endpoint), ('MODEL', model), ('API_KEY', api_key)]:
            os.environ['CAELAB_EXPERT_' + key] = value

    def open_expert_discussion(self, path, *, create=False):
        from .assist.discussions import create_discussion, load_discussion
        return create_discussion(path) if create and not Path(path).exists() else load_discussion(path)

    def save_expert_discussion(self, path, document, *, expected_revision):
        from .assist.discussions import save_discussion
        return save_discussion(path, document, expected_revision=expected_revision)

    def attach_expert_evidence(self, path, evidence, *, expected_revision):
        from .assist.discussions import attach_evidence
        return attach_evidence(path, evidence, expected_revision=expected_revision)

    def ask_expert_discussion(self, path, question, **kwargs):
        from .assist.discussions import ask_discussion
        return ask_discussion(path, question, **kwargs)

    def review_expert_proposal(self, path, proposal_id, **kwargs):
        from .assist.discussions import review_proposal
        return review_proposal(path, proposal_id, **kwargs)

    def review_expert_answer(self, path, source_turn_id, **kwargs):
        from .assist.discussions import request_answer_review
        return request_answer_review(path, source_turn_id, **kwargs)

    def record_expert_review_decision(self, path, review_id, item_id, **kwargs):
        from .assist.review_events import record_review_resolution, user_action
        return record_review_resolution(path, review_id, item_id, actor=user_action(), **kwargs)

    def expert_discussion_issues(self, path, document=None):
        from .assist.discussions import discussion_issues
        return discussion_issues(path, document)

    def expert_evidence_run(self, project, node_id, run_id=None):
        if not run_id:
            return self.resolve_evidence_run(project, node_id)
        ancestors, pending = set(), [node_id]
        while pending:
            current = pending.pop()
            if current in ancestors:
                continue
            ancestors.add(current)
            pending.extend(edge.source_id for edge in project.connections if edge.target_id == current)
        run = next((run for run in self.native_runs(project) if run.id == run_id), None)
        if run is None or run.node_id not in ancestors:
            raise ValueError('전달받은 실행이 연결된 해석 기록에 없습니다.')
        return run

    def capture_expert_run(self, run, asset_root, *, frame_index=None):
        from .native.evidence import capture_run_evidence
        return capture_run_evidence(run, asset_root, frame_index=frame_index)

    def open_native_expert(self, project, node_id):
        import hashlib
        from .connections import expert_launch_request
        if project.path is None or node_id not in project.nodes or project.nodes[node_id].kind != 'expert':
            raise ValueError('프로젝트를 저장하고 전문가 상자를 선택하세요.')
        run = self.resolve_evidence_run(project, node_id)
        folder = hashlib.sha256(node_id.encode('utf-8')).hexdigest()
        path = self._run_store(project).root / 'discussions' / folder / 'discussion.json'
        request = expert_launch_request(path, project.path, node_id, run.id if run else None)
        if self.registry_path is not None:
            request.env['CAELAB_INSTALL_REGISTRY'] = str(Path(self.registry_path).expanduser().resolve())
        return self.jobs.launch(request)

    def mark_node_failed(self, project: NativeProject, node_id: str, reason: str) -> None:
        node = project.nodes[node_id]
        node.state, node.reason = "failed", reason
        project.invalidate(node_id, reason)

    def open_program(self, project: NativeProject, node_id: str, *, use_input: bool = False) -> LaunchRecord:
        from .connections import launch_request

        node = project.nodes[node_id]
        project.refresh()
        try:
            reference = (None if use_input else node.files.get("document")) or project.input_file(node_id)
            if reference is None or reference.status == "missing":
                raise ValueError("선택하거나 연결한 입력 파일이 없습니다. 파일 경로를 확인하세요.")
            status = next((status for status in self.programs() if status.spec.id == node.program_id), None)
            if status is None:
                raise ValueError(f"{node.program_id} 독립 프로그램 연결은 구현되지 않았습니다.")
            request = launch_request(status, reference.path)
        except ValueError as exc:
            self.mark_node_failed(project, node_id, str(exc))
            raise
        record = self.jobs.launch(request)
        if record.state == "failed":
            self.mark_node_failed(project, node_id, record.error)
        elif node.state in {"changed", "stale", "missing"}:
            node.reason += " 프로그램 열기 요청을 전달했습니다. 변경/오래된 출처 상태는 유지합니다."
        else:
            node.state, node.reason = "opened", "프로그램 열기 요청을 전달했습니다. 계산 완료를 뜻하지 않습니다."
        return record

    def open_native_analysis(self, project: NativeProject, node_id: str) -> LaunchRecord:
        from .connections import analysis_launch_request

        if node_id not in project.nodes:
            raise ValueError("입력 확인 창을 열 노드가 없습니다.")
        if project.path is None:
            raise ValueError("입력 확인 창을 열기 전에 프로젝트를 저장하세요.")
        request = analysis_launch_request(project.path, node_id)
        if self.registry_path is not None:
            request.env["CAELAB_INSTALL_REGISTRY"] = str(Path(self.registry_path).expanduser().resolve())
        record = self.jobs.launch(request)
        if record.state == "failed":
            self.mark_node_failed(project, node_id, record.error)
        return record

    # -- checking ---------------------------------------------------------
    def programs(self):
        """Availability of the connected external programs."""
        from .connections import program_statuses

        return program_statuses(self.registry_path)

    def check(self, model: StructuralModel, solver_id: str = "calculix") -> list[Issue]:
        issues = validate_model(model)
        issues.extend(get_converter(solver_id).validate(model))
        return issues

    # -- running ------------------------------------------------------------
    def run(
        self,
        model: StructuralModel,
        solver_id: str,
        workdir: str | Path,
    ) -> Job:
        converter = get_converter(solver_id)
        return self.jobs.submit(converter, model, workdir)
