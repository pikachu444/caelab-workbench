"""Native solver adapters contract and registry.

Each supported solver (CalculiX, Code_Aster, OpenRadioss, LS-DYNA) implements
a SolverAdapter that owns its command construction, input file extension checks,
and native result collection without altering JobManager's process management
or RunStore's state ownership.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
import re
from types import MappingProxyType
from typing import Protocol

from ..connections import ProgramStatus, LaunchRequest

DEFAULT_SOLVER_ID = "calculix"
REACTION_COMPONENTS = ("fx", "fy", "fz")


class SolverAdapter(Protocol):
    solver_id: str
    name: str
    input_extensions: tuple[str, ...]

    def build_run_request(self, status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
        """Create the solver process launch request."""
        ...

    def collect_results(self, workdir: Path, *, check_cancelled: Callable[[], None] | None = None) -> dict:
        """Parse native solver results into exchange files and summary."""
        ...

    def expected_output_names(self) -> tuple[str, ...]:
        """Native result paths in primary-first order, relative to the run."""
        ...


class SolverDefaults:
    """Optional metadata. Existing structural adapters need not subclass this."""

    default_units: Mapping[str, str] = MappingProxyType({})
    reaction_components = REACTION_COMPONENTS
    # Viewer program -> (native format, relative artifact). Exchange files are separate.
    viewer_formats: Mapping[str, tuple[str, str]] = MappingProxyType({})


def model_units(unit_system: str | None) -> dict[str, str]:
    """Labels for explicit StructuralModel declarations, never inferred from a deck."""
    if unit_system == "si":
        return {"length": "m", "force": "N"}
    if unit_system in ("mm", "mm-t-s"):
        return {"length": "mm", "force": "N"}
    return {}


def resolve_units(solver_id: str, units: Mapping[str, str] | None, source: str) -> tuple[dict, str]:
    """A partial declaration also takes precedence over adapter defaults."""
    if not units:
        defaults = getattr(find_solver_adapter(solver_id), "default_units", None)
        if defaults:
            return dict(defaults), f"{solver_id}.default_units"
    return dict(units or {}), source


def result_files(adapter: SolverAdapter | None, result: dict) -> tuple[str, ...]:
    """Include parser-selected names such as a run-specific animation or MED file."""
    primary = result.get("primary_native_output")
    names = [primary] if isinstance(primary, str) else []
    if adapter is not None:
        names.extend(adapter.expected_output_names())
    names.extend(result.get("native_files", ()))
    return tuple(dict.fromkeys(names))


def primary_result_file(solver_id: str, result: dict, outputs: dict) -> str | None:
    """Only recorded outputs qualify. Diagnostics in native_files are not primaries."""
    primary = result.get("primary_native_output")
    if isinstance(primary, str) and outputs.get(primary):
        return primary
    adapter = find_solver_adapter(solver_id)
    if adapter is None:
        return None
    return next((name for name in adapter.expected_output_names() if outputs.get(name)), None)


def evidence_candidates(adapter: SolverAdapter | None, result: dict) -> dict[str, str]:
    """Map raw result filenames to evidence roles, including legacy frd/dat roles."""
    candidates = getattr(adapter, "evidence_candidates", None)
    if candidates:
        return dict(candidates(result))
    return {name: Path(name).suffix[1:].lower() or Path(name).name
            for name in result_files(adapter, result)}


def stage_input(adapter, input_path, workdir, check_cancelled):
    from .input_snapshot import snapshot_single_file

    snapshotter = getattr(adapter, "snapshot_input", None)
    if snapshotter:
        return snapshotter(input_path, workdir, check_cancelled)
    return snapshot_single_file(input_path, workdir, check_cancelled, adapter.expected_output_names())


class CalculiXAdapter(SolverDefaults):
    solver_id = DEFAULT_SOLVER_ID
    name = "CalculiX"
    input_extensions = (".inp",)
    _outputs = ("model.frd", "model.dat")
    viewer_formats = {"prepomax": ("frd", _outputs[0])}
    frame_label = "FRD"

    def snapshot_input(self, input_path, workdir, check_cancelled=lambda: None):
        from ..artifact_refs import canonical_json_bytes
        from .input_snapshot import snapshot_input
        import hashlib
        import os

        snapshot = snapshot_input(input_path, workdir, check_cancelled)
        check_cancelled()
        relative = "input/snapshot.json"
        target = workdir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = canonical_json_bytes(snapshot)
        with target.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        snapshot["input_snapshot"] = {"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}
        return snapshot

    def build_run_request(self, status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
        from ..connections import calculix_run_request
        return calculix_run_request(status, workdir)

    def collect_results(self, workdir: Path, *, check_cancelled: Callable[[], None] | None = None) -> dict:
        from .results import collect_results
        return collect_results(workdir, check_cancelled=check_cancelled)

    def expected_output_names(self) -> tuple[str, ...]:
        return self._outputs

    def preserve_result(self, workdir, snapshot):
        from .input_snapshot import fingerprint

        frd = workdir / self._outputs[0]
        if frd.is_file() and not frd.is_symlink():
            snapshot["preserved_frd"] = fingerprint(frd)

    def preservation_warning(self, snapshot):
        from .evidence import PreservedFRD

        if snapshot.get("preserved_frd") and self._outputs[0] not in snapshot["artifacts"]:
            return PreservedFRD.warning

    def preserved_reference(self, run, path, native_format):
        from .evidence import PreservedFRD

        preserved = run.snapshot.get("preserved_frd")
        if (native_format == "frd" and path == (run.workdir / self._outputs[0]).resolve()
                and run.parse_state == "failed" and run.returncode == 0
                and run.state in ("completed", "cancelled") and isinstance(preserved, dict)
                and all(type(preserved.get(key)) is int for key in ("st_size", "st_mtime_ns"))):
            return PreservedFRD(str(path), (preserved["st_size"], preserved["st_mtime_ns"]),
                                dict(run.units), run.unit_source, run.stale)

    def collect_evidence(self, workdir):
        return self.collect_results(workdir)

    def model_text(self, asset_root, files):
        from .evidence import _model_text
        return _model_text(asset_root, files)

    def collect_includes(self, evidence, asset_root, source, item):
        from .evidence import _collect_inp_includes
        _collect_inp_includes(evidence, asset_root, source, item)

    def evidence_lines(self, evidence, result, encode):
        from ..result_summary import _calculix_evidence_lines
        return _calculix_evidence_lines(evidence, result, encode)


class CodeAsterAdapter(SolverDefaults):
    solver_id = "codeaster"
    name = "Code_Aster"
    input_extensions = (".comm", ".export")

    def build_run_request(self, status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
        from ..connections import codeaster_run_request
        return codeaster_run_request(status, workdir, input_path)

    def collect_results(self, workdir: Path, *, check_cancelled: Callable[[], None] | None = None) -> dict:
        from .code_aster import collect_codeaster_results
        return collect_codeaster_results(workdir, check_cancelled=check_cancelled)

    def expected_output_names(self) -> tuple[str, ...]:
        return ("model.rmed", "model.resu", "model.med")


class OpenRadiossAdapter(SolverDefaults):
    solver_id = "radioss"
    name = "OpenRadioss"
    input_extensions = (".rad",)
    cancellable_artifact_scan = True

    def validate_revision(self, snapshot, registered_revision):
        if snapshot["input_revision"] != registered_revision:
            raise ValueError("등록한 Starter 원본이 변경되었습니다. 입력 파일을 다시 등록한 뒤 실행하세요.")

    def prepare_collection(self, workdir, snapshot, check, installation, run_batch):
        from .operations import artifact_path, sha256_file
        from .radioss import animation_paths

        # Keep a manual retry possible even if conversion times out.
        raw = snapshot.setdefault("artifacts", {})
        for path in animation_paths(workdir):
            check()
            raw[path.name] = sha256_file(artifact_path(workdir, path.name), check)
        return {"converter_installation": installation, "run_batch": run_batch}

    def snapshot_input(self, input_path, workdir, check_cancelled):
        from .input_snapshot import snapshot_radioss_input
        return snapshot_radioss_input(input_path, workdir, check_cancelled)

    def build_run_stages(self, status, workdir, snapshot):
        from ..connections import radioss_run_requests
        prefix = snapshot["run_name"]
        for name in (f"{prefix}_0000.out", f"{prefix}_0001.out", f"{prefix}_0000_0001.rst"):
            path = workdir / name
            if path.exists() or path.is_symlink():
                raise ValueError(f"기존 솔버 출력과 입력이 충돌합니다: {name}")
        return radioss_run_requests(status, workdir, Path(snapshot["execution_input"]))

    def validate_stage(self, stage, workdir, snapshot):
        sequence = "0000" if stage == "starter" else "0001"
        listing = workdir / f"{snapshot['run_name']}_{sequence}.out"
        if not listing.is_file():
            raise ValueError(f"{stage}: 솔버 종료 listing이 없습니다: {listing.name}")
        text = listing.read_text(encoding="utf-8", errors="replace")
        errors = [int(value) for value in re.findall(r"^[ \t]*(\d+)[ \t]+ERROR\(S\)[ \t]*$", text, re.I | re.M)]
        warnings = [int(value) for value in re.findall(r"^[ \t]*(\d+)[ \t]+WARNING\(S\)[ \t]*$", text, re.I | re.M)]
        error_count = errors[-1] if errors else None
        warning_count = warnings[-1] if warnings else None
        normal = re.search(r"^[ \t]*NORMAL TERMINATION[ \t]*$", text, re.I | re.M)
        warning = re.search(r"^[ \t]*TERMINATION WITH WARNING[ \t]*$", text, re.I | re.M)
        fatal = re.search(r"^[ \t]*(?:ERROR TERMINATION|TERMINATION WITH ERROR|ABNORMAL TERMINATION|FATAL ERROR)\b", text, re.I | re.M)
        valid = bool(normal)
        if warning:
            valid = stage == "starter" and error_count == 0 and warning_count is not None and warning_count > 0
        # Keep the existing rejection of positive error counts outside the footer.
        reported_errors = re.search(r"\b[1-9]\d*\s+ERROR\(S\)", text, re.I)
        if fatal or reported_errors or not valid:
            raise ValueError(f"{stage}: 정상 종료를 확인하지 못했습니다. {listing.name}을 확인하세요.")
        if stage == "starter":
            restart = workdir / f"{snapshot['run_name']}_0000_0001.rst"
            if not restart.is_file() or not restart.stat().st_size:
                raise ValueError(f"Starter restart가 없습니다. Engine을 실행하지 않습니다: {restart.name}")
        messages = ([f"Starter 경고 {warning_count}건 ({listing.name}): 모델 검토 필요"]
                    if stage == "starter" and warning_count else [])
        return {"termination": "warning" if warning else "normal", "error_count": error_count,
                "warning_count": warning_count, "listing": listing.name, "messages": messages}

    def artifact_paths(self, workdir, snapshot):
        inputs = {item["execution_path"] for item in snapshot.get("files", [])}
        return [path for path in workdir.rglob("*") if path.is_file()
                and path.relative_to(workdir).as_posix() not in inputs
                and path.relative_to(workdir).parts[0] != ".source"
                and path.name not in {"job.json", ".start-solver"}]

    def build_run_request(self, status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
        from ..connections import radioss_run_request
        return radioss_run_request(status, workdir, input_path)

    def collect_results(self, workdir: Path, *, check_cancelled: Callable[[], None] | None = None,
                        converter_installation=None, run_batch=None) -> dict:
        from .radioss import collect_radioss_results
        return collect_radioss_results(workdir, check_cancelled=check_cancelled,
                                      converter_installation=converter_installation, run_batch=run_batch)

    def expected_output_names(self) -> tuple[str, ...]:
        return ("A001", "model.h3d", "model.out")


class LSDynaAdapter(SolverDefaults):
    solver_id = "lsdyna"
    name = "LS-DYNA"
    input_extensions = (".k", ".key")

    def build_run_request(self, status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
        from ..connections import lsdyna_run_request
        return lsdyna_run_request(status, workdir, input_path)

    def collect_results(self, workdir: Path, *, check_cancelled: Callable[[], None] | None = None) -> dict:
        from .lsdyna import collect_lsdyna_results
        return collect_lsdyna_results(workdir, check_cancelled=check_cancelled)

    def expected_output_names(self) -> tuple[str, ...]:
        return ("d3plot", "glstat", "nodout")


_ADAPTERS: dict[str, SolverAdapter] = {
    DEFAULT_SOLVER_ID: CalculiXAdapter(),
    "codeaster": CodeAsterAdapter(),
    "radioss": OpenRadiossAdapter(),
    "openradioss": OpenRadiossAdapter(),
    "opencourant": OpenRadiossAdapter(),
    "lsdyna": LSDynaAdapter(),
}


def register_solver_adapter(adapter: SolverAdapter) -> None:
    _ADAPTERS[adapter.solver_id] = adapter


def find_solver_adapter(solver_id: str) -> SolverAdapter | None:
    """Saved results and manual files can outlive their adapter registration."""
    return _ADAPTERS.get(solver_id)


def get_solver_adapter(solver_id: str) -> SolverAdapter:
    adapter = find_solver_adapter(solver_id)
    if adapter is None:
        raise ValueError(f"지원되지 않거나 등록되지 않은 솔버입니다: {solver_id}")
    return adapter


def supported_solver_ids() -> tuple[str, ...]:
    return tuple(_ADAPTERS.keys())
