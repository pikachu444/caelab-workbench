"""Job ownership: exactly one place runs solvers and records state."""

from __future__ import annotations

import itertools
import copy
import json
import math
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from concurrent.futures import Future
from contextlib import suppress
from functools import partial
from typing import Callable, Sequence, Any, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from filelock import FileLock, Timeout as LockTimeout

from .model.schema import StructuralModel
from .connections import LaunchRequest, ProgramStatus
from .process_entry import external_environment, needs_external_gate, windows_gate_command
from .solvers.base import ResultSet, SolverConverter
from .validate.checker import validate_model
from .native.input_snapshot import snapshot_input
from .native.run_store import NativeRun, RunStore, TERMINAL_STATES, atomic_json, utc_now
from .project import FileReference, file_revision

JOB_STATES = ("queued", "preparing", "running", "succeeded", "failed", "cancelled")
POST_CONVERSION_TIMEOUT = 120.0


@dataclass
class BatchItem:
    item_id: str
    input_path: str | Path
    status: ProgramStatus
    node_id: str = "batch_node"
    units: dict = field(default_factory=dict)
    unit_source: str = ""
    timeout: float = 3600.0
    parameters: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    # Runtime state:
    batch_id: str | None = None
    state: str = "queued"
    run_id: str | None = None
    duration_sec: float = 0.0
    error: str = ""
    scalar_responses: dict[str, float] = field(default_factory=dict)


@dataclass
class BatchProgress:
    batch_id: str
    state: str
    completed_count: int
    total_count: int
    current_item_id: str | None
    current_item_index: int
    elapsed_sec: float
    eta_sec: float | None
    heartbeat_message: str


@dataclass
class BatchRun:
    id: str
    name: str
    store_root: Path
    items: list[BatchItem] = field(default_factory=list)
    state: str = "queued"
    total_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    cancelled_count: int = 0
    current_item_index: int = -1
    created_at: str = field(default_factory=utc_now)
    started_at: str | None = None
    finished_at: str | None = None
    error: str = ""
    progress: BatchProgress | None = None


@dataclass
class Job:
    id: int
    solver_id: str
    workdir: Path
    state: str = "queued"
    history: list = field(default_factory=lambda: ["queued"])
    result: ResultSet | None = None

    def _set(self, state: str) -> None:
        self.state = state
        self.history.append(state)


@dataclass
class LaunchRecord:
    id: int
    request: LaunchRequest
    state: str = "opened"
    process: subprocess.Popen | None = None
    error: str = ""

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None


class _NativeCancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class RunActivity:
    active: bool
    cleanup_error: str = ""


def _native_exited(process):
    if os.name == "posix" and hasattr(os, "waitid"):
        # WNOWAIT retains the leader PID until its owned group is cleaned up.
        return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    return process.poll() is not None


def _finish_owned(control, cancel=False, *, term_grace=.1, wait_timeout=3, confirm_tree=False):
    process, group = control["process"], control["group"]
    if group is not None:
        if confirm_tree:
            group.finish(grace=0 if cancel else term_grace, timeout=wait_timeout)
        else:
            group.close()  # only this Windows Job handle owns these descendants
        control["group"] = None
    elif os.name == "posix" and process.returncode is None:
        try:
            graceful = cancel or confirm_tree
            if cancel or not confirm_tree:
                os.killpg(process.pid, signal.SIGTERM if graceful else signal.SIGKILL)
            if graceful:
                deadline = time.monotonic() + term_grace
                while time.monotonic() < deadline and (
                        _posix_group_alive(process.pid) if confirm_tree else not _native_exited(process)):
                    time.sleep(.025)
                if not confirm_tree or _posix_group_alive(process.pid):
                    os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        process.terminate()  # live Popen handle only; never a restored PID
    deadline = time.monotonic() + wait_timeout
    code = process.wait(timeout=wait_timeout)
    if confirm_tree and os.name == "posix":
        while _posix_group_alive(process.pid):
            if time.monotonic() >= deadline:
                raise TimeoutError("converter process group still has active descendants")
            time.sleep(.025)
    return code


def _posix_group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    if sys.platform.startswith("linux"):
        # Unreaped zombies preserve IDs but cannot hold files or run code.
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_text().rsplit(")", 1)[1].split()
            except (OSError, IndexError, UnicodeError):
                continue
            if len(fields) > 2 and fields[2] == str(pgid) and fields[0] != "Z":
                return True
        return False
    return True


def _resume_owned_windows_process(process):
    # Popen closes the initial thread handle. Resume only after assigning the
    # suspended process to the Job Object, so it cannot spawn an unowned child.
    import ctypes as c
    from ctypes import wintypes as w

    resume = c.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [w.HANDLE], c.c_long
    status = resume(w.HANDLE(int(process._handle)))
    if status < 0:
        raise OSError(f"Could not resume converter (NTSTATUS {status & 0xffffffff:#010x})")


class _WindowsRunGroup:
    """Kernel Job ownership, with solver release gated until assignment succeeds."""
    def __init__(self, process):
        import ctypes as c
        from ctypes import wintypes as w
        # Structure layouts follow the Windows SDK JOBOBJECT_* definitions.
        class Limits(c.Structure):
            _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                        ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("active", w.DWORD),
                        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class Extended(c.Structure):
            _fields_ = [("limits", Limits), ("io", c.c_ulonglong * 6), ("memory", c.c_size_t * 4)]
        self.api = c.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes, self.api.CreateJobObjectW.restype = [w.LPVOID, w.LPCWSTR], w.HANDLE
        self.api.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
        self.api.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        self.api.CloseHandle.argtypes = [w.HANDLE]
        self.api.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        self.api.QueryInformationJobObject.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPVOID]
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            information = Extended()
            self._information = information
            information.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.handle, 9, c.byref(information), c.sizeof(information)):
                raise c.WinError(c.get_last_error())
            if not self.api.AssignProcessToJobObject(self.handle, w.HANDLE(int(process._handle))):
                raise c.WinError(c.get_last_error())
        except Exception:
            self.close()
            raise

    def disown(self):
        """Keep a successfully opened external GUI alive after this owner exits."""
        import ctypes as c
        self._information.limits.flags = 0
        if not self.api.SetInformationJobObject(self.handle, 9, c.byref(self._information),
                                               c.sizeof(self._information)):
            raise c.WinError(c.get_last_error())
        self.close()

    def terminate(self):
        # Explicit termination also covers failure after disown cleared limits.
        if self.handle and not self.api.TerminateJobObject(self.handle, 126):
            import ctypes as c
            raise c.WinError(c.get_last_error())
        self.close()

    def finish(self, *, grace, timeout):
        import ctypes as c
        from ctypes import wintypes as w

        class Accounting(c.Structure):
            _fields_ = [("times", c.c_longlong * 4), ("page_faults", w.DWORD), ("total", w.DWORD),
                        ("active", w.DWORD), ("terminated", w.DWORD)]

        def active():
            info = Accounting()
            if not self.api.QueryInformationJobObject(self.handle, 1, c.byref(info), c.sizeof(info), None):
                raise c.WinError(c.get_last_error())
            return info.active

        deadline = time.monotonic() + grace
        while active() and time.monotonic() < deadline:
            time.sleep(.025)
        if active():
            if not self.api.TerminateJobObject(self.handle, 126):
                raise c.WinError(c.get_last_error())
            deadline = time.monotonic() + timeout
            while active():
                if time.monotonic() >= deadline:
                    raise TimeoutError("converter Job Object still has active descendants")
                time.sleep(.025)
        self.close()

    def close(self):
        if self.handle:
            if not self.api.CloseHandle(self.handle):
                raise OSError("Windows Job handle 종료를 확인하지 못했습니다.")
            self.handle = None


class _ExternalLaunchError(RuntimeError):
    """The gate's original serialized OS error, for existing UI classification."""


def _launch_bundled_external(request: LaunchRequest, timeout: float = 10.0):
    """Acknowledge OS process creation, with ownership until the handoff succeeds."""
    with tempfile.TemporaryDirectory(prefix='caelab-launch-', ignore_cleanup_errors=True) as folder:
        release, acknowledgement = Path(folder) / 'release', Path(folder) / 'ack.json'
        process, group = None, None
        try:
            process = subprocess.Popen(windows_gate_command(release, request.argv, None, acknowledgement),
                                       cwd=request.cwd, env=request.env, shell=False,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
            group = _WindowsRunGroup(process)
            release.touch()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    with acknowledgement.open('rb') as stream:
                        data = stream.read(4097)
                except FileNotFoundError:
                    if process.poll() is not None:
                        raise RuntimeError(f'External launch gate exited before acknowledgement: {process.returncode}')
                    if time.monotonic() >= deadline:
                        raise TimeoutError('External launch acknowledgement timed out')
                    time.sleep(.01)
                    continue
                if len(data) > 4096:
                    raise ValueError('External launch acknowledgement is too large')
                receipt = json.loads(data)
                if (isinstance(receipt, dict) and set(receipt) == {'started', 'pid'}
                        and receipt['started'] is True and type(receipt['pid']) is int and receipt['pid'] > 0):
                    group.disown()
                    return process
                if (isinstance(receipt, dict) and set(receipt) == {'started', 'error'}
                        and receipt['started'] is False and isinstance(receipt['error'], str) and receipt['error']):
                    raise _ExternalLaunchError(receipt['error'])
                raise ValueError('Invalid external launch acknowledgement')
        except Exception as error:
            cleanup_errors = []
            try:
                if group is not None:
                    group.terminate()
                elif process is not None and process.poll() is None:
                    process.terminate()
            except Exception as cleanup:
                cleanup_errors.append(str(cleanup))
            if process is not None:
                try:
                    process.wait(timeout=3)
                except Exception as cleanup:
                    cleanup_errors.append(str(cleanup))
            if cleanup_errors:
                raise RuntimeError(f'{error}; owned launch cleanup failed: {"; ".join(cleanup_errors)}') from error
            raise


class JobManager:
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self.jobs: dict[int, Job] = {}
        self.launches: dict[int, LaunchRecord] = {}
        self._native_lock = threading.RLock()
        self._native: dict[str, NativeRun] = {}
        self._controls: dict[str, dict] = {}
        self._operations: dict[str, dict] = {}
        self._batch_lock = threading.RLock()
        self._batches: dict[str, BatchRun] = {}
        self._batch_controls: dict[str, dict] = {}
        self._closed = False

    def native_snapshot(self, run_id: str) -> NativeRun | None:
        with self._native_lock:
            run = self._native.get(run_id)
            return copy.deepcopy(run) if run is not None else None

    def submit_native(self, store: RunStore, node_id: str, reference, status, timeout=3600, prerequisites=(), suppress_select: bool = False) -> NativeRun:
        from .native.adapter import get_solver_adapter
        return self._submit_owned(store, node_id, reference, status, timeout, prerequisites,
                                  suppress_select, adapter=get_solver_adapter(status.spec.id))

    def submit_model(self, store: RunStore, model: StructuralModel, converter: SolverConverter,
                     status: ProgramStatus, timeout=3600) -> NativeRun:
        from .model_execution import MODEL_NODE_ID, ModelRunAdapter
        adapter = ModelRunAdapter(model, converter)
        if model.unit_system == "si":
            units = {"length": "m", "force": "N"}
        elif model.unit_system in ("mm", "mm-t-s"):
            units = {"length": "mm", "force": "N"}
        else:
            units = {}
        reference = FileReference(str(store.root.parent / 'model.json'), units=units,
                                  unit_source='StructuralModel.unit_system')
        return self._submit_owned(store, MODEL_NODE_ID, reference, status, timeout, adapter=adapter)

    def _submit_owned(self, store, node_id, reference, status, timeout=3600,
                      prerequisites=(), suppress_select=False, *, adapter) -> NativeRun:
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout은 양의 유한한 초 단위 값이어야 합니다.")
        with self._native_lock:
            if self._closed:
                raise ValueError("종료 중인 Workbench에는 계산을 제출할 수 없습니다.")
            lease = store.lease()
            control = None
            try:
                store.recover_unlocked()
                run_id = uuid.uuid4().hex
                run = NativeRun(run_id, node_id, store.root / run_id, solver_id=status.spec.id, input_path=reference.path,
                                units=dict(reference.units), unit_source=reference.unit_source,
                                log_path=str(store.root / run_id / "job.log"))
                control = {"cancel": threading.Event(), "process": None, "group": None, "thread": None, "store": store,
                           "prerequisites": copy.deepcopy(prerequisites), "stale_input": reference.stale,
                           "registered_input_revision": reference.revision, "cleanup_failed": False,
                           "adapter": adapter, "lease": lease, "lease_release_attempted": False}
                self._native[run_id], self._controls[run_id] = run, control
                try:
                    run.workdir.mkdir(parents=True)
                    store.write(run)
                    if not suppress_select:
                        store.select(node_id, run.id)
                except Exception as exc:
                    return self._fail_native_submission(run, control, f"실행 기록 준비 실패: {exc}")
                try:
                    worker = threading.Thread(target=self._run_native, args=(run_id, status, timeout), daemon=True,
                                              name=f"caelab-{status.spec.id}-{run_id[:8]}")
                    control["thread"] = worker
                    worker.start()
                except Exception as exc:
                    return self._fail_native_submission(run, control, f"worker 시작 실패: {exc}")
                return copy.deepcopy(run)
            except Exception as exc:
                if control is not None:
                    return self._fail_native_submission(run, control, f"실행 등록 실패: {exc}")
                try:
                    lease.release()
                except Exception as cleanup:
                    raise RuntimeError(f'{exc}; 실행 저장소 lease 해제 실패: {cleanup}') from exc
                raise

    def _fail_native_submission(self, run, control, message):
        run.state, run.error, run.finished_at = 'failed', message, utc_now()
        thread = control['thread']
        if thread is not None and thread.is_alive():
            control['cancel'].set()
        else:
            control['thread'] = None
        try:
            control['store'].write(run)
        except Exception as exc:
            run.error += f' 실행 기록 저장 실패: {exc}'
        if control['thread'] is None:
            self._release_native_lease(run, control)
        return copy.deepcopy(run)

    def _release_native_lease(self, run, control):
        with self._native_lock:
            if control['lease_release_attempted']:
                return
            control['lease_release_attempted'] = True
        try:
            control['lease'].release()
        except Exception as exc:
            with self._native_lock:
                control['cleanup_failed'] = True
                run.state = 'failed'
                run.error += f' 실행 저장소 lease 해제 실패: {exc}'
                try:
                    control['store'].write(run)
                except Exception as write_error:
                    run.error += f' 실행 기록 저장 실패: {write_error}'

    def _run_native(self, run_id, status, timeout):
        from .native.adapter import OpenRadiossAdapter
        from .result_readers import no_checkpoint

        with self._native_lock:
            run, control = self._native[run_id], self._controls[run_id]
        adapter = control['adapter']
        is_radioss = isinstance(adapter, OpenRadiossAdapter)
        store = control["store"]
        current_stage = None
        stage_offset = 0
        solver_deadline = None
        reading_results = False

        def check_cancelled():
            if control["cancel"].is_set():
                raise _NativeCancelled("사용자가 계산을 취소했습니다.")

        def check_solver():
            check_cancelled()
            if solver_deadline is not None and time.monotonic() >= solver_deadline:
                raise TimeoutError(f"계산 제한 시간 {timeout:g}초를 초과했습니다.")

        def update(**values):
            with self._native_lock:
                for key, value in values.items():
                    setattr(run, key, copy.deepcopy(value))
                store.write(run)

        def record_artifacts(snapshot, check, *, include_outputs=False):
            from .native.operations import sha256_file

            check()
            artifact_paths = getattr(adapter, "artifact_paths", None)
            if artifact_paths:
                paths = artifact_paths(run.workdir, snapshot)
                outputs = set(paths) if include_outputs else set()
            else:
                paths = [run.workdir / name for name in ("model.frd", "model.dat", "job.log")]
                paths.extend((run.workdir / "results").glob("*.pvd"))
                paths.extend((run.workdir / "results").glob("*.vtu"))
                outputs = {run.workdir / name for name in adapter.expected_output_names()} if include_outputs else set()
            root = run.workdir.resolve()
            digests = {}
            for path in dict.fromkeys([*paths, *sorted(outputs)]):
                check()
                if path.is_file():
                    if not path.resolve().is_relative_to(root):
                        raise ValueError(f'실행 출력 경로가 실행 폴더 밖을 가리킵니다: {path}')
                    digests[path] = sha256_file(path, check)
            snapshot["artifacts"] = {path.relative_to(run.workdir).as_posix(): digests[path]
                                     for path in paths if path in digests}
            if include_outputs:
                snapshot["outputs"] = {path.relative_to(run.workdir).as_posix(): digests[path]
                                       for path in digests if path in outputs}

        try:
            initial_snapshot = {}
            persist_input = getattr(adapter, 'persist_input', None)
            if persist_input is not None:
                initial_snapshot = persist_input(run.workdir)
                update(snapshot=initial_snapshot)
            check_cancelled()
            update(state="preparing")
            from .project import file_revision
            from .native.input_snapshot import fingerprint
            lineage = []
            if control["stale_input"]:
                raise ValueError("상위 파일 변경으로 오래된 입력 덱입니다. 네이티브 도구에서 다시 작성하고 파일을 등록하세요.")
            for reference in control["prerequisites"]:
                check_cancelled()
                before = fingerprint(reference.path)
                if file_revision(reference.path) != reference.revision or reference.stale or fingerprint(reference.path) != before:
                    raise ValueError(f"상위 파일이 변경/누락되어 입력 덱을 다시 작성·등록해야 합니다: {reference.path}")
                lineage.append({"source_path": reference.path, "revision": reference.revision, "stat": before})
            snapshotter = getattr(adapter, "snapshot_input", snapshot_input)
            snapshot = snapshotter(run.input_path, run.workdir, check_cancelled)
            snapshot.update(initial_snapshot)
            snapshot["prerequisites"] = lineage
            update(snapshot=snapshot, input_revision=snapshot["input_revision"])
            if status.spec.id in {"radioss", "openradioss", "opencourant"} and snapshot["input_revision"] != control["registered_input_revision"]:
                raise ValueError("등록한 Starter 원본이 변경되었습니다. 입력 파일을 다시 등록한 뒤 실행하세요.")
            check_cancelled()
            stage_builder = getattr(adapter, "build_run_stages", None)
            stages = (stage_builder(status, run.workdir, snapshot) if stage_builder else
                      [("solver", adapter.build_run_request(status, run.workdir, Path(run.input_path)))])
            request = stages[0][1]
            snapshot["execution"] = {"argv": request.argv, "cwd": str(request.cwd), "executable": status.path,
                                     "discovery_source": status.source, "native_environment": status.execution_environment,
                                     "host_os": status.host_os,
                                     "runtime_env_names": sorted(status.runtime_env)}
            snapshot["stages"] = [{"name": name, "state": "pending", "argv": request.argv,
                                   "cwd": str(request.cwd), "executable": request.argv[0],
                                   "runtime_env_names": sorted(status.runtime_env),
                                   "log_path": f"{name}.log", "returncode": None, "pid": None,
                                   "started_at": None, "finished_at": None, "error": ""}
                                  for name, request in stages]
            update(snapshot=snapshot)
            solver_deadline = time.monotonic() + timeout
            for index, (name, request) in enumerate(stages):
                check_solver()  # never start Engine after cancellation/timeout in Starter
                current_stage = snapshot["stages"][index]
                current_stage.update(state="running", started_at=utc_now())
                update(snapshot=snapshot)
                stage_offset = Path(run.log_path).stat().st_size if Path(run.log_path).exists() else 0
                with Path(run.log_path).open("ab") as log:
                    if stage_builder:
                        log.write(f"\n=== {name} ===\n".encode()); log.flush()
                    if os.name == "nt":
                        gate = run.workdir / ".start-solver"
                        gate.unlink(missing_ok=True)
                        process = subprocess.Popen(windows_gate_command(gate, request.argv, Path(run.log_path)),
                                                   cwd=request.cwd, env=request.env, stdout=log, stderr=subprocess.STDOUT,
                                                   shell=False, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
                        control["process"] = process
                        control["group"] = _WindowsRunGroup(process)
                        check_solver()
                        gate.touch()
                    else:
                        process = subprocess.Popen(request.argv, cwd=request.cwd, env=request.env, stdin=subprocess.DEVNULL,
                                                   stdout=log, stderr=subprocess.STDOUT, shell=False, start_new_session=True)
                        control["process"] = process
                    current_stage["pid"] = process.pid
                    update(state="running", pid=process.pid, snapshot=snapshot)
                    while not _native_exited(process):
                        check_solver()
                        control["cancel"].wait(0.05)
                    check_solver()
                    returncode = _finish_owned(control)
                    control["process"] = None
                    current_stage["returncode"] = returncode
                    update(returncode=returncode)
                    if returncode:
                        raise ValueError(f"{status.spec.name} {name} 종료 코드: {returncode}")
                    validator = getattr(adapter, "validate_stage", None)
                    if validator:
                        diagnostics = validator(name, run.workdir, snapshot)
                        if diagnostics:
                            current_stage["diagnostics"] = diagnostics
                    current_stage.update(state="completed", finished_at=utc_now())
                    update(snapshot=snapshot)
                with Path(run.log_path).open("rb") as source, (run.workdir / current_stage["log_path"]).open("wb") as target:
                    source.seek(stage_offset); shutil.copyfileobj(source, target)
                current_stage = None
            if stage_builder:
                for item in snapshot["files"]:
                    check_cancelled()
                    if file_revision(run.workdir / item["execution_path"]) != item["execution_sha256"]:
                        raise ValueError(f"실행 중 보존 입력이 변경되었습니다: {item['execution_path']}")
            update(state="completed", parse_state="reading", error="")
            if run.state == "completed":
                reading_results = True
                conversion_deadline = time.monotonic() + POST_CONVERSION_TIMEOUT

                def check_conversion():
                    check_cancelled()
                    if time.monotonic() >= conversion_deadline:
                        raise TimeoutError(f"결과 변환 제한 시간 {POST_CONVERSION_TIMEOUT:g}초를 초과했습니다.")

                stage_messages = [message for stage in snapshot.get("stages", [])
                                  for message in stage.get("diagnostics", {}).get("messages", [])]
                try:
                    collect_options = {}
                    if is_radioss:
                        collect_options = {
                            "converter_installation": status.path,
                            "run_batch": partial(self.run_radioss_conversion_batch, env=request.env, control=control),
                        }
                    collect_error = None
                    try:
                        result = adapter.collect_results(run.workdir, check_cancelled=check_conversion, **collect_options)
                    except (_NativeCancelled, TimeoutError):
                        raise
                    except Exception as exc:
                        if control["process"] is not None:
                            raise
                        collect_error = exc
                    record_artifacts(snapshot, check_conversion, include_outputs=True)
                    if collect_error is not None:
                        raise collect_error
                    if stage_messages:
                        result["warnings"] = list(dict.fromkeys([*result.get("warnings", []), *stage_messages]))
                    conversion_errors = result.get("conversion_errors", [])
                    error = f"결과 변환 실패: {'; '.join(conversion_errors)}" if conversion_errors else ""
                    with self._native_lock:
                        check_conversion()
                        update(result=result, parse_state=result["status"], snapshot=snapshot, error=error)
                except _NativeCancelled:
                    raise
                except Exception as exc:
                    if control["process"] is not None:
                        raise
                    error = str(exc) if isinstance(exc, TimeoutError) else f"결과 판독 실패: {type(exc).__name__}: {exc}"
                    with self._native_lock:
                        check_cancelled()
                        update(parse_state="failed", result={"status": "failed", "frames": [], "exchange_files": [],
                                                             "warnings": [*stage_messages, str(exc)], "summary": {}},
                               snapshot=snapshot, error=error)
        except Exception as exc:
            cleanup_error = ""
            try:
                if control["process"] is not None:
                    code = _finish_owned(control, cancel=True, term_grace=5, wait_timeout=5, confirm_tree=True)
                    if run.state != "completed":
                        run.returncode = code
                    if current_stage is not None:
                        current_stage["returncode"] = code
                    control["process"] = None
            except Exception as cleanup:
                control["cleanup_failed"] = True
                cleanup_error = f" 소유 프로세스 종료를 확인하지 못했습니다: {cleanup}"
            with self._native_lock:
                if isinstance(exc, _NativeCancelled) and not cleanup_error:
                    run.state = "cancelled"
                elif run.state != "completed":
                    run.state = "failed"
                run.error = f"{type(exc).__name__}: {exc}{cleanup_error}"
                if run.parse_state == "reading":
                    run.parse_state = "failed"
                if current_stage is not None:
                    current_stage.update(state=run.state, error=run.error, finished_at=utc_now())
                    run.snapshot["stages"] = copy.deepcopy(snapshot["stages"])
            try:
                with Path(run.log_path).open("a", encoding="utf-8") as log:
                    log.write("\n" + traceback.format_exc() + cleanup_error)
                if current_stage is not None:
                    with Path(run.log_path).open("rb") as source, (run.workdir / current_stage["log_path"]).open("wb") as target:
                        source.seek(stage_offset); shutil.copyfileobj(source, target)
            except OSError:
                pass
        finally:
            # Other adapters also use hashes to reopen saved input on cancelled
            # runs. Radioss result hashing stays inside its conversion budget.
            if ("artifacts" not in run.snapshot and not control["cleanup_failed"]
                    and (not is_radioss or not reading_results)):
                try:
                    failed_snapshot = run.snapshot.copy()
                    record_artifacts(failed_snapshot, check_solver if is_radioss else no_checkpoint)
                    if hasattr(adapter, "artifact_paths") and run.state == "completed":
                        failed_snapshot.setdefault("outputs", failed_snapshot["artifacts"].copy())
                    with self._native_lock:
                        run.snapshot = failed_snapshot
                except (_NativeCancelled, TimeoutError):
                    pass
                except Exception as exc:
                    with self._native_lock:
                        if run.state == "completed":
                            run.parse_state = "failed"
                            run.result["status"] = "failed"
                        else:
                            run.state = "failed"
                        run.error += f' 실행 출력 해시 기록 실패: {exc}'
            with self._native_lock:
                run.snapshot.setdefault("artifacts", {})
                run.finished_at = utc_now()
                for stage in run.snapshot.get('stages', []):
                    if stage.get('state') == 'pending':
                        stage.update(state='not_started', finished_at=run.finished_at,
                                     error='앞 단계 실패·취소 또는 시간 초과로 실행하지 않았습니다.')
                try:
                    store.write(run)
                except Exception as exc:
                    run.state = "failed"
                    run.error += f" 실행 기록 저장 실패: {exc}"
                    try:
                        store.write(run)
                    except Exception:
                        pass
            if not control["cleanup_failed"]:
                self._release_native_lease(run, control)

    def native_run_activity(self, run_id: str) -> RunActivity | None:
        """Observe this manager's ownership; never adopt a restored PID."""
        with self._native_lock:
            control, run = self._controls.get(run_id), self._native.get(run_id)
            if control is None or run is None:
                return None
            thread = control['thread']
            active = thread is not None and thread.is_alive()
            error = run.error if control['cleanup_failed'] else ''
            if not active and control['lease'].is_locked and not error:
                error = '실행 저장소 lease 해제를 확인하지 못했습니다.'
            return RunActivity(active, error)

    def cancel_native(self, run_id: str) -> bool:
        with self._native_lock:
            control, run = self._controls.get(run_id), self._native.get(run_id)
            if control is None or run is None or (run.state in TERMINAL_STATES and run.parse_state != "reading"):
                return False
            control["cancel"].set()
            return True

    def submit_result_conversion(self, store: RunStore, plan: Mapping[str, Any], *,
                                 timeout: float | None = 120.0, executor=None) -> dict:
        """Start a registered conversion. An injected executor follows Popen's contract."""
        from .artifact_refs import canonical_json_bytes
        from .native.converters import conversion_plan_identity
        from .native.operations import (ACTIVE_OPERATIONS, artifact_path, find_active_duplicate, operation_dir,
                                        recover_derived_operations)
        from .result_readers import ResultError

        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a positive finite duration in seconds")
        wait_budget = float(timeout) if timeout is not None else 5.0
        plan = json.loads(canonical_json_bytes(plan))
        if not isinstance(plan, dict) or not all(key in plan for key in
                ("source_run_id", "source_node_id", "source_artifacts", "source_fingerprint",
                 "source_input_revision", "profile", "reader_version", "reader_sha256", "executable", "plan_hash",
                 "cache_key", "options", "units")):
            raise ResultError("STALE_PLAN", "invalid conversion plan")
        try:
            identity = conversion_plan_identity(plan)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ResultError("STALE_PLAN", "invalid conversion plan fields") from exc
        if identity != (plan["plan_hash"], plan["cache_key"]):
            raise ResultError("STALE_PLAN", "conversion plan digest does not match its fields")
        start = time.monotonic()
        source_id = plan["source_run_id"]
        op_id = uuid.uuid4().hex
        folder = operation_dir(store, source_id, op_id)
        deadline = start + wait_budget
        lease = None

        def check_deadline():
            if time.monotonic() >= deadline:
                raise ResultError("TIMEOUT", "conversion deadline elapsed before publishing the queued receipt")

        while True:
            if not self._native_lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise ResultError("TIMEOUT", "conversion deadline elapsed waiting for the publication lock")
            try:
                check_deadline()
                if self._closed:
                    raise ValueError("JobManager is closing")
                for control in self._operations.values():
                    if (control["store"].root == store.root and control["plan_identity"] == identity
                            and control["receipt"]["state"] in ACTIVE_OPERATIONS
                            and not control["cancel"].is_set()):
                        check_deadline()
                        return copy.deepcopy(control["receipt"])
                try:
                    lease = store.lease()
                    break
                except ValueError as exc:
                    if not isinstance(exc.__cause__, LockTimeout):
                        raise
                    busy = exc
            finally:
                if lease is None:
                    self._native_lock.release()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResultError("TIMEOUT", "conversion deadline elapsed waiting for the RunStore lease") from busy
            # A filesystem read may block past the caller's deadline. The
            # scanner only observes existing operations and can finish on its own.
            scan = Future()

            def scan_duplicate():
                try:
                    scan.set_result(find_active_duplicate(store, plan, deadline=deadline))
                except Exception as exc:
                    scan.set_exception(exc)

            threading.Thread(target=scan_duplicate, name="caelab-result-duplicate", daemon=True).start()
            try:
                duplicate = scan.result(max(0, deadline - time.monotonic()))
            except TimeoutError as exc:
                raise ResultError("TIMEOUT", "conversion deadline elapsed during active receipt scan") from exc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResultError("TIMEOUT", "conversion deadline elapsed waiting for the RunStore lease") from busy
            if duplicate is not None:
                return duplicate
            time.sleep(min(.025, remaining))
        try:
            created_folder = False
            operation_lock = None
            try:
                recover_derived_operations(store, reject_conflicts=False)
                check_deadline()
                receipt = {
                    "schema_version": 1, "id": op_id, "source_run_id": source_id, "source_node_id": plan["source_node_id"],
                    "operation_kind": "extract" if plan["profile"] == "VTU-1" else "convert",
                    "state": "queued", "parse_state": "unparsed", "stage": "queued",
                    "progress": {"completed": 0, "total": 1, "unit": "steps"},
                    "created_at": utc_now(), "started_at": None, "finished_at": None,
                    "source_receipt_ref": None, "source_receipt_sha256": None,
                    "source_input_revision": plan["source_input_revision"], "source_mesh_revision": plan.get("source_mesh_revision"),
                    "source_fingerprint": plan["source_fingerprint"],
                    "source_artifacts": plan["source_artifacts"], "staged_artifacts": [], "outputs": [],
                    "adapter": {"id": plan["profile"], "version": plan["reader_version"], "code_sha256": plan["reader_sha256"]},
                    "adapter_id": plan["profile"], "adapter_version": plan["reader_version"],
                    "adapter_code_sha256": plan["reader_sha256"],
                    "reader_code_sha256": plan["reader_sha256"],
                    "executable": plan["executable"], "plan_sha256": plan["plan_hash"], "plan_hash": plan["plan_hash"],
                    "cache_key": plan["cache_key"],
                    "units": plan["units"], "options": plan["options"], "execution": [], "pid": None,
                    "returncode": None, "error": None, "warnings": [], "artifact_owners": {}, "dataset_ref": None,
                    "dataset_manifest_sha256": None, "cleanup_failed": False, "result": None,
                    "reused_from_operation_id": None,
                }
                folder.mkdir(parents=True)
                created_folder = True
                check_deadline()
                remaining = min(wait_budget, max(0.0, deadline - time.monotonic()))
                operation_lock = FileLock(artifact_path(folder, "operation.lock"), timeout=remaining, thread_local=False)
                try:
                    operation_lock.acquire()
                except LockTimeout as exc:
                    raise ResultError("TIMEOUT", "conversion deadline elapsed waiting for the operation lock") from exc
                check_deadline()
                control = {"cancel": threading.Event(), "process": None, "group": None, "store": store,
                           "lease": lease, "operation_lock": operation_lock, "cleanup_failed": False, "plan": plan,
                           "plan_identity": identity, "receipt": receipt, "folder": folder}
                worker = threading.Thread(target=self._run_result_conversion,
                                          args=(control, deadline, executor or subprocess.Popen),
                                          name=f"caelab-result-{op_id[:8]}", daemon=True)
                control["thread"] = worker
                pending = artifact_path(folder, "operation.json.part")
                check_deadline()
                atomic_json(pending, receipt)
                check_deadline()
                # Duplicate scans only see the committed receipt after both
                # the lock acquisition and the receipt write met the deadline.
                pending.replace(artifact_path(folder, "operation.json"))
                self._operations[op_id] = control
                worker.start()
                return copy.deepcopy(receipt)
            except Exception as exc:
                self._operations.pop(op_id, None)
                try:
                    if isinstance(exc, ResultError) and exc.code == "TIMEOUT":
                        if operation_lock is not None:
                            with suppress(OSError):
                                operation_lock.release()
                            operation_lock = None
                        if created_folder:
                            (folder / "operation.json").unlink(missing_ok=True)
                            with suppress(OSError):
                                (folder / "operation.json.part").unlink(missing_ok=True)
                            with suppress(OSError):
                                (folder / "operation.lock").unlink(missing_ok=True)
                                folder.rmdir()
                    elif created_folder:
                        with suppress(OSError):
                            (folder / "operation.json.part").unlink(missing_ok=True)
                        receipt.update(state="failed", stage="failed", finished_at=utc_now(),
                                       error={"code": "STARTUP_FAILED", "message": str(exc) or "converter startup failed",
                                              "detail": str(exc)})
                        atomic_json(folder / "operation.json", receipt)
                finally:
                    try:
                        if operation_lock is not None:
                            operation_lock.release()
                    finally:
                        lease.release()
                raise
        finally:
            self._native_lock.release()

    def operation_snapshot(self, store: RunStore, source_run_id: str, operation_id: str) -> dict | None:
        from .native.operations import stored_snapshot

        with self._native_lock:
            control = self._operations.get(operation_id)
            if (control is not None and control["store"].root == store.root
                    and control["receipt"]["source_run_id"] == source_run_id):
                return copy.deepcopy(control["receipt"])
        return stored_snapshot(store, source_run_id, operation_id)

    def cancel_operation(self, operation_id: str) -> bool:
        from .native.operations import ACTIVE_OPERATIONS

        with self._native_lock:
            control = self._operations.get(operation_id)
            if control is None or control["receipt"]["state"] not in ACTIVE_OPERATIONS:
                return False
            control["cancel"].set()
            return True

    def _run_conversion_step(self, control, step, env, executor, check, update):
        from .native.operations import artifact_path
        from .result_readers import ResultError

        folder = control["folder"]
        cwd = artifact_path(folder, step["cwd_relative"])
        stdout = artifact_path(folder, step["stdout_target"])
        stderr = artifact_path(folder, step["stderr_target"])
        options = control["plan"]["options"]
        logs = (folder / "operation.log", stderr)

        def check_sizes():
            if any(path.stat().st_size > options["max_log_bytes"] for path in logs):
                raise ResultError("LOG_LIMIT_EXCEEDED", "converter log exceeded max_log_bytes")
            pending = cwd / "history.csv"
            if any(path.is_file() and path.stat().st_size > options["output_limit_bytes"]
                   for path in (pending, stdout) if path not in logs):
                raise ResultError("INVALID_DATASET", "converter exceeded the output size limit")

        self._run_owned_converter(control, step["argv"], cwd, stdout, stderr, env,
                                  executor=executor, check=check, check_sizes=check_sizes, update=update)

    @staticmethod
    def run_radioss_conversion_batch(folder, steps, *, check_cancelled, env=None, control=None):
        """Run all animation/history converters under a single owned gate."""
        from .native.converters import GUNZIP_LIMIT, _LOG_LIMIT
        from .result_readers import ResultError

        if control is None:
            control = {"process": None, "group": None, "cancel": threading.Event()}
        manifest = folder / "batch.json"
        atomic_json(manifest, {"steps": steps, "output_limit": GUNZIP_LIMIT, "log_limit": _LOG_LIMIT})
        stdout, stderr = folder / "batch.log", folder / "batch.stderr"
        deadline = time.monotonic() + POST_CONVERSION_TIMEOUT

        def check():
            check_cancelled()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"결과 변환 제한 시간 {POST_CONVERSION_TIMEOUT:g}초를 초과했습니다.")

        def check_sizes():
            for path in (stdout, stderr):
                if path.stat().st_size > _LOG_LIMIT:
                    raise ResultError("INVALID_DATASET", f"{path.name}: converter exceeded the file size limit")

        try:
            JobManager._run_owned_converter(
                control, {"converter_batch": str(manifest)}, folder, stdout, stderr,
                external_environment(env), executor=subprocess.Popen, check=check, check_sizes=check_sizes,
                update=lambda **_: None,
            )
        finally:
            if control["process"] is not None:
                _finish_owned(control, cancel=True, term_grace=5, wait_timeout=5, confirm_tree=True)
                control["process"] = None
        receipt = json.loads(manifest.with_suffix(".receipt.json").read_text(encoding="utf-8"))
        if not isinstance(receipt, list) or len(receipt) != len(steps):
            raise ResultError("INVALID_DATASET", "converter batch receipt is incomplete")
        return receipt

    @staticmethod
    def _run_owned_converter(control, argv, cwd, stdout, stderr, env, *, executor, check, check_sizes, update):
        from .native.operations import read_object
        from .result_readers import ResultError

        create_suspended = 0x00000004
        config = ({"creationflags": subprocess.CREATE_NO_WINDOW | create_suspended}
                  if os.name == "nt" else {"start_new_session": True})
        gate = acknowledgement = None
        try:
            with stdout.open("ab") as log, stderr.open("ab") as err:
                check()
                kwargs = dict(cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=err, shell=False, **config)
                if os.name == "nt":
                    nonce = uuid.uuid4().hex
                    gate = stdout.parent / f".converter-{nonce}.lock"
                    acknowledgement = stdout.parent / f".converter-{nonce}.json"
                    argv = [*windows_gate_command(gate, argv, stdout, acknowledgement), str(stderr)]
                    kwargs["stdout"] = subprocess.DEVNULL
                elif isinstance(argv, dict):
                    argv = windows_gate_command(None, argv, None)
                process = executor(argv, **kwargs)
                control["process"] = process
                if os.name == "nt":
                    control["group"] = _WindowsRunGroup(process)
                    check()
                    _resume_owned_windows_process(process)
                    gate.touch()
                update(pid=process.pid)
                while not _native_exited(process):
                    check()
                    check_sizes()
                    control["cancel"].wait(.025)
        except TimeoutError:
            raise
        except OSError as exc:
            raise ResultError("STARTUP_FAILED", str(exc)) from exc
        check()
        try:
            code = _finish_owned(control, term_grace=5, wait_timeout=5, confirm_tree=True)
        except Exception as exc:
            raise ResultError("PROCESS_CLEANUP_FAILED", str(exc)) from exc
        control["process"] = None
        update(returncode=code)
        check_sizes()
        if acknowledgement is not None:
            try:
                started = read_object(acknowledgement)
            except (OSError, ValueError) as exc:
                raise ResultError("STARTUP_FAILED", "converter gate did not record its launch") from exc
            finally:
                gate.unlink(missing_ok=True)
                acknowledgement.unlink(missing_ok=True)
            if started.get("started") is not True:
                raise ResultError("STARTUP_FAILED", str(started.get("error", "converter gate could not launch")))
        if code:
            raise ResultError("CONVERTER_EXIT", f"converter exited with status {code}")

    def _run_result_conversion(self, control, deadline, executor):
        from .native.converters import converter_environment, prepare_conversion, receipt_owners, validate_oc_outputs, verify_source
        from .native.operations import POST_PRODUCER, artifact, artifact_path, sha256_file, verify_artifact
        from .result_readers import ResultError

        store, folder, plan, receipt = (control[key] for key in ("store", "folder", "plan", "receipt"))
        path = folder / "operation.json"
        dataset_path = folder / "dataset.json"

        def check():
            if control["cancel"].is_set():
                raise ResultError("CANCELLED", "result operation cancelled")
            if time.monotonic() >= deadline:
                raise ResultError("TIMEOUT", "result operation exceeded its deadline")

        def update(**fields):
            with self._native_lock:
                updated = {**receipt, **fields}
                atomic_json(path, updated)
                receipt.update(fields)

        def fail(error):
            code = error.code if isinstance(error, ResultError) else "INVALID_DATASET"
            if control["cancel"].is_set() and code != "PROCESS_CLEANUP_FAILED":
                code = "CANCELLED"
            state = "cancelled" if code == "CANCELLED" else "failed"
            detail = error.detail if isinstance(error, ResultError) else str(error)
            fields = {"state": state, "stage": state, "parse_state": "failed", "finished_at": utc_now(),
                      "dataset_ref": None, "dataset_manifest_sha256": None, "result": None,
                      "cleanup_failed": control["cleanup_failed"],
                      "error": {"code": code, "message": detail or code, "detail": detail}}
            try:
                dataset_path.unlink(missing_ok=True)
                update(**fields)
            except OSError as exc:
                fields["error"]["detail"] += f" (cannot persist operation failure: {exc})"
                receipt.update(fields)

        failure = None
        try:
            check()
            update(state="preparing", stage="preparing", started_at=utc_now())
            frozen, staged, steps = prepare_conversion(store, folder, plan, check)
            env = {key: value for key, value in external_environment().items()
                   if key.upper() not in {"PYTHONPATH", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH"}}
            env = converter_environment(plan, env)
            for name in ("operation.log", "stderr.log"):
                artifact_path(folder, name).touch()
            execution = [{**step, "stdin_role": "devnull", "env_names": sorted(env),
                          "tool_version": plan["executable"]["version"]} for step in steps]
            update(state="running", stage="running", source_receipt_ref=frozen.to_dict(),
                   source_receipt_sha256=frozen.sha256, staged_artifacts=[r.to_dict() for r in staged], execution=execution,
                   artifact_owners=receipt_owners(receipt["source_run_id"], receipt["id"],
                                                 plan["source_artifacts"], [frozen, *staged]))
            for step in steps:
                check()
                executable = plan["executable"]
                if sha256_file(Path(executable["path_audit"]), check) != executable["sha256"]:
                    raise ResultError("STALE_PLAN", "converter executable changed")
                self._run_conversion_step(control, step, env, executor, check, update)
            check()
            update(state="validating", stage="validating", parse_state="reading")
            for ref in (frozen, *staged):
                verify_artifact(folder, ref, check=check)
            converted = validate_oc_outputs(folder, plan, check_cancelled=check)
            output = converted["outputs"]
            output.extend(artifact(folder, folder / name, role, "log", POST_PRODUCER, check=check)
                          for name, role in (("operation.log", "operation_log"), ("stderr.log", "stderr_log")))
            verify_source(store, plan, check)
        except Exception as exc:
            failure = exc
            if control["process"] is not None:
                try:
                    _finish_owned(control, cancel=True, term_grace=5, wait_timeout=5, confirm_tree=True)
                    control["process"] = None
                except Exception as cleanup:
                    control["cleanup_failed"] = True
                    failure = ResultError("PROCESS_CLEANUP_FAILED", f"{exc}; {cleanup}")
        with self._native_lock:
            try:
                if failure is not None:
                    fail(failure)
                else:
                    check()
                    atomic_json(dataset_path, converted["dataset"])
                    dataset = artifact(folder, dataset_path, "dataset", "json", POST_PRODUCER, check=check)
                    owners = receipt_owners(receipt["source_run_id"], receipt["id"], plan["source_artifacts"],
                                            [frozen, *staged, *output, dataset])
                    update(state="completed", stage="completed", progress={"completed": 1, "total": 1, "unit": "steps"},
                           parse_state="readable", finished_at=utc_now(), result={"dataset_id": converted["dataset"]["dataset_id"]},
                           outputs=[r.to_dict() for r in output], dataset_ref=dataset.to_dict(), artifact_owners=owners,
                           dataset_manifest_sha256=converted["dataset_manifest_sha256"])
            except Exception as exc:
                fail(exc)
            finally:
                if not control["cleanup_failed"]:
                    try:
                        control["operation_lock"].release()
                        control["lease"].release()
                    except Exception as exc:
                        control["cleanup_failed"] = True
                        fail(ResultError("PROCESS_CLEANUP_FAILED", f"RunStore lease: {exc}"))
                    else:
                        self._operations.pop(receipt["id"], None)

    def batch_snapshot(self, batch_id: str) -> BatchRun | None:
        with self._batch_lock:
            batch = self._batches.get(batch_id)
            return copy.deepcopy(batch) if batch is not None else None

    def cancel_batch(self, batch_id: str) -> bool:
        with self._batch_lock:
            control = self._batch_controls.get(batch_id)
            batch = self._batches.get(batch_id)
            if control is None or batch is None or batch.state in {"completed", "failed", "cancelled"}:
                return False
            control["cancel"].set()
            current_run_id = control.get("current_run_id")
        if current_run_id:
            self.cancel_native(current_run_id)
        return True

    def stop_batch(self, batch_id: str) -> bool:
        """Stop dispatch after the current owned attempt; do not cancel it."""
        with self._batch_lock:
            control = self._batch_controls.get(batch_id)
            batch = self._batches.get(batch_id)
            if control is None or batch is None or batch.state in {"completed", "failed", "cancelled", "stopped"}:
                return False
            control["stop"].set()
            return True

    def submit_batch(
        self,
        store: RunStore,
        items: Sequence[BatchItem],
        *,
        name: str = "MDO Batch",
        batch_id: str | None = None,
        stop_on_failure: bool = False,
        on_progress: Callable[[BatchProgress], None] | None = None,
        on_item_finished: Callable[[BatchItem, NativeRun], None] | None = None,
        on_batch_finished: Callable[[BatchRun], None] | None = None,
        cleanup_policy: Callable[[BatchItem, NativeRun], None] | None = None,
    ) -> BatchRun:
        if not items:
            raise ValueError("배치에 실행할 항목이 없습니다.")
        with self._batch_lock:
            if self._closed:
                raise ValueError("종료 중인 Workbench에는 배치를 제출할 수 없습니다.")
            bid = batch_id or uuid.uuid4().hex
            batch_items = [copy.deepcopy(it) for it in items]
            batch = BatchRun(
                id=bid,
                name=name,
                store_root=store.root,
                items=batch_items,
                total_count=len(batch_items),
                state="queued",
            )
            control = {
                "cancel": threading.Event(),
                "stop": threading.Event(),
                "thread": None,
                "store": store,
                "current_run_id": None,
                "stop_on_failure": stop_on_failure,
                "on_progress": on_progress,
                "on_item_finished": on_item_finished,
                "on_batch_finished": on_batch_finished,
                "cleanup_policy": cleanup_policy,
            }
            self._batches[bid] = batch
            self._batch_controls[bid] = control

            worker = threading.Thread(
                target=self._run_batch,
                args=(bid,),
                daemon=True,
                name=f"caelab-batch-{bid[:8]}",
            )
            control["thread"] = worker
            worker.start()
            return copy.deepcopy(batch)

    def _run_batch(self, batch_id: str) -> None:
        with self._batch_lock:
            batch = self._batches[batch_id]
            control = self._batch_controls[batch_id]

        store: RunStore = control["store"]
        on_progress = control["on_progress"]
        on_item_finished = control["on_item_finished"]
        on_batch_finished = control.get("on_batch_finished")
        cleanup_policy = control["cleanup_policy"]
        stop_on_failure = control["stop_on_failure"]

        batch.started_at = utc_now()
        batch.state = "running"
        total = len(batch.items)
        t_start = time.monotonic()

        def emit_progress(current_item: BatchItem | None = None, stage: str = "RUNNING"):
            elapsed = time.monotonic() - t_start
            completed = batch.completed_count
            eta_sec = None
            if completed > 0:
                avg_time = elapsed / completed
                remaining = total - completed
                eta_sec = max(0.0, avg_time * remaining)

            eta_str = f"{int(eta_sec // 60):02d}:{int(eta_sec % 60):02d}" if eta_sec is not None else "--:--"
            cur_id = current_item.item_id if current_item else "NONE"
            heartbeat = f"[{completed:3d} / {total:3d} Points | ETA: {eta_str} | {cur_id} {stage}]"

            prog = BatchProgress(
                batch_id=batch_id,
                state=batch.state,
                completed_count=completed,
                total_count=total,
                current_item_id=cur_id if current_item else None,
                current_item_index=batch.current_item_index,
                elapsed_sec=elapsed,
                eta_sec=eta_sec,
                heartbeat_message=heartbeat,
            )
            with self._batch_lock:
                batch.progress = prog
            if on_progress:
                try:
                    on_progress(prog)
                except Exception:
                    pass

        emit_progress(None, "STARTING")

        try:
            for idx, item in enumerate(batch.items):
                item.batch_id = batch_id
                with self._batch_lock:
                    batch.current_item_index = idx

                if control["cancel"].is_set():
                    item.state = "cancelled"
                    item.error = "사용자가 배치를 취소했습니다."
                    batch.cancelled_count += 1
                    continue

                if control["stop"].is_set():
                    item.state = "stopped"
                    item.error = "Scheduling stopped; this point was not dispatched."
                    continue

                item.state = "preparing"
                emit_progress(item, "PREPARING")

                try:
                    input_path = Path(item.input_path)
                    if not input_path.is_file():
                        item.state = "failed"
                        item.error = f"입력 파일이 존재하지 않습니다: {input_path}"
                        batch.failed_count += 1
                        emit_progress(item, "FAILED")
                        if stop_on_failure:
                            break
                        continue

                    ref = FileReference(
                        path=str(input_path),
                        revision=file_revision(input_path),
                        units=dict(item.units),
                        unit_source=item.unit_source,
                        stale=False,
                    )
                except Exception as prep_exc:
                    item.state = "failed"
                    item.error = f"입력 파일 준비 실패: {prep_exc}"
                    batch.failed_count += 1
                    emit_progress(item, "FAILED")
                    if stop_on_failure:
                        break
                    continue

                t_item_0 = time.monotonic()
                try:
                    run = self.submit_native(
                        store,
                        item.node_id,
                        ref,
                        item.status,
                        timeout=item.timeout,
                        suppress_select=True,
                    )
                except Exception as exc:
                    item.state = "failed"
                    item.error = f"제출 실패: {exc}"
                    batch.failed_count += 1
                    emit_progress(item, "FAILED")
                    if stop_on_failure:
                        break
                    continue

                item.run_id = run.id
                with self._batch_lock:
                    control["current_run_id"] = run.id

                item.state = "running"
                emit_progress(item, f"RUNNING {item.status.spec.id}")

                run_control = self._controls.get(run.id)
                run_thread = run_control["thread"] if run_control else None
                while run_thread and run_thread.is_alive():
                    if control["cancel"].is_set():
                        self.cancel_native(run.id)
                        run_thread.join(timeout=3.0)
                        break
                    run_thread.join(timeout=0.05)

                item.duration_sec = time.monotonic() - t_item_0
                with self._batch_lock:
                    control["current_run_id"] = None

                final_run = self.native_snapshot(run.id)
                run_control = self._controls.get(run.id)
                cleanup_failed = bool(run_control and run_control.get("cleanup_failed"))

                if run_thread and run_thread.is_alive():
                    item.state = "failed"
                    item.error = "워커 스레드가 취소 대기 시간 내에 종료되지 않았습니다."
                    batch.failed_count += 1
                elif cleanup_failed:
                    item.state = "failed"
                    item.error = (final_run.error if final_run else "") or "소유 프로세스 정리 확인 실패"
                    batch.failed_count += 1
                elif final_run is None:
                    item.state = "failed"
                    item.error = "실행 스냅샷을 찾을 수 없습니다."
                    batch.failed_count += 1
                elif final_run.state == "cancelled" or control["cancel"].is_set():
                    item.state = "cancelled"
                    item.error = final_run.error or "사용자가 취소했습니다."
                    batch.cancelled_count += 1
                elif final_run.state == "completed":
                    item.state = "completed"
                    batch.completed_count += 1
                else:
                    item.state = "failed"
                    item.error = final_run.error or f"종료 코드 {final_run.returncode}"
                    batch.failed_count += 1

                if on_item_finished and final_run is not None:
                    try:
                        on_item_finished(item, final_run)
                    except Exception as exc:
                        item.error = (item.error + f" (on_item_finished 오류: {exc})").strip()

                if cleanup_policy and final_run is not None:
                    try:
                        cleanup_policy(item, final_run)
                    except Exception as exc:
                        item.error = (item.error + f" (cleanup_policy 오류: {exc})").strip()

                emit_progress(item, item.state.upper())

                if control["cancel"].is_set():
                    for rem_idx in range(idx + 1, len(batch.items)):
                        rem_item = batch.items[rem_idx]
                        rem_item.state = "cancelled"
                        rem_item.error = "사용자가 배치를 취소했습니다."
                        batch.cancelled_count += 1
                    break

                if item.state == "failed" and stop_on_failure:
                    break
        finally:
            batch.finished_at = utc_now()
            if control["cancel"].is_set() or batch.cancelled_count == total:
                batch.state = "cancelled"
            elif control["stop"].is_set():
                batch.state = "stopped"
            elif (stop_on_failure and batch.failed_count > 0) or (batch.failed_count == total and total > 0) or (batch.completed_count + batch.cancelled_count < total and not control["cancel"].is_set()):
                batch.state = "failed"
            else:
                batch.state = "completed"
            emit_progress(None, "DONE")
            if on_batch_finished:
                try:
                    on_batch_finished(copy.deepcopy(batch))
                except Exception:
                    pass

    def _retry_owned_cleanup(self, deadline):
        with self._native_lock:
            operations = tuple(self._operations.items())
            native = tuple(self._controls.items())
            for identifier, control in (*native, *operations):
                if not control["cleanup_failed"] or control["thread"] is not None and control["thread"].is_alive():
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    if control["process"] is not None:
                        _finish_owned(control, cancel=True, term_grace=5,
                                      wait_timeout=min(5, remaining / 2), confirm_tree=True)
                        control["process"] = None
                    derived = "operation_lock" in control
                    if derived:
                        control["operation_lock"].release()
                        receipt = {**control["receipt"], "cleanup_failed": False}
                        path = control["folder"] / "operation.json"
                        atomic_json(path, receipt)
                    try:
                        control["lease"].release()
                    except Exception:
                        if derived and control["lease"].is_locked:
                            atomic_json(path, control["receipt"])
                        raise
                    if derived:
                        control["receipt"].update(receipt)
                except Exception:
                    continue
                control["cleanup_failed"] = False
                if "operation_lock" in control:
                    self._operations.pop(identifier, None)

    def close(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._batch_lock:
            for b_id, b_ctrl in self._batch_controls.items():
                b_ctrl["cancel"].set()
                if b_ctrl.get("current_run_id"):
                    self.cancel_native(b_ctrl["current_run_id"])
            batch_threads = [b_ctrl["thread"] for b_ctrl in self._batch_controls.values() if b_ctrl.get("thread") is not None]
        with self._native_lock:
            self._closed = True
            self._retry_owned_cleanup(deadline)
            for run_id, control in self._controls.items():
                if self._native[run_id].state not in TERMINAL_STATES or self._native[run_id].parse_state == "reading":
                    control["cancel"].set()
            threads = [control["thread"] for control in self._controls.values() if control["thread"] is not None]
            for operation_id in self._operations:
                self.cancel_operation(operation_id)
            threads.extend(control["thread"] for control in self._operations.values())
        all_threads = threads + batch_threads
        for thread in all_threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._native_lock:
            return not any(thread.is_alive() for thread in all_threads) and not any(
                c["cleanup_failed"] or c['lease'].is_locked
                for c in itertools.chain(self._controls.values(), self._operations.values()))

    def launch(self, request: LaunchRequest) -> LaunchRecord:
        """Retain this GUI process; creation never means calculation success."""
        record = LaunchRecord(next(self._ids), request)
        self.launches[record.id] = record
        try:
            if needs_external_gate(request.argv):
                record.process = _launch_bundled_external(request)
            else:
                record.process = subprocess.Popen(
                    request.argv, cwd=request.cwd, env=request.env, shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
        except _ExternalLaunchError as exc:
            record.state, record.error = "failed", str(exc)
        except Exception as exc:
            record.state, record.error = "failed", f"{type(exc).__name__}: {exc}"
        return record

    def submit(
        self,
        converter: SolverConverter,
        model: StructuralModel,
        workdir: str | Path,
    ) -> Job:
        job = Job(id=next(self._ids), solver_id=converter.id, workdir=Path(workdir))
        self.jobs[job.id] = job
        job._set("preparing")
        try:
            job.workdir.mkdir(parents=True, exist_ok=True)
            issues = validate_model(model) + converter.validate(model)
            errors = [str(issue) for issue in issues if issue.severity == "error"]
            if errors:
                job.result = ResultSet(
                    solver_id=converter.id, success=False,
                    log_tail="\n".join(errors)[-4000:], validation_issues=errors,
                )
                (job.workdir / "job.log").write_text("\n".join(errors), encoding="utf-8")
                job.result.log_path = str(job.workdir / "job.log")
                job._set("failed")
                return job
            deck = converter.write_input(model, job.workdir)
            job._set("running")
            job.result = converter.run(model, deck, job.workdir)
            if job.result.log_path is None:
                log_path = job.workdir / "job.log"
                log_path.write_text(job.result.log_tail, encoding="utf-8")
                job.result.log_path = str(log_path)
            job._set("succeeded" if job.result.success else "failed")
        except Exception as exc:  # preparation, execution and reading all terminate
            detail = traceback.format_exc()
            log_path = job.workdir / "job.log"
            try:
                with log_path.open("a", encoding="utf-8") as log:
                    log.write("\n" + detail)
                saved_path = str(log_path)
            except OSError:
                saved_path = None
            job.result = ResultSet(
                solver_id=converter.id, success=False,
                log_tail=f"{type(exc).__name__}: {exc}\n{detail}"[-4000:],
                log_path=saved_path,
            )
            job._set("failed")
        return job

    def get(self, job_id: int) -> Job:
        return self.jobs[job_id]
