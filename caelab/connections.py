"""Connections to external programs — the workbench's main line.

The workbench does not reimplement preprocessors or postprocessors.
FreeCAD is the default CAD connection; additional CAD programs keep their
own native documents. Solver-specific preprocessors own the FE model
(PrePoMax for CalculiX, Salome-Meca for Code_Aster). Gmsh is a mesher,
not a complete OpenRadioss preprocessor. This registry describes programs:
how to find them on the machine, whether they are available, and how
to launch them with a file. The built-in solver converters in
`caelab/solvers` are auxiliary — for paths with no native
preprocessor — not the main road.
"""

from __future__ import annotations

import json
import lzma
import os
import sys
from pathlib import Path
from .process_entry import desktop_environment, external_environment, module_command
import shutil
import zipfile
import zlib
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ProgramSpec:
    id: str
    name: str
    role: str  # "cad" | "preprocessor" | "solver" | "postprocessor" | "mesh"
    env_var: str
    executables: tuple[str, ...]
    notes: str = ""
    platforms: tuple[str, ...] = ()
    # Hosts where the program is offered for new choices. None offers it
    # everywhere; () never offers it. Saved projects that already use the
    # program still open and keep it (WB-13).
    listed: tuple[str, ...] | None = None

    def offered(self, host: str | None = None) -> bool:
        if self.listed is None:
            return True
        return (host or host_platform()) in self.listed


PROGRAMS: tuple[ProgramSpec, ...] = (
    ProgramSpec(
        "freecad", "FreeCAD", "cad", "CAELAB_FREECAD",
        ("freecad", "FreeCAD"),
        "CAD 원본(.FCStd)을 편집하고 STEP 형상을 전달합니다. 기존 FEM 경로도 열 수 있습니다.",
    ),
    ProgramSpec(
        "solidcraft", "SolidCraft", "cad", "CAELAB_SOLIDCRAFT",
        ("solidcraft", "SolidCraft"),
        "SolidCraft 원본(.sc/.solidcraft)을 엽니다. STEP 내보내기와 다음 단계의 출력 등록은 별도 작업입니다.",
    ),
    ProgramSpec(
        "cadcraft", "CADCraft", "cad", "CAELAB_CADCRAFT",
        ("cadcraft", "CADCraft"),
        "CADCraft 도면(.dxf/.dwg/.dwt)을 엽니다. DXF/SVG 교환은 명시적으로 수행하며 STEP 생성으로 취급하지 않습니다.",
    ),
    ProgramSpec(
        "prepomax", "PrePoMax", "preprocessor", "CAELAB_PREPOMAX",
        ("PrePoMax.exe", "PrePoMax"),
        "CalculiX 전후처리. STEP를 가져와 메시·재료·접촉·단계를 작성하고 PMX와 INP를 저장합니다.",
        ("windows",),
    ),
    ProgramSpec(
        "caelab_prep", "CAELab Prep", "preprocessor", "CAELAB_PREP",
        ("caelab-prep",),
        "RAD 입력과 RAD 작업 문서(.caeprep)를 독립 GUI에서 엽니다. "
        "caelab-mesher 연동 범용 CAD 메싱과 CalculiX 메시 포함 내보내기를 지원합니다. "
        "작업 문서 저장·RAD 내보내기·솔버 실행은 별도 작업입니다.",
    ),
    ProgramSpec(
        "salome", "Salome", "preprocessor", "CAELAB_SALOME",
        ("salome", "run_salome"),
        "Code_Aster의 표준 전처리기. MED 형식으로 내보낸다. 열기 연결이 구현되지 않아 목록에 표시하지 않는다.",
        listed=(),
    ),
    ProgramSpec(
        "gmsh", "Gmsh", "mesh", "CAELAB_GMSH",
        ("gmsh",),
        "형상·메시 도구. 메시 내보내기만으로 재료·접촉·단계가 있는 완전한 솔버 입력을 만들지는 않습니다.",
    ),
    ProgramSpec(
        "calculix", "CalculiX", "solver", "CAELAB_CCX",
        ("ccx",),
        "구조 솔버. PrePoMax·기존 FreeCAD FEM 등에서 작성한 원본 INP를 그대로 실행합니다.",
    ),
    ProgramSpec(
        "codeaster", "Code_Aster", "solver", "CAELAB_CODEASTER",
        ("run_aster", "codeaster"),
        "구조 솔버. Salome-Meca 배포에 포함되며, 입력은 MED 메시와 .comm 명령 파일이다. "
        "Windows 실행 연결은 구현되지 않아 Linux에서만 목록에 표시한다.",
        listed=("linux",),
    ),
    ProgramSpec(
        "opencourant", "OpenCourant", "solver", "CAELAB_OPENCOURANT",
        ("starter_win64.exe", "starter_linux64_gf"),
        "명시적 동해석 솔버 (OpenRadioss의 후계). Radioss 블록 형식과 LS-DYNA 키워드 입력을 읽는다.",
    ),
    ProgramSpec(
        "fenicsx", "FEniCSx", "solver", "CAELAB_FENICSX_PYTHON",
        (),
        "PDE 라인 실행 환경. dolfinx가 든 파이썬을 환경변수로 지정한다. "
        "PDE는 공통 모델 스키마에 넣지 않고 자체 형식을 유지한다 (DESIGN §3.3). "
        "프로젝트 해석 상자에서 실행할 수 없어 목록에 표시하지 않으며 caelab.pde API로 사용한다.",
        listed=(),
    ),
    ProgramSpec(
        "paraview", "ParaView", "postprocessor", "CAELAB_PARAVIEW",
        ("paraview",),
        "결과 후처리의 본선 프로그램.",
    ),
    ProgramSpec(
        "opencourant_rp", "OpenCourantRP", "postprocessor", "CAELAB_OPENCOURANT_RP",
        ("OpenCourantRP.exe", "opencourantrp.exe", "OpenCourantRP", "opencourantrp"),
        "OpenCourantRP 외부 후처리 연동 슬롯 (선택 프로그램).",
    ),
)


@dataclass
class ProgramStatus:
    spec: ProgramSpec
    path: str | None = None
    reason: str = ""
    source: str = ""
    runtime_env: dict[str, str] = field(default_factory=dict)
    host_os: str = ""
    execution_environment: str = "native"

    @property
    def available(self) -> bool:
        return self.path is not None and not self.reason


@dataclass(frozen=True)
class LaunchRequest:
    argv: list[str]
    cwd: Path
    env: dict[str, str]
    program_id: str = ""


def host_platform() -> str:
    return "windows" if sys.platform == "win32" else "linux" if sys.platform.startswith("linux") else sys.platform


def _registry(path=None):
    configured = path or os.environ.get("CAELAB_INSTALL_REGISTRY")
    if not configured:
        return {}, ""
    try:
        data = json.loads(Path(configured).expanduser().read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not isinstance(data.get(key, {}), dict) for key in ("env", "runtime_env", "programs")):
            raise ValueError("env/runtime_env/programs 사전이 필요합니다.")
        data["_directory"] = Path(configured).expanduser().resolve().parent
        return data, ""
    except (OSError, ValueError) as exc:
        return {}, f"설치 레지스트리를 읽을 수 없습니다: {exc}"


def _registered_path(value: str, registry: dict) -> Path:
    if not value.strip():
        raise ValueError("설치 레지스트리에 빈 상대경로 항목이 있습니다.")
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    root = registry.get("root")
    if not isinstance(root, str) or not root.strip():
        raise ValueError(f"설치 root가 없어 레지스트리 상대경로를 해석할 수 없습니다: {value}")
    root_path = Path(root).expanduser()
    if root_path.is_absolute():
        return root_path / path
    # Installer stores root/executable, not an executable relative to registry.
    # Replace that recorded root prefix with the registry's actual directory.
    prefix = root_path.parts
    if path.parts[:len(prefix)] != prefix:
        raise ValueError(f"설치 root 접두부와 맞지 않는 레지스트리 상대경로입니다: {value}")
    return Path(registry["_directory"]).joinpath(*path.parts[len(prefix):])


def configured_program_paths(path: Path) -> dict[str, str]:
    registry, error = _registry(path) if path.exists() else ({}, "")
    if error:
        raise ValueError(error)
    configured = {}
    for spec in PROGRAMS:
        entry = registry.get("programs", {}).get(spec.id, {})
        value = registry.get("env", {}).get(spec.env_var, entry.get("path") if isinstance(entry, dict) else None)
        if isinstance(value, str):
            configured[spec.id] = value
    return configured


def save_program_paths(path: Path, changes: dict[str, str]) -> None:
    """Update the edited paths while retaining installer and runtime settings."""
    from .native.run_store import atomic_json

    registry, error = _registry(path) if path.exists() else ({}, "")
    if error:
        raise ValueError(error)
    registry.pop("_directory", None)
    registry.setdefault("root", ".")
    env = registry.setdefault("env", {})
    programs = registry.setdefault("programs", {})
    registry.setdefault("runtime_env", {})
    for spec in PROGRAMS:
        if spec.id not in changes:
            continue
        value = changes[spec.id].strip()
        previous = programs.get(spec.id, {})
        entry = dict(previous) if isinstance(previous, dict) else {}
        if value:
            executable = Path(value).expanduser()
            if not executable.is_absolute():
                executable = path.parent / executable
            env[spec.env_var] = entry["path"] = str(executable.absolute())
        else:
            env.pop(spec.env_var, None)
            entry.pop("path", None)
        if entry:
            programs[spec.id] = entry
        else:
            programs.pop(spec.id, None)
    atomic_json(path, registry)


_RUNTIME_PATH_LISTS = {"PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONPATH", "QT_PLUGIN_PATH"}
_RUNTIME_PATHS = {"OPENRADIOSS_PATH", "OPENCOURANT_PATH", "RAD_CFG_PATH", "RAD_H3D_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"}


def _radioss_installation(path: Path, host: str):
    """Accept the installer home contract or an explicitly selected Starter."""
    if path.is_dir():
        home = path
        suffix = "win64.exe" if host == "windows" else "linux64_gf"
        starter, engine = home / "exec" / f"starter_{suffix}", home / "exec" / f"engine_{suffix}"
    else:
        starter = path
        if not starter.name.startswith("starter_"):
            raise ValueError("OpenCourant home 또는 starter_* 실행 파일을 지정하세요.")
        engine = starter.with_name("engine_" + starter.name[len("starter_"):])
        home = starter.parent.parent
    for executable in (starter, engine):
        reason = _executable_reason(executable, host)
        if reason:
            raise ValueError(reason)
    runtime = {"OPENCOURANT_PATH": str(home), "OPENRADIOSS_PATH": str(home),
               "RAD_CFG_PATH": str(home / "hm_cfg_files"), "OMP_NUM_THREADS": "1", "OMP_STACKSIZE": "400m"}
    if host == "linux":
        runtime["RAD_H3D_PATH"] = str(home / "extlib/h3d/lib/linux64")
        runtime["LD_LIBRARY_PATH"] = os.pathsep.join((str(home / "extlib/hm_reader/linux64"), runtime["RAD_H3D_PATH"], os.environ.get("LD_LIBRARY_PATH", ""))).rstrip(os.pathsep)
    elif host == "windows":
        runtime["RAD_H3D_PATH"] = str(home / "extlib/h3d/lib/win64")
        runtime["KMP_STACKSIZE"] = "400m"
        runtime["PATH"] = os.pathsep.join(str(home / directory) for directory in
                                        ("extlib/intelOneAPI_runtime/win64", "extlib/hm_reader/win64", "extlib/h3d/lib/win64"))
    return starter, engine, runtime


def _runtime_environment(runtime: dict, registry: dict) -> dict[str, str]:
    resolved = {}
    for key, value in runtime.items():
        # A host override is authoritative, including an explicitly empty value.
        if key in os.environ or not value:
            resolved[key] = value
        elif key in _RUNTIME_PATH_LISTS:
            resolved[key] = os.pathsep.join(str(_registered_path(part, registry)) for part in value.split(os.pathsep))
        elif key in _RUNTIME_PATHS:
            resolved[key] = str(_registered_path(value, registry))
        else:
            resolved[key] = value
    return resolved


def _executable_reason(path: Path, host: str) -> str:
    if not path.is_file():
        return f"실행 파일이 없거나 일반 파일이 아닙니다: {path}"
    if host == "windows":
        if path.suffix.lower() not in {".exe", ".com"}:
            return f"Windows 네이티브 실행 파일이 아닙니다. WSL/스크립트 연결은 미구현입니다: {path}"
    elif not os.access(path, os.X_OK):
        return f"실행 권한이 없습니다: {path}"
    return ""


_DEFAULT_MANIFEST_PATH = Path(__file__).parent / "solvers" / "installer" / "manifest.json"


def _installer_manifest(manifest_path: Path | None = None) -> tuple[dict | None, str]:
    """Read solver installer manifest safely without crashing on missing/corrupt files."""
    if manifest_path is None:
        manifest_path = _DEFAULT_MANIFEST_PATH
    try:
        if not manifest_path.is_file():
            return None, f"설치 매니페스트가 없거나 일반 파일이 아닙니다: {manifest_path}"
        content = manifest_path.read_text(encoding="utf-8")
        manifest = json.loads(content)
    except FileNotFoundError:
        return None, f"설치 매니페스트가 없거나 일반 파일이 아닙니다: {manifest_path}"
    except OSError as exc:
        return None, f"설치 매니페스트를 읽지 못했습니다: {exc}"
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, f"설치 매니페스트 형식이 잘못되었습니다: {exc}"
    if not isinstance(manifest, dict) or not isinstance(manifest.get("programs"), list):
        return None, "설치 매니페스트의 필수 구조(programs 목록)가 올바르지 않습니다."
    for item in manifest["programs"]:
        if not isinstance(item, dict):
            return None, "설치 매니페스트의 프로그램 항목 형식이 올바르지 않습니다 (dict 필요)."
        pid = item.get("id")
        if not isinstance(pid, str) or not pid.strip():
            return None, "설치 매니페스트의 프로그램 ID가 누락되었거나 올바르지 않습니다."
        platforms = item.get("platforms")
        if platforms is not None and not isinstance(platforms, dict):
            return None, f"프로그램 '{pid}'의 platforms 정의 형식이 올바르지 않습니다."
    return manifest, ""


def _prepomax_solver(registry: dict, manifest_result) -> str | None:
    """Use only the solver shipped inside an explicitly selected Windows PrePoMax."""
    pre = next(p for p in PROGRAMS if p.id == "prepomax")
    raw = os.environ.get(pre.env_var)
    if raw is not None and not Path(raw).is_absolute():
        return None
    status = _status(pre, registry, "", "windows", manifest_result)
    if not status.available or status.source not in {"environment", "registry"}:
        return None
    exe = Path(status.path)
    if exe.name.lower() != "prepomax.exe" or status.execution_environment != "native":
        return None
    solver = exe.parent / "Solver" / "ccx_dynamic.exe"
    try:
        root = exe.parent.resolve(strict=True)
        if (exe.resolve(strict=True) != root / exe.name
                or solver.resolve(strict=True) != root / "Solver" / solver.name
                or not solver.is_file()):
            return None
    except (OSError, RuntimeError):
        return None
    return str(solver)


def _status(spec: ProgramSpec, registry: dict, registry_error: str, host: str,
            manifest_result: tuple[dict | None, str] | None = None) -> ProgramStatus:
    status = ProgramStatus(spec, host_os=host)
    if spec.platforms and host not in spec.platforms:
        status.reason = f"{spec.name}의 지원 실행 환경은 {', '.join(spec.platforms)}입니다. {host} 연결은 검증되지 않았습니다."
        return status
    if manifest_result is None:
        manifest_result = _installer_manifest()
    manifest, manifest_error = manifest_result
    if manifest_error:
        status.reason = manifest_error
        return status
    programs_list = manifest.get("programs", [])
    entry = next((program for program in programs_list if isinstance(program, dict) and program.get("id") == spec.id), None)
    if entry is not None:
        platforms = entry.get("platforms")
        if not isinstance(platforms, dict):
            status.reason = "설치 매니페스트의 플랫폼 정의가 올바르지 않습니다."
            return status
        platform = platforms.get(host)
        if platform is None:
            status.reason = f"{host} 실행 환경은 지원하지 않습니다."
            return status
        if not isinstance(platform, dict):
            status.reason = f"{host} 플랫폼 설정 형식이 올바르지 않습니다."
            return status
        raw_env = platform.get("execution_environment", "unresolved")
        if not isinstance(raw_env, str):
            status.reason = f"실행 환경 설정 형식이 올바르지 않습니다 ({host})."
            return status
        status.execution_environment = raw_env
        if status.execution_environment not in {"native", "apptainer"}:
            status.reason = f"{status.execution_environment} 실행 연결은 구현되지 않았습니다 ({host})."
            return status
        if status.execution_environment == "apptainer" and shutil.which("apptainer") is None:
            status.reason = "Apptainer 실행 환경을 찾지 못했습니다."
            return status
    explicit = os.environ.get(spec.env_var)
    if explicit is not None:
        candidate, status.source = explicit, "environment"
    elif registry_error:
        status.reason = registry_error
        return status
    elif spec.env_var in registry.get("env", {}):
        candidate, status.source = registry["env"][spec.env_var], "registry"
    else:
        registered = registry.get("programs", {}).get(spec.id, {})
        candidate = registered.get("path") if isinstance(registered, dict) else None
        status.source = "registry" if candidate else "PATH"
        if not candidate:
            candidate = next((value for name in spec.executables if (value := shutil.which(name))), None)
            if (not candidate and spec.id == "calculix" and host == "windows"
                    and status.execution_environment == "native" and isinstance(registered, dict)
                    and "path" not in registered):
                candidate = _prepomax_solver(registry, manifest_result)
                if candidate:
                    status.source = "prepomax"
    if not isinstance(candidate, str) or not candidate.strip():
        status.reason = f"{spec.name} 실행 파일을 찾지 못했습니다 ({status.source})."
        return status
    try:
        candidate_path = _registered_path(candidate, registry) if status.source == "registry" else Path(candidate).expanduser()
    except ValueError as exc:
        status.reason = str(exc)
        return status
    # Keep the invoked path: resolving a venv interpreter symlink loses its environment.
    path = Path(os.path.abspath(candidate_path))
    native_runtime = {}
    if spec.id in {"opencourant", "openradioss", "radioss"}:
        try:
            path, _, native_runtime = _radioss_installation(path, host)
        except ValueError as exc:
            status.reason = str(exc)
            return status
    status.path = str(path)
    status.reason = _executable_reason(path, host)
    if spec.id == "freecad" and path.stem.lower() == "freecadcmd":
        status.reason = "FreeCAD GUI에는 freecadcmd를 사용할 수 없습니다. GUI 실행 파일을 지정하세요."
    if spec.id == "paraview" and path.stem.lower() in {"pvpython", "pvbatch"}:
        status.reason = "ParaView GUI에는 pvpython/pvbatch를 사용할 수 없습니다. paraview 실행 파일을 지정하세요."
    runtime = registry.get("runtime_env", {}).get(spec.id, {})
    if not isinstance(runtime, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in runtime.items()):
        status.reason = "설치 레지스트리의 runtime_env 형식이 잘못되었습니다."
    else:
        try:
            status.runtime_env = {**native_runtime, **_runtime_environment(runtime, registry)}
        except ValueError as exc:
            status.reason = str(exc)
    registered = registry.get("programs", {}).get(spec.id, {})
    if isinstance(registered, dict) and registered.get("host_os", host) != host:
        status.reason = f"다른 호스트의 설치 레지스트리입니다: {registered.get('host_os')} → {host}"
    return status


def program_statuses(registry_path=None, manifest_path=None) -> list[ProgramStatus]:
    registry, error = _registry(registry_path)
    host = host_platform()
    manifest_result = _installer_manifest(manifest_path)
    return [_status(spec, registry, error, host, manifest_result) for spec in PROGRAMS]


def find_program(spec: ProgramSpec, registry_path=None, manifest_path=None) -> str | None:
    registry, error = _registry(registry_path)
    manifest_result = _installer_manifest(manifest_path)
    status = _status(spec, registry, error, host_platform(), manifest_result)
    return status.path if status.available else None


def _check_prep_document_kind(document: Path) -> None:
    """Identify the native Prep codec without owning its payload/version reader."""
    limit = 1024 * 1024
    try:
        with zipfile.ZipFile(document) as archive:
            if archive.getinfo("manifest.json").file_size > limit:
                raise ValueError("prep_manifest_too_large")
            with archive.open("manifest.json") as stream:
                payload = stream.read(limit + 1)
            if len(payload) > limit:
                raise ValueError("prep_manifest_too_large")
            manifest = json.loads(payload)
    except (OSError, zipfile.BadZipFile, KeyError, ValueError, RuntimeError, NotImplementedError,
            zlib.error, lzma.LZMAError, EOFError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "prep_manifest_too_large":
            raise ValueError("CAELab Prep 작업 문서의 manifest가 연결 확인 한도(1 MiB)를 초과했습니다.") from exc
        raise ValueError("CAELab Prep 작업 문서의 manifest를 읽을 수 없습니다. 올바른 RAD 작업 문서를 선택하세요.") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != "caelab-prep-project":
        raise ValueError("CAELab Prep의 RAD 작업 문서(.caeprep)를 선택하세요. 중립 재료·곡선 문서는 이 연결에서 열지 않습니다.")


def launch_request(status: ProgramStatus, file: str | Path) -> LaunchRequest:
    """Known native GUI file-open forms; does not submit solver jobs."""
    if not status.available:
        raise ValueError(status.reason or f"{status.spec.name} 실행 파일이 없습니다.")
    if status.spec.role == "solver":
        raise ValueError("솔버 실행은 P4 네이티브 실행 연결에서 제공합니다. GUI 열기로 실행하지 않습니다.")
    reason = _executable_reason(Path(status.path), host_platform())
    if reason:
        raise ValueError(reason)
    document = Path(file).expanduser().resolve()
    if not document.is_file():
        raise ValueError(f"입력 파일이 없습니다: {document}")
    if status.spec.id == "freecad":
        if document.suffix.lower() != ".fcstd":
            raise ValueError("FreeCAD 문서(.FCStd)를 선택하세요.")
        argv = [status.path, str(document)]
    elif status.spec.id == "solidcraft":
        if document.suffix.lower() not in {".sc", ".solidcraft"}:
            raise ValueError("SolidCraft 작업 문서(.sc/.solidcraft)를 선택하세요. STEP 내보내기는 별도 작업입니다.")
        argv = [status.path, str(document)]
    elif status.spec.id == "cadcraft":
        if document.suffix.lower() not in {".dxf", ".dwg", ".dwt"}:
            raise ValueError("CADCraft 도면(.dxf/.dwg/.dwt)을 선택하세요. STEP 솔리드 연결은 제공하지 않습니다.")
        argv = [status.path, str(document)]
    elif status.spec.id == "prepomax":
        if document.suffix.lower() not in {".pmx", ".step", ".stp", ".brep", ".igs", ".iges", ".inp", ".frd", ".unv", ".vol", ".stl"}:
            raise ValueError("PrePoMax 문서(.pmx) 또는 가져올 형상·메시·INP를 선택하세요.")
        # PrePoMax 2.6 manual: --file/-f opens PMX or imports geometry/decks.
        # -o controls overwrite after regeneration; it does NOT mean 'open'.
        argv = [status.path, "-f", str(document)]
    elif status.spec.id == "caelab_prep":
        if document.suffix.lower() not in {".rad", ".caeprep"}:
            raise ValueError("CAELab Prep RAD 입력(.rad) 또는 RAD 작업 문서(.caeprep)를 선택하세요.")
        if document.suffix.lower() == ".caeprep":
            _check_prep_document_kind(document)
        argv = [status.path, "gui", str(document)]
    elif status.spec.id == "gmsh":
        argv = [status.path, str(document)]
    elif status.spec.id == "paraview":
        # ParaView Users Guide, commandLineArguments: --data loads data only.
        argv = [status.path, "--data=" + str(document)]
    else:
        raise ValueError(f"{status.spec.name}의 네이티브 파일 열기 인자는 아직 구현되지 않았습니다.")
    # Explicit host environment wins over registered runtime defaults.
    environment = {**status.runtime_env, **external_environment()}
    return LaunchRequest(argv, document.parent, environment, status.spec.id)


def mdo_launch_request(study_file=None, project_file=None, node_id=None) -> LaunchRequest:
    """Open the independent Studio with explicit file and project references."""
    if bool(project_file) != bool(node_id):
        raise ValueError("MDO 프로젝트와 노드 참조를 함께 지정하세요.")
    argv = module_command("apps.workbench_qt.mdo_studio")
    for flag, value in (("--study", study_file), ("--project", project_file)):
        if value is not None:
            path = Path(value).expanduser().resolve()
            if not path.is_file():
                raise ValueError(f"MDO에 전달할 파일이 없습니다: {path}")
            argv.extend([flag, str(path)])
    if node_id is not None:
        argv.extend(["--node", node_id])
    return LaunchRequest(argv, Path(__file__).resolve().parent.parent,
                         desktop_environment(), "mdo_studio")


def analysis_launch_request(project_file: str | Path, node_id: str) -> LaunchRequest:
    project_file = Path(project_file).resolve()
    if not project_file.is_file():
        raise ValueError("입력 확인 창을 열기 전에 프로젝트를 저장하세요.")
    return LaunchRequest(
        module_command("apps.workbench_qt.native_analysis", str(project_file), "--node", node_id),
        Path(__file__).resolve().parent.parent, desktop_environment(), "native_analysis",
    )


def calculix_run_request(status: ProgramStatus, workdir: Path) -> LaunchRequest:
    """Native CCX execution; the input is already snapshotted as model.inp."""
    if status.spec.id != "calculix" or not status.available:
        raise ValueError(status.reason or "CalculiX 실행 파일이 없습니다.")
    reason = _executable_reason(Path(status.path), host_platform())
    if reason:
        raise ValueError(reason)
    return LaunchRequest([status.path, "-i", "model"], Path(workdir),
                         {**status.runtime_env, **external_environment()}, "calculix")


def codeaster_run_request(status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
    if status.spec.id != "codeaster" or not status.available:
        raise ValueError(status.reason or "Code_Aster 실행 파일이 없습니다.")
    reason = _executable_reason(Path(status.path), host_platform())
    if reason:
        raise ValueError(reason)
    target = Path(workdir) / Path(input_path).name
    return LaunchRequest([status.path, str(target)], Path(workdir),
                         {**status.runtime_env, **external_environment()}, "codeaster")


def radioss_run_request(status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
    if status.spec.id not in {"radioss", "openradioss", "opencourant"} or not status.available:
        raise ValueError(status.reason or "OpenRadioss 실행 파일이 없습니다.")
    reason = _executable_reason(Path(status.path), host_platform())
    if reason:
        raise ValueError(reason)
    target = Path(workdir) / Path(input_path).name
    return LaunchRequest([status.path, "-i", str(target)], Path(workdir),
                         {**status.runtime_env, **external_environment()}, status.spec.id)


def radioss_run_requests(status: ProgramStatus, workdir: Path, input_path: Path) -> list[tuple[str, LaunchRequest]]:
    """Serial run-1 profile: the JobManager owns sequencing and process cleanup."""
    if status.spec.id not in {"radioss", "openradioss", "opencourant"} or not status.available:
        raise ValueError(status.reason or "OpenCourant 실행 환경이 없습니다.")
    host = host_platform()
    starter, engine, runtime = _radioss_installation(Path(status.path), host)
    env = {**runtime, **status.runtime_env, **external_environment()}
    # Runtime paths already incorporate the caller's library search path; do not
    # accidentally replace the required reader/H3D libraries with that suffix.
    if host in {"linux", "windows"}:
        search_path = "PATH" if host == "windows" else "LD_LIBRARY_PATH"
        libraries = runtime[search_path].split(os.pathsep) + env.get(search_path, "").split(os.pathsep)
        env[search_path] = os.pathsep.join(dict.fromkeys(part for part in libraries if part))
    target = Path(input_path).name
    if not target.lower().endswith("_0000.rad"):
        raise ValueError("Starter 입력은 *_0000.rad여야 합니다.")
    engine_input = target[:-9] + "_0001.rad"
    return [("starter", LaunchRequest([str(starter), "-i", target, "-np", "1"], Path(workdir), env, status.spec.id)),
            ("engine", LaunchRequest([str(engine), "-i", engine_input], Path(workdir), env, status.spec.id))]


def lsdyna_run_request(status: ProgramStatus, workdir: Path, input_path: Path) -> LaunchRequest:
    if status.spec.id != "lsdyna" or not status.available:
        raise ValueError(status.reason or "LS-DYNA 실행 파일이 없습니다.")
    reason = _executable_reason(Path(status.path), host_platform())
    if reason:
        raise ValueError(reason)
    target = Path(workdir) / Path(input_path).name
    return LaunchRequest([status.path, f"i={target}"], Path(workdir),
                         {**status.runtime_env, **external_environment()}, "lsdyna")


def expert_launch_request(discussion_file, project_file=None, node_id=None, run_id=None) -> LaunchRequest:
    argv = module_command('apps.workbench_qt.expert_window',
                          '--discussion', str(Path(discussion_file).resolve()))
    if project_file:
        argv.extend(['--project', str(Path(project_file).resolve()), '--node', node_id])
    if run_id:
        argv.extend(['--run-id', run_id])
    return LaunchRequest(argv, Path(__file__).resolve().parent.parent,
                         desktop_environment(), 'native_expert')


def launch_command(status: ProgramStatus, file: str | None = None) -> list[str] | None:
    """Legacy command construction only; native GUI callers use launch_request."""
    if not status.available:
        return None
    return [status.path] + ([file] if file else [])
