"""Owned native execution, immutable inputs and durable selection (no FE model)."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import types

import pytest

from timeout_helpers import scaled_timeout

from caelab.connections import LaunchRequest, ProgramStatus, PROGRAMS
from caelab.native.input_snapshot import snapshot_input
from caelab.native.run_store import NativeRun, RunStore
from caelab.project import file_revision
from caelab.workbench import Workbench


def receipt_store(tmp_path):
    store = RunStore(tmp_path / "runs")
    run = NativeRun("a" * 32, "analysis-node", store.root / ("a" * 32), state="queued")
    store.write(run)
    store.select(run.node_id, run.id)
    return store, run


def test_receipt_cache_tolerates_windows_stat_fstat_ctime_difference(tmp_path, monkeypatch):
    store, run = receipt_store(tmp_path)
    store = RunStore(store.root)  # select() already verified and cached the receipt
    record = run.workdir / "job.json"
    original_fstat, original_open = os.fstat, Path.open
    opened = []
    def different_ctime(fd):
        stat = original_fstat(fd)
        # Windows can expose different ctime values through the pathname and
        # opened handle while mtime, size and file ID still describe one file.
        return types.SimpleNamespace(st_mtime_ns=stat.st_mtime_ns,
                                     st_ctime_ns=stat.st_ctime_ns + 1,
                                     st_size=stat.st_size, st_ino=stat.st_ino)
    def counted_open(path, *args, **kwargs):
        if path == record:
            opened.append(path)
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(os, "fstat", different_ctime)
    monkeypatch.setattr(Path, "open", counted_open)
    assert store.read(record).state == "queued"
    assert store.read(record).state == "queued"
    assert len(opened) == 1
    run.state, run.error = "running", "changed receipt must be read"
    store.write(run)
    current = store.read(record)
    assert current.state == "running" and current.error == run.error
    assert len(opened) == 2


@pytest.mark.parametrize("reader", ["read", "integrity", "runs"])
def test_receipt_replace_gap_reopens_actual_new_record_instead_of_cached_success(tmp_path, monkeypatch, reader):
    store, run = receipt_store(tmp_path)
    record = run.workdir / "job.json"
    assert store.read(record).state == "queued"  # old cache must not replace a failed read
    run.state, run.error = "running", "new persisted receipt"
    store.write(run)
    held = run.workdir / "held.json"
    record.rename(held)
    original_stat = Path.stat
    attempts = []
    def disappearing(path, *args, **kwargs):
        if path == record:
            attempts.append(path)
            if len(attempts) == 1:
                held.rename(record)
                raise FileNotFoundError(2, "one atomic-replace gap", str(path))
        return original_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", disappearing)
    if reader == "read":
        current = store.read(record)
    elif reader == "integrity":
        assert store.integrity_issues() == []
        current = store.read(record)
    else:
        current, = store.runs()
    assert len(attempts) >= 2
    assert current.state == "running" and current.error == "new persisted receipt"


@pytest.mark.parametrize("reader", ["selected_id", "integrity", "runs"])
def test_selected_record_replace_gap_is_not_an_unselected_or_missing_run(tmp_path, monkeypatch, reader):
    store, run = receipt_store(tmp_path)
    path = store._selection_path(run.node_id)
    held = path.with_suffix(".held")
    path.rename(held)
    original_open = Path.open
    attempts = []
    def disappearing(candidate, *args, **kwargs):
        if candidate == path:
            attempts.append(candidate)
            if len(attempts) == 1:
                held.rename(path)
                raise FileNotFoundError(2, "one selected-record replace gap", str(candidate))
        return original_open(candidate, *args, **kwargs)
    monkeypatch.setattr(Path, "open", disappearing)
    if reader == "selected_id":
        assert store.selected_id(run.node_id) == run.id
    elif reader == "integrity":
        assert store.integrity_issues() == []
    else:
        assert [item.id for item in store.runs()] == [run.id]
    assert len(attempts) >= 2


def test_record_and_selection_paths_do_not_depend_on_file_existence_prechecks_or_job_glob(tmp_path, monkeypatch):
    store, run = receipt_store(tmp_path)
    record, selected = run.workdir / "job.json", store._selection_path(run.node_id)
    original_exists, original_is_file, original_glob = Path.exists, Path.is_file, Path.glob
    monkeypatch.setattr(Path, "exists", lambda path: False if path in (record, selected) else original_exists(path))
    monkeypatch.setattr(Path, "is_file", lambda path: False if path in (record, selected) else original_is_file(path))
    monkeypatch.setattr(Path, "glob", lambda path, pattern: iter(()) if pattern == "*/job.json" else original_glob(path, pattern))
    assert store.selected_id(run.node_id) == run.id
    assert store.integrity_issues() == []
    assert [item.id for item in store.runs()] == [run.id]


@pytest.mark.parametrize("kind", ["receipt", "selection"])
def test_persistent_missing_record_has_bounded_reads_and_never_returns_cached_data(tmp_path, monkeypatch, kind):
    import caelab.native.run_store as module
    store, run = receipt_store(tmp_path)
    record = run.workdir / "job.json" if kind == "receipt" else store._selection_path(run.node_id)
    assert store.read(run.workdir / "job.json").id == run.id
    assert store.selected_id(run.node_id) == run.id
    record.unlink()
    original_read = Path.stat if kind == "receipt" else Path.open
    attempts, waits = [], []
    def missing(path, *args, **kwargs):
        if path == record:
            attempts.append(path)
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat" if kind == "receipt" else "open", missing)
    monkeypatch.setattr(module.time, "sleep", waits.append)
    with pytest.raises(FileNotFoundError):
        store.read(record) if kind == "receipt" else store.selected_id(run.node_id)
    assert len(attempts) == 5 and waits == [.01] * 4
    assert store.integrity_issues()
    with pytest.raises(ValueError):
        store.runs()


@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize("kind", ["receipt", "selection"])
@pytest.mark.parametrize("failure", ["json", "permission", "other_permission", "other_oserror"])
def test_persistent_read_errors_keep_their_failure_after_permitted_retries(tmp_path, monkeypatch, kind, failure, platform):
    import caelab.native.run_store as module
    store, run = receipt_store(tmp_path)
    record = run.workdir / "job.json" if kind == "receipt" else store._selection_path(run.node_id)
    if failure == "json":
        record.write_text("{broken JSON", encoding="utf-8")
    elif kind == "receipt":
        # A real persisted update requires an open, rather than the validated
        # unchanged-cache fast path whose metadata lookup does not read JSON.
        run.error = "new receipt requiring a fresh read"
        store.write(run)
    monkeypatch.setattr(module, "os", types.SimpleNamespace(**{**vars(os), "name": platform}))
    original_open = Path.open
    error = {"permission": PermissionError(13, "permission denied", str(record)),
             "other_permission": PermissionError(1, "different permission error", str(record)),
             "other_oserror": OSError(5, "I/O error", str(record))}.get(failure)
    attempts, waits = [], []
    def broken(path, *args, **kwargs):
        if path == record:
            attempts.append(path)
            if error is not None:
                raise error
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", broken)
    monkeypatch.setattr(module.time, "sleep", waits.append)
    with pytest.raises(json.JSONDecodeError if failure == "json" else type(error)) as raised:
        store.read(record) if kind == "receipt" else store.selected_id(run.node_id)
    if error is not None:
        assert raised.value is error
    retried = platform == "nt" and failure == "permission"
    assert len(attempts) == (5 if retried else 1)
    assert waits == ([.01] * 4 if retried else [])


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_cached_receipt_permission_lookup_error_is_not_a_cache_fallback(tmp_path, monkeypatch, platform):
    import caelab.native.run_store as module
    store, run = receipt_store(tmp_path)
    record = run.workdir / "job.json"
    assert store.read(record).id == run.id
    monkeypatch.setattr(module, "os", types.SimpleNamespace(**{**vars(os), "name": platform}))
    original_stat = Path.stat
    attempts, waits = [], []
    def denied(path, *args, **kwargs):
        if path == record:
            attempts.append(path)
            raise PermissionError(13, "receipt metadata denied", str(path))
        return original_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", denied)
    monkeypatch.setattr(module.time, "sleep", waits.append)
    with pytest.raises(PermissionError, match="metadata denied"):
        store.read(record)
    assert len(attempts) == (5 if platform == "nt" else 1)
    assert waits == ([.01] * 4 if platform == "nt" else [])


@pytest.mark.parametrize("kind", ["receipt", "selection"])
def test_windows_sharing_gap_reopens_the_new_record(tmp_path, monkeypatch, kind):
    import caelab.native.run_store as module
    store, run = receipt_store(tmp_path)
    run.state, run.error = "running", "new receipt after sharing gap"
    store.write(run)
    record = run.workdir / "job.json" if kind == "receipt" else store._selection_path(run.node_id)
    monkeypatch.setattr(module, "os", types.SimpleNamespace(**{**vars(os), "name": "nt"}))
    original_open = Path.open
    attempts, waits = [], []
    def sharing_gap(path, *args, **kwargs):
        if path == record:
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError(13, "Windows sharing violation", str(path))
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", sharing_gap)
    monkeypatch.setattr(module.time, "sleep", waits.append)
    if kind == "receipt":
        current = store.read(record)
        assert current.state == "running" and current.error == run.error
    else:
        assert store.selected_id(run.node_id) == run.id
    assert len(attempts) == 2 and waits == [.01]


def test_never_selected_node_remains_none(tmp_path):
    assert RunStore(tmp_path / "new store").selected_id("new analysis") is None


def project_with_input(tmp_path):
    wb = Workbench()
    project = wb.new_native_project("한글 프로젝트")
    node = wb.add_program_node(project, "analysis", "calculix")
    source = tmp_path / "외부 원본 공백" / "원본.inp"
    source.parent.mkdir()
    source.write_bytes(b"** any native physics\n*CONTACT PAIR,INTERACTION=FRICTION\nA,B\n")
    wb.set_node_file(project, node.id, source, units={"length": "mm"}, unit_source="user")
    wb.save_native_project(project, tmp_path / "프로젝트 공백.json")
    return wb, project, node, source


def wait_run(wb, project, run_id, timeout=10):
    end = time.monotonic() + scaled_timeout(timeout)
    while time.monotonic() < end:
        run = next(r for r in wb.native_runs(project) if r.id == run_id)
        if run.finished_at:
            return run
        time.sleep(.02)
    raise AssertionError(f"run did not terminate: {run}")


@pytest.fixture
def probe(monkeypatch):
    """Actual Python subprocess; only solver behavior/result interpretation are mocked."""
    import caelab.connections as connections
    spec = next(s for s in PROGRAMS if s.id == "calculix")
    status = ProgramStatus(spec, sys.executable, source="test probe")
    monkeypatch.setattr(Workbench, "programs", lambda self: [status])
    script = ["from pathlib import Path; print('probe output',flush=True); Path('model.frd').write_text('raw result')"]
    def request(found, workdir):
        return LaunchRequest([sys.executable, "-c", script[0]], workdir,
                             {**os.environ, "CAELAB_PROBE": "specific"}, "calculix")
    monkeypatch.setattr(connections, "calculix_run_request", request)
    def collect(path, check_cancelled=lambda: None):
        check_cancelled()
        return {"status": "readable", "frames": [], "exchange_files": [], "warnings": [], "summary": {}}
    monkeypatch.setitem(sys.modules, "caelab.native.results", types.SimpleNamespace(collect_results=collect))
    return script


def test_queued_submit_does_not_hash_on_caller_and_snapshots_are_detached(tmp_path, probe, monkeypatch):
    from caelab.native import input_snapshot
    wb, project, node, source = project_with_input(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = input_snapshot.snapshot_input
    def blocked(*args):
        entered.set()
        assert release.wait(scaled_timeout(5))
        return original(*args)
    monkeypatch.setattr(input_snapshot, "snapshot_input", blocked)
    start = time.monotonic()
    submitted = wb.submit_native(project, node.id)
    assert time.monotonic() - start < 1
    assert submitted.state == "queued"
    assert entered.wait(scaled_timeout(2))
    submitted.state = "tampered"
    assert wb.native_runs(project)[0].state == "preparing"
    release.set()
    run = wait_run(wb, project, submitted.id)
    assert run.state == "completed" and run.parse_state == "readable"
    assert (run.workdir / "source/000000.inp").read_bytes() == source.read_bytes()
    assert (run.workdir / "model.inp").read_bytes() == source.read_bytes()
    assert run.units == {"length": "mm"}
    assert run.input_revision == file_revision(source)
    assert run.snapshot["execution"]["cwd"] == str(run.workdir)
    assert "probe output" in Path(run.log_path).read_text()
    assert wb.close()


@pytest.mark.parametrize("mode", ["cancel", "timeout", "close"])
def test_owned_live_probe_terminates_and_leaves_receipt(tmp_path, probe, mode):
    probe[0] = "import time; print('started',flush=True); time.sleep(60)"
    wb, project, node, _ = project_with_input(tmp_path)
    run = wb.submit_native(project, node.id, timeout=.3 if mode == "timeout" else scaled_timeout(30))
    end = time.monotonic() + scaled_timeout(5)
    while wb.native_runs(project)[0].state != "running" and time.monotonic() < end:
        time.sleep(.01)
    if mode == "cancel":
        assert wb.cancel_native_run(run.id)
    elif mode == "close":
        assert wb.close()
    result = wait_run(wb, project, run.id)
    assert result.state == ("failed" if mode == "timeout" else "cancelled")
    assert result.returncode is not None
    assert Path(result.log_path).exists()
    assert json.loads((result.workdir / "job.json").read_text(encoding="utf-8"))["state"] == result.state
    assert wb.close()


def test_project_store_lock_prevents_other_controller_and_recovers_only_unlocked(tmp_path, probe):
    probe[0] = "import time; time.sleep(60)"
    wb, project, node, _ = project_with_input(tmp_path)
    run = wb.submit_native(project, node.id)
    other = Workbench()
    loaded = other.open_native_project(project.path)
    assert other.native_runs(loaded)[0].state != "interrupted"
    with pytest.raises(ValueError, match="다른 창"):
        other.submit_native(loaded, node.id)
    assert not other.cancel_native_run(run.id)
    with pytest.raises(ValueError, match="다른 창"):
        wb.save_native_project(project, tmp_path / "active-saveas.json")
    assert wb.close()
    store = RunStore(project.run_store)
    abandoned = NativeRun("a" * 32, node.id, store.root / ("a" * 32), state="running", pid=123456789)
    store.write(abandoned)
    new = other.open_native_project(project.path)
    recovered = next(r for r in other.native_runs(new) if r.id == abandoned.id)
    assert recovered.state == "interrupted" and "프로세스가 남아" in recovered.error


def test_save_as_copies_history_selection_and_new_runs_are_separate(tmp_path, probe):
    wb, project, node, source = project_with_input(tmp_path)
    first = wb.submit_native(project, node.id)
    wait_run(wb, project, first.id)
    wb.selected_native_run(project, node.id)
    original_path, original_store = project.path, project.run_store
    wb.save_native_project(project, tmp_path / "다른 이름.json")
    assert project.run_store != original_store
    chosen = wb.selected_native_run(project, node.id)
    assert chosen.id == first.id and chosen.workdir.parent == project.run_store
    assert Path(node.files["output"].path).parent == chosen.workdir
    second = wb.submit_native(project, node.id)
    wait_run(wb, project, second.id)
    original = Workbench().open_native_project(original_path)
    assert RunStore(original_store).selected_id(node.id) == first.id
    assert len(wb.native_runs(original)) == 1
    assert len(wb.native_runs(project)) == 2
    assert source.exists()
    assert wb.close()


def test_failed_new_selection_clears_old_output_and_marks_downstream(tmp_path, probe):
    wb, project, node, source = project_with_input(tmp_path)
    downstream = wb.add_program_node(project, "results", "paraview")
    wb.connect_nodes(project, node.id, downstream.id)
    first = wb.submit_native(project, node.id)
    wait_run(wb, project, first.id)
    wb.selected_native_run(project, node.id)
    assert node.files["output"].path.endswith("model.frd")
    probe[0] = "raise SystemExit(8)"
    second = wb.submit_native(project, node.id)
    assert "output" not in node.files
    assert downstream.state == "stale"
    failed = wait_run(wb, project, second.id)
    assert failed.state == "failed" and failed.returncode == 8
    assert wb.selected_native_run(project, node.id).id == second.id
    assert "output" not in node.files
    wb.select_native_run(project, node.id, first.id)
    assert "output" in node.files
    assert node.state == "ready"
    source.write_bytes(b"** deliberate current input")
    assert wb.selected_native_run(project, node.id).stale
    third = wb.submit_native(project, node.id)
    assert wait_run(wb, project, third.id).input_revision == file_revision(source)
    assert wb.close()


def test_upstream_change_refuses_old_deck_without_converter_gate(tmp_path, probe):
    wb, project, node, source = project_with_input(tmp_path)
    cad = wb.add_program_node(project, "geometry", "freecad")
    cadfile = source.with_suffix(".FCStd")
    cadfile.write_bytes(b"geometry")
    wb.set_node_file(project, cad.id, cadfile)
    wb.set_node_file(project, cad.id, source, role="output")
    wb.connect_nodes(project, cad.id, node.id)
    cadfile.write_bytes(b"new geometry")
    submitted = wb.submit_native(project, node.id)
    run = wait_run(wb, project, submitted.id)
    assert run.state == "failed" and "상위 파일" in run.error
    assert run.pid is None
    assert wb.close()


def test_include_snapshot_preserves_tokens_order_and_top_level_cwd(tmp_path):
    source = tmp_path / "external sources"
    source.mkdir()
    (source / "nested").mkdir()
    (source / "nested/a.inc").write_bytes(b"** inside\r\n*INCLUDE,INPUT=b.inc\r\n")
    (source / "b.inc").write_bytes(b"*CONTACT PAIR,INTERACTION=F\nA,B\n")
    root = source / "main.inp"
    outside = tmp_path / "outside.inc"
    outside.write_bytes(b"** outside")
    root.write_bytes(b'** source\r\n*INCLUDE, INPUT= "nested/a.inc" \r\n*INCLUDE,INPUT=b.inc\n*INCLUDE,INPUT=b.inc\n*INCLUDE,INPUT=../outside.inc\n*RESTART,WRITE,FREQUENCY=0\n')
    run_dir = tmp_path / "run"
    snapshot = snapshot_input(root, run_dir)
    assert len(snapshot["files"]) == 4
    assert len(snapshot["includes"]) == 5
    assert (run_dir / "source/000000.inp").read_bytes() == root.read_bytes()
    rewritten = (run_dir / "model.inp").read_bytes()
    assert b'INPUT= "includes/000001.inp" \r\n' in rewritten
    assert rewritten.count(b"INPUT=includes/000002.inp") == 2
    assert b"*CONTACT PAIR" in (run_dir / "includes/000002.inp").read_bytes()
    def expand(path, cwd):
        result = b""
        for line in path.read_bytes().splitlines(keepends=True):
            if line.startswith(b"*INCLUDE"):
                name = line.split(b"=", 1)[1].strip().strip(b'"').decode()
                result += expand(cwd / name, cwd)
            else:
                result += line
        return result
    assert expand(root, source) == expand(run_dir / "model.inp", run_dir)
    (source / "b.inc").write_bytes(b"changed")
    assert snapshot["files"][2]["original_sha256"] != file_revision(source / "b.inc")


@pytest.mark.parametrize("text,reason", [
    (b'*INCLUDE,INPUT=a b.inc\n', "공백"),
    (b'*INCLUDE,INPUT=a.inc,b.inc\n', "쉼표"),
    (b'*RESTART,READ\n', "외부/restart"),
    (b'*TEMPERATURE,FILE=other\n', "외부 파일"),
    (b'*INCLUDE,INPUT=missing.inc\n', "없습니다"),
])
def test_ambiguous_or_missing_external_input_refuses_snapshot(tmp_path, text, reason):
    root = tmp_path / "main.inp"
    root.write_bytes(text)
    with pytest.raises(ValueError, match=reason):
        snapshot_input(root, tmp_path / "run")


def test_cycle_depth_limit_and_absolute_include(tmp_path):
    root = tmp_path / "main.inp"
    root.write_text("*INCLUDE,INPUT=main.inp\n")
    with pytest.raises(ValueError, match="순환"):
        snapshot_input(root, tmp_path / "cycle")
    for index in range(11):
        (tmp_path / f"{index}.inc").write_text(f"*INCLUDE,INPUT={index + 1}.inc\n" if index < 10 else "** end")
    with pytest.raises(ValueError, match="9단계"):
        snapshot_input(tmp_path / "0.inc", tmp_path / "deep")
    snapshot_input(tmp_path / "1.inc", tmp_path / "allowed")
    root.write_text(f'*INCLUDE,INPUT="{tmp_path / "10.inc"}"\n')
    snapshot_input(root, tmp_path / "absolute")


def test_quoted_include_spaces_preserve_source_and_quote_spans(tmp_path):
    root = tmp_path / "main.inp"
    include = tmp_path / "material properties.inc"
    include.write_bytes(b"** unchanged\r\n*ELASTIC\r\n210000, 0.3\r\n")
    original = b'** deck\r\n*INCLUDE, INPUT = "material properties.inc"  \r\n'
    root.write_bytes(original)
    run_dir = tmp_path / "run with spaces"
    manifest = snapshot_input(root, run_dir)
    assert root.read_bytes() == original
    assert (run_dir / "source/000000.inp").read_bytes() == original
    assert (run_dir / "source/000001.inp").read_bytes() == include.read_bytes()
    assert (run_dir / "model.inp").read_bytes() == original.replace(
        b"material properties.inc", b"includes/000001.inp")
    assert bytes.fromhex(manifest["includes"][0]["original_token_hex"]) == b"material properties.inc"


def test_change_during_collection_refuses_start(tmp_path, monkeypatch):
    root = tmp_path / "main.inp"
    root.write_bytes(b"** first")
    original = Path.read_bytes
    def changed(path):
        data = original(path)
        if path == root:
            path.write_bytes(b"** edited while collecting")
        return data
    monkeypatch.setattr(Path, "read_bytes", changed)
    with pytest.raises(ValueError, match="변경"):
        snapshot_input(root, tmp_path / "run")


def test_child_receives_explicit_install_registry(tmp_path, monkeypatch):
    wb, project, node, _ = project_with_input(tmp_path)
    registry = tmp_path / "settings/registry.json"
    wb.registry_path = registry
    requests = []
    monkeypatch.setattr(wb.jobs, "launch", lambda request: requests.append(request) or types.SimpleNamespace(state="opened"))
    wb.open_native_analysis(project, node.id)
    assert requests[0].env["CAELAB_INSTALL_REGISTRY"] == str(registry.resolve())


def test_completed_run_tracks_upstream_and_include_changes_without_refresh(tmp_path, probe):
    wb, project, node, source = project_with_input(tmp_path)
    include = source.with_name("mesh.inc")
    include.write_bytes(b"** include")
    source.write_bytes(b"*INCLUDE,INPUT=mesh.inc\n")
    wb.set_node_file(project, node.id, source)
    cad = wb.add_program_node(project, "geometry", "freecad")
    geometry = source.with_suffix(".FCStd")
    geometry.write_bytes(b"original geometry")
    wb.set_node_file(project, cad.id, geometry)
    wb.set_node_file(project, cad.id, source, role="output")
    wb.connect_nodes(project, cad.id, node.id)
    submitted = wb.submit_native(project, node.id)
    assert not wait_run(wb, project, submitted.id).stale
    geometry.write_bytes(b"new geometry")
    assert wb.native_runs(project)[0].stale
    geometry.unlink()
    assert wb.native_runs(project)[0].stale
    assert wb.close()


def test_cancel_ends_owned_descendant_and_preserves_unrelated_process(tmp_path, probe):
    child = "from pathlib import Path\nimport time\nwhile True:\n Path('heartbeat').write_text(str(time.monotonic()))\n time.sleep(.02)\n"
    probe[0] = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(60)"
    )
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    wb, project, node, _ = project_with_input(tmp_path)
    try:
        run = wb.submit_native(project, node.id)
        heartbeat = run.workdir / "heartbeat"
        deadline = time.monotonic() + scaled_timeout(5)
        while not heartbeat.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert heartbeat.exists()
        assert wb.cancel_native_run(run.id)
        assert wait_run(wb, project, run.id).state == "cancelled"
        before = heartbeat.read_bytes()
        time.sleep(.15)
        assert heartbeat.read_bytes() == before
        assert unrelated.poll() is None
        assert wb.close()
    finally:
        wb.close()
        unrelated.terminate()
        unrelated.wait(timeout=scaled_timeout(5))


def test_parse_cancellation_and_exception_keep_distinct_solver_receipt(tmp_path, probe, monkeypatch):
    entered = threading.Event()
    def reading(path, check_cancelled):
        entered.set()
        while True:
            check_cancelled()
            time.sleep(.01)
    monkeypatch.setitem(sys.modules, "caelab.native.results", types.SimpleNamespace(collect_results=reading))
    wb, project, node, _ = project_with_input(tmp_path)
    submitted = wb.submit_native(project, node.id)
    assert entered.wait(scaled_timeout(5))
    assert wb.cancel_native_run(submitted.id)
    run = wait_run(wb, project, submitted.id)
    assert run.state == "cancelled" and run.parse_state == "failed" and run.returncode == 0
    def broken(path, check_cancelled):
        raise ValueError("bad result")
    monkeypatch.setitem(sys.modules, "caelab.native.results", types.SimpleNamespace(collect_results=broken))
    submitted = wb.submit_native(project, node.id)
    run = wait_run(wb, project, submitted.id)
    assert run.state == "completed" and run.parse_state == "failed" and run.returncode == 0
    assert "bad result" in run.error
    assert wb.close()


def test_missing_executable_is_terminal_with_log(tmp_path, monkeypatch):
    wb, project, node, _ = project_with_input(tmp_path)
    spec = next(s for s in PROGRAMS if s.id == "calculix")
    status = ProgramStatus(spec, str(tmp_path / "removed.exe"), source="explicit environment")
    monkeypatch.setattr(wb, "programs", lambda: [status])
    run = wait_run(wb, project, wb.submit_native(project, node.id).id)
    assert run.state == "failed" and run.pid is None and Path(run.log_path).is_file()
    assert wb.close()


def test_polling_does_not_hash_source_files(tmp_path, probe, monkeypatch):
    wb, project, node, source = project_with_input(tmp_path)
    submitted = wb.submit_native(project, node.id)
    wait_run(wb, project, submitted.id)
    import caelab.project as storage
    def forbidden(*args):
        raise AssertionError("hash on UI polling path")
    monkeypatch.setattr(storage, "file_revision", forbidden)
    assert wb.selected_native_run(project, node.id).state == "completed"
    source.unlink()
    assert wb.selected_native_run(project, node.id).stale
    assert wb.close()


def test_reopened_run_ignores_mount_device_change_but_detects_content_change(tmp_path, probe, monkeypatch):
    wb, project, node, source = project_with_input(tmp_path)
    cad = wb.add_program_node(project, "geometry", "freecad")
    geometry = source.with_suffix(".FCStd")
    geometry.write_bytes(b"original geometry")
    wb.set_node_file(project, cad.id, geometry)
    wb.set_node_file(project, cad.id, source, role="output")
    wb.connect_nodes(project, cad.id, node.id)
    wb.save_native_project(project)
    run = wait_run(wb, project, wb.submit_native(project, node.id).id)
    assert not run.stale and wb.close()
    # Reproduce a persisted receipt across WSL remounts: original bytes and
    # persistent metadata agree, while the saved mount device number differs.
    for item in run.snapshot["files"] + run.snapshot["prerequisites"]:
        item["stat"]["st_dev"] += 100
    RunStore(project.run_store).write(run)
    reopened_wb = Workbench()
    reopened = reopened_wb.open_native_project(project.path)
    import caelab.project as storage
    def forbidden(*args):
        raise AssertionError("hash on run polling path")
    monkeypatch.setattr(storage, "file_revision", forbidden)
    assert not reopened_wb.selected_native_run(reopened, node.id).stale
    source.write_bytes(b"** actual changed input")
    assert reopened_wb.selected_native_run(reopened, node.id).stale
    assert reopened_wb.close()


def test_os_store_lock_is_exclusive_in_another_process(tmp_path):
    store = RunStore(tmp_path / "runs")
    lease = store.lease()
    try:
        script = "from caelab.native.run_store import RunStore; import sys; RunStore(sys.argv[1]).lease()"
        result = subprocess.run([sys.executable, "-c", script, str(store.root)], capture_output=True, timeout=scaled_timeout(10))
        assert result.returncode != 0 and b"ValueError" in result.stderr
    finally:
        lease.release()


@pytest.mark.parametrize("failure", ["existing", "replace"])
def test_save_as_failure_preserves_source_and_destination_history(tmp_path, probe, monkeypatch, failure):
    wb, project, node, source = project_with_input(tmp_path)
    first = wb.submit_native(project, node.id)
    wait_run(wb, project, first.id)
    old_path, old_store = project.path, project.run_store
    old_bytes = old_path.read_bytes()
    destination = tmp_path / "copy.json"
    destination.write_bytes(b"previous destination document")
    new_store = destination.with_suffix(".runs")
    if failure == "existing":
        new_store.mkdir()
        (new_store / "keep.txt").write_bytes(b"destination history")
        expected = ValueError
    else:
        original = os.replace
        def refuse(source, target):
            if Path(target) == destination:
                raise OSError("injected document replace failure")
            return original(source, target)
        monkeypatch.setattr(os, "replace", refuse)
        expected = OSError
    with pytest.raises(expected):
        wb.save_native_project(project, destination)
    assert project.path == old_path and project.run_store == old_store
    assert old_path.read_bytes() == old_bytes
    assert destination.read_bytes() == b"previous destination document"
    assert (old_store / first.id / "job.json").is_file()
    if failure == "existing":
        assert (new_store / "keep.txt").read_bytes() == b"destination history"
    else:
        assert not new_store.exists()
    assert source.is_file() and wb.close()


def test_native_request_passes_cwd_environment_and_argv(tmp_path, monkeypatch):
    import caelab.connections as connections
    wb, project, node, _ = project_with_input(tmp_path)
    spec = next(s for s in PROGRAMS if s.id == "calculix")
    status = ProgramStatus(spec, sys.executable, source="registry", runtime_env={"CAELAB_TEST_RUNTIME": "from registry"})
    monkeypatch.setenv("CAELAB_TEST_RUNTIME", "explicit wins")
    real = connections.calculix_run_request
    script = "import json,os,sys; from pathlib import Path; print(json.dumps([sys.argv[1:],os.getcwd(),os.environ['CAELAB_TEST_RUNTIME']])); Path('model.frd').write_text('probe')"
    def request(found, workdir):
        native = real(found, workdir)
        return LaunchRequest([sys.executable, "-c", script, *native.argv[1:]], native.cwd, native.env)
    monkeypatch.setattr(wb, "programs", lambda: [status])
    monkeypatch.setattr(connections, "calculix_run_request", request)
    run = wait_run(wb, project, wb.submit_native(project, node.id).id)
    assert run.state == "completed"
    values = json.loads(Path(run.log_path).read_text().strip())
    assert values == [["-i", "model"], str(run.workdir), "explicit wins"]
    assert run.snapshot["execution"]["runtime_env_names"] == ["CAELAB_TEST_RUNTIME"]
    assert "explicit wins" not in json.dumps(run.snapshot)
    assert wb.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows pythonw standard-handle propagation')
@pytest.mark.parametrize('parent_name', ['python.exe', 'pythonw.exe'])
@pytest.mark.parametrize('returncode', [0, 7])
def test_windows_gui_parent_preserves_solver_streams_and_evidence(tmp_path, parent_name, returncode):
    """Use a real JobManager/gated child; only the solver is a console probe."""
    parent = Path(sys.executable).with_name(parent_name)
    console = Path(sys.executable).with_name('python.exe')
    if not parent.is_file() or not console.is_file():
        pytest.skip(f'Interpreter companion missing: {parent}')
    driver = tmp_path / 'stdio_driver.py'
    driver.write_text('''
import hashlib, json, os, sys, time, traceback
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, sys.argv[2])
sys.path.insert(0, str(Path(sys.argv[2]) / 'tests'))
from timeout_helpers import scaled_timeout
report = root / 'driver-report.json'
wb = None
try:
    from caelab.workbench import Workbench
    from caelab.connections import LaunchRequest, ProgramStatus, PROGRAMS
    import caelab.connections as connections
    from caelab.native.evidence import verify_evidence
    wb = Workbench()
    project = wb.new_native_project('stdio probe')
    node = wb.add_program_node(project, 'analysis', 'calculix')
    source = root / 'native.inp'
    source.write_text('*HEADING\\nstdio probe\\n')
    wb.set_node_file(project, node.id, source)
    wb.save_native_project(project, root / 'project.json')
    spec = next(item for item in PROGRAMS if item.id == 'calculix')
    status = ProgramStatus(spec, sys.argv[3], source='console probe')
    wb.programs = lambda: [status]
    probe = "import sys; print('native-stdout-marker',flush=True); print('native-stderr-marker',file=sys.stderr,flush=True); raise SystemExit(int(sys.argv[1]))"
    connections.calculix_run_request = lambda found, cwd: LaunchRequest(
        [sys.argv[3], '-c', probe, sys.argv[4]], cwd, dict(os.environ), 'calculix')
    submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(20))
    deadline = time.monotonic() + scaled_timeout(25)
    while time.monotonic() < deadline:
        run = wb.jobs.native_snapshot(submitted.id)
        if run.finished_at:
            break
        time.sleep(.02)
    else:
        raise AssertionError('Native probe did not reach a terminal receipt')
    if not wb.close():
        raise AssertionError('Owned native work did not close')
    data = Path(run.log_path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    evidence = wb.capture_native_evidence(project, node.id, root / 'assets')
    log = next(item for item in evidence['files'] if item['role'] == 'log')
    preserved = (root / 'assets' / log['stored_path']).read_bytes()
    report.write_text(json.dumps({
        'parent':sys.executable, 'state':run.state, 'returncode':run.returncode,
        'finished_at':run.finished_at, 'log':data.decode('utf-8'),
        'artifact':run.snapshot['artifacts']['job.log'], 'actual_sha256':digest,
        'evidence_sha256':log['sha256'], 'evidence_verification':log['verification'],
        'evidence_bytes_equal':preserved == data,
        'evidence_log_text':evidence['log_text'],
        'evidence_issues':verify_evidence(evidence, root / 'assets'),
    }), encoding='utf-8')
except Exception:
    report.write_text(json.dumps({'error':traceback.format_exc()}), encoding='utf-8')
    raise
finally:
    if wb is not None:
        wb.close()
''', encoding='utf-8')
    process = subprocess.run([str(parent), str(driver), str(tmp_path),
                              str(Path(__file__).resolve().parents[1]), str(console), str(returncode)],
                             capture_output=True, timeout=scaled_timeout(35), creationflags=subprocess.CREATE_NO_WINDOW)
    assert process.returncode == 0, process.stderr.decode(errors='replace')
    report = json.loads((tmp_path / 'driver-report.json').read_text(encoding='utf-8'))
    assert 'error' not in report, report.get('error')
    assert Path(report['parent']).name.lower() == parent_name
    assert report['returncode'] == returncode
    assert report['state'] == ('completed' if returncode == 0 else 'failed')
    assert report['finished_at']
    for marker in ('native-stdout-marker', 'native-stderr-marker'):
        assert marker in report['log']
        assert marker in report['evidence_log_text']
    assert report['artifact'] == report['actual_sha256'] == report['evidence_sha256']
    assert report['evidence_verification'] == 'recorded_match'
    assert report['evidence_bytes_equal'] and report['evidence_issues'] == []


def test_actual_ccx_direct_and_service_keep_physics_and_outputs(tmp_path, monkeypatch):
    """Actual configured solver, independent raw DAT comparison; no auxiliary model."""
    import shutil
    executable = os.environ.get("CAELAB_CCX") or shutil.which("ccx")
    if not executable:
        pytest.skip("Actual CalculiX executable not configured/installed")
    monkeypatch.setenv("CAELAB_CCX", executable)
    wb, project, node, source = project_with_input(tmp_path)
    mesh = b"*NODE\n1,0,0,0\n2,10,0,0\n3,0,10,0\n4,0,0,10\n*ELEMENT,TYPE=C3D4,ELSET=BODY\n1,1,2,3,4\n"
    (source.parent / "mesh.inc").write_bytes(mesh)
    deck = b"""*HEADING
native execution equivalence
*INCLUDE,INPUT=mesh.inc
*MATERIAL,NAME=MAT
*ELASTIC
210000,0.3
*SOLID SECTION,ELSET=BODY,MATERIAL=MAT
*STEP
*STATIC
*BOUNDARY
1,1,3,0
2,2,3,0
3,3,3,0
*CLOAD
4,3,-100
*NODE PRINT,NSET=NALL
U,RF
*NODE FILE
U,RF
*END STEP
"""
    mesh += b"*NSET,NSET=NALL\n1,2,3,4\n"
    (source.parent / "mesh.inc").write_bytes(mesh)
    source.write_bytes(deck)
    (source.parent / "direct.inp").write_bytes(deck)
    direct = subprocess.run([executable, "-i", "direct"], cwd=source.parent,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=scaled_timeout(30))
    assert direct.returncode == 0, direct.stdout.decode(errors="replace")
    submitted = wb.submit_native(project, node.id, timeout=scaled_timeout(30))
    run = wait_run(wb, project, submitted.id, timeout=35)
    assert run.state == "completed", run.error
    assert run.returncode == 0 and run.input_revision == file_revision(source)
    assert run.parse_state == "readable", run.error or run.result
    assert run.result["frames"] and run.result["exchange_files"]
    assert all((run.workdir / relative).is_file() for relative in run.result["exchange_files"])
    assert (run.workdir / "model.dat").read_bytes() == (source.parent / "direct.dat").read_bytes()
    assert (run.workdir / "model.frd").is_file()
    assert b"CalculiX Version" in Path(run.log_path).read_bytes()
    assert (run.workdir / "source/000000.inp").read_bytes() == deck
    assert b"*INCLUDE,INPUT=includes/000001.inp" in (run.workdir / "model.inp").read_bytes()
    (source.parent / "mesh.inc").write_bytes(mesh + b"** external change\n")
    assert wb.selected_native_run(project, node.id).stale
    assert wb.close()
