"""Reopen a selected displacement without reading the original run directory."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import shutil

import pytest

from caelab.artifact_refs import NumericResultV1
from caelab.native import operations, result_adapters as adapters
from caelab.native.evidence import capture_run_evidence
from caelab.result_readers import ResultError
from test_assist_pinned_fields import _case, _dispatcher, _files, _hash, _query


def _receipt(case):
    return case.assets / case.ev["id"] / "numeric" / case.numeric.ref.source_receipt_sha256


def _sample(case, node=40):
    dispatcher = _dispatcher(case)
    result = _query(dispatcher, selection={"ids": [node]})
    assert result.status == "ok", result.error
    return dispatcher.take_numeric_projection(result)[0]


def _with_include(tmp_path):
    case = _case(tmp_path)
    work = case.workdir
    names = [("source/000000.inp", "model.inp"), ("source/000001.inp", "includes/000001.inp")]
    records = []
    for i, (original, executed) in enumerate(names):
        src, target = work / original, work / executed
        src.parent.mkdir(exist_ok=True)
        target.parent.mkdir(exist_ok=True)
        src.write_bytes(b"*INCLUDE, INPUT=fields.inp\n" if not i else b"*NODE FILE\nU\n")
        target.write_bytes(b"*INCLUDE, INPUT=includes/000001.inp\n" if not i else src.read_bytes())
        records.append({"source_copy": original, "execution_path": executed, "source_path": str(tmp_path / "missing"),
                        "original_sha256": _hash(src), "execution_sha256": _hash(target)})
    case.run.input_revision = records[0]["original_sha256"]
    sidecar = work / operations.INPUT_SNAPSHOT
    sidecar.parent.mkdir()
    snapshot = {"files": records, "input_revision": case.run.input_revision}
    sidecar.write_bytes(json.dumps(snapshot, ensure_ascii=False, indent=3).encode() + b"\r\n")
    case.run.snapshot.update(snapshot, input_snapshot={"path": operations.INPUT_SNAPSHOT, "sha256": _hash(sidecar)})
    case.store.write(case.run)
    case.ev = capture_run_evidence(case.run, case.assets, frame_index=1)
    case.numeric = _sample(case)
    return case


def _freeze(case, **kwargs):
    return adapters.freeze_displacement_source(case.store, case.ev, case.assets, case.numeric, **kwargs)


def _verify(case, **kwargs):
    return adapters.verify_archived_displacement(case.ev, case.assets, case.numeric, **kwargs)


@pytest.mark.parametrize("sidecar", [True, False])
def test_only_exact_receipts_are_added_and_relocated_queries_use_no_run_or_original_input(
        tmp_path, monkeypatch, sidecar):
    case = _with_include(tmp_path) if sidecar else _case(tmp_path)
    if not sidecar:
        case.numeric = _sample(case)
    before = _files(case.store.root)
    original = deepcopy(case.ev)
    assert _freeze(case) is None
    expected = ["job.json"] + ([operations.INPUT_SNAPSHOT] if sidecar else [])
    root = _receipt(case)
    added = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert added == set(expected)
    for relative in expected:
        saved = root / relative
        assert saved.read_bytes() == (case.workdir / relative).read_bytes()
        assert not saved.samefile(case.workdir / relative)
    frozen = _files(case.store.root)
    assert len(frozen) == len(before) + len(expected) and before.items() <= frozen.items()
    assert _freeze(case) is None and frozen == _files(case.store.root)
    assert case.ev == original
    moved = tmp_path / "독립 대화" / "assets"
    shutil.copytree(case.assets, moved)
    case.store.root.rename(tmp_path / "offline")
    case.assets = moved
    case.numeric = NumericResultV1.from_dict(json.loads(json.dumps(case.numeric.to_dict())))
    assert case.numeric.values == (6.0,)
    monkeypatch.setattr(operations, "source_record", lambda *a, **kw: pytest.fail("live run"))
    monkeypatch.setattr(adapters, "pin_evidence_vtu", lambda *a, **kw: pytest.fail("live attachment"))
    before = _files(moved)
    assert _verify(case) is None
    assert before == _files(moved)


@pytest.mark.parametrize("item", [
    "job.json", "input/snapshot.json", "source/000000.inp", "model.inp", "source/000001.inp",
    "includes/000001.inp", "model.frd", "vtu",
])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_archived_dependencies_never_fall_back_to_intact_live_files(tmp_path, item, damage):
    case = _with_include(tmp_path)
    _freeze(case)
    root = (_receipt(case) if item in ("job.json", operations.INPUT_SNAPSHOT)
            else case.assets / case.ev["id"] / "data")
    path = root / (case.paths[1] if item == "vtu" else item)
    if damage == "missing":
        path.unlink()
    else:
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises(ResultError) as error:
        _verify(case)
    assert error.value.availability == ("source_unavailable" if damage == "missing" else "corrupt")


@pytest.mark.parametrize("target", [
    "value", "mask", "node", "axis", "operator", "basis", "unit", "measure", "time", "audit", "frame",
    "other_run", "input", "summary", "unit_source", "source_ref", "swapped_artifacts", "other_evidence",
])
def test_replay_validates_the_whole_request_and_original_value(tmp_path, target):
    case = _with_include(tmp_path)
    _freeze(case)
    numeric = case.numeric.to_dict()
    ref = numeric["ref"]
    if target == "value":
        numeric["values"][0] = 3.0
    elif target == "mask":
        numeric["values"][0] = None
    elif target == "node":
        ref["selection"]["ids"] = [90]
    elif target == "axis":
        ref["component"] = "z"
    elif target == "operator":
        ref["operator"]["id"] = "max"
    elif target == "basis":
        ref["basis"]["kind"] = "element_local"
    elif target == "unit":
        ref["units"]["symbol"] = "m"
    elif target == "measure":
        ref["measure"] = "unknown"
    elif target == "time":
        numeric["operator_provenance"]["native_value"] = 1.0
    elif target == "audit":
        numeric["operator_provenance"]["entity_ids"] = [25]
    elif target == "frame":
        case.ev["frame_index"] = case.ev["requested_frame_index"] = 0
    elif target == "other_run":
        case.ev["run_id"] = "d" * 32
    elif target == "input":
        case.ev["input_revision"] = "e" * 64
    elif target == "summary":
        case.ev["summary_text"] = ""
    elif target == "unit_source":
        case.ev["unit_source"] = "unknown"
    elif target == "source_ref":
        ref["source_receipt_ref"]["path"] = "another.json"
    elif target == "swapped_artifacts":
        ref["source_artifacts"].reverse()
    else:
        case.ev["id"] = "e" * 32
    case.numeric = NumericResultV1.from_dict(numeric)
    with pytest.raises(ResultError):
        _verify(case)


@pytest.mark.parametrize("failure", [
    "changed", "missing", "different_value", "unsafe_owner", "wrong_role", "frd", "vtu", "include",
])
def test_a_failed_freeze_does_not_publish_untrusted_receipts(tmp_path, failure):
    case = _with_include(tmp_path)
    if failure == "changed":
        (case.workdir / "job.json").write_bytes(b"{}")
    elif failure == "missing":
        (case.workdir / operations.INPUT_SNAPSHOT).unlink()
    elif failure == "different_value":
        case.numeric = replace(case.numeric, values=(9.0,))
    elif failure == "unsafe_owner":
        case.ev["id"] = "../other"
    elif failure in ("frd", "vtu", "include"):
        path = {"frd": "model.frd", "vtu": case.paths[1], "include": "includes/000001.inp"}[failure]
        (case.workdir / path).write_bytes(b"changed after dispatch")
    else:
        next(f for f in case.ev["files"] if f["role"] == "include")["role"] = "log"
    before = _files(tmp_path)
    with pytest.raises(ResultError):
        _freeze(case)
    assert before == _files(tmp_path)


def test_no_replacement_or_repair_of_existing_receipt_and_no_hard_link_to_job(tmp_path):
    case = _with_include(tmp_path)
    _freeze(case)
    target = _receipt(case) / "job.json"
    target.write_bytes(b"changed")
    with pytest.raises(ResultError):
        _freeze(case)
    assert target.read_bytes() == b"changed"
    target.unlink()
    target.hardlink_to(case.workdir / "job.json")
    with pytest.raises(ResultError):
        _freeze(case)


@pytest.mark.parametrize("location", ["parent", "asset_root", "destination", "input"])
def test_reparse_points_are_rejected_even_above_the_attachment(tmp_path, monkeypatch, location):
    case = _with_include(tmp_path)
    _freeze(case)
    suspect = {"parent": case.assets.parent, "asset_root": case.assets, "destination": _receipt(case).parent,
               "input": case.assets / case.ev["id"] / "data" / "includes"}[location]
    # Exercise the OS link check on machines where creating symlinks is restricted.
    original = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == suspect or original(p))
    for action in (_freeze, _verify):
        with pytest.raises(ResultError) as error:
            action(case)
        assert error.value.code == "PATH_ESCAPE"


@pytest.mark.parametrize("stop", [RuntimeError, TimeoutError, OSError, ValueError])
def test_stop_propagates_during_verification_and_writes_no_receipts(tmp_path, stop):
    case = _with_include(tmp_path)
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls == 4:
            raise stop("cancelled")

    with pytest.raises(stop, match="cancelled"):
        _freeze(case, check=cancel)
    assert not _receipt(case).exists()
    _freeze(case)
    calls = 0
    with pytest.raises(stop, match="cancelled"):
        _verify(case, check=cancel)
