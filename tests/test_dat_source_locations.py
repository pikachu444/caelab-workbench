"""A DAT row must come from the attached bytes and the exact delivered set selection."""
from copy import deepcopy
import json
import shutil

import pytest

from caelab.native import result_adapters as adapters, results
from caelab.result_readers import ResultError
from caelab.solvers.calculix import parse_dat
from test_assist_dat_totals import _case, _dispatch, _LAST, _sha, _total


def _pin(case):
    totals = _dispatch(case).dat_totals(check=lambda: None)
    assert totals["status"] == "verified", totals
    return json.loads(json.dumps(totals, sort_keys=True))


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_final_occurrence_preserves_dat_coordinates_and_exact_axis_tokens(tmp_path, newline):
    # The same set and frame occur twice, separated by a different frame.
    text = (_total("OLD", "1 2 3") + _total("Left", "5 6 7") + _total("OTHER", "1 2 3", time=1)
            + _total("Left", "\t-0.000E+00  +.5146474e+01\t5.089764E+02"))
    path = tmp_path / "model.dat"
    path.write_bytes(text.replace("\n", newline).encode("ascii"))
    parsed = parse_dat(path)
    assert parsed.totals_by_set == {"LEFT": [-0.0, 5.146474, 508.9764]}
    assert parsed.total_force_rows == {
        "LEFT": {"header_line": 13, "value_line": 15,
                 "tokens": {"x": "-0.000E+00", "y": "+.5146474e+01", "z": "5.089764E+02"}}}
    # Only the separate location output may contain the new metadata.
    rows = {}
    collected = results._collect_dat(path, lambda: None, total_force_rows=rows)
    assert rows == parsed.total_force_rows
    assert collected == results._collect_dat(path, lambda: None)
    assert "total_force_rows" not in collected and "header_line" not in json.dumps(collected)
    assert collected["sets"] == {"LEFT": {"total_force": [-0.0, 5.146474, 508.9764]}}


def test_relocated_archived_dat_needs_no_live_job_or_frd_and_does_not_change_receipts(tmp_path):
    case = _case(tmp_path, frd=True)
    totals = _pin(case)
    evidence_before, totals_before = deepcopy(case.ev), deepcopy(totals)
    assert case.ev["frame_index"] == 0 and totals["frame"]["step"] == 2
    asset_root = tmp_path / "이동한 대화" / "assets"
    dest = asset_root / case.saved["stored_path"]
    dest.parent.mkdir(parents=True)
    shutil.copyfile(case.copy, dest)
    job = case.run.workdir / "job.json"
    original_job = job.read_bytes()
    case.run.workdir.rename(tmp_path / "offline")
    rows = adapters.verified_dat_rows(case.ev, asset_root, totals)
    assert list(rows) == ["SUPPORT", "LEFT", "RIGHT"]
    assert rows["LEFT"] == {"header_line": 18, "value_line": 20,
                           "tokens": {"x": "122.0444", "y": "5.146474", "z": "508.9764"}}
    lines = dest.read_text(encoding="ascii").splitlines()
    for name, row in rows.items():
        assert f"for set {name} and time" in lines[row["header_line"] - 1]
        assert lines[row["value_line"] - 1].split() == list(row["tokens"].values())
        assert {axis: float(token) for axis, token in row["tokens"].items()} == totals["sets"][name]
    assert _sha(dest) == totals["dat_sha256"]
    assert (tmp_path / "offline/job.json").read_bytes() == original_job
    assert case.ev == evidence_before and totals == totals_before


@pytest.mark.parametrize("budget", ["count", "characters"])
def test_only_the_original_bounded_selection_including_earlier_nodal_block_order(tmp_path, budget):
    # F16 is encountered first by _collect_dat's nodal-forces pass.
    text = (" forces (fx,fy,fz) for set F16 and time 2.0\n\n 11 0 0 4\n\n"
            + "".join(_total(f"F{i}", f"1 2 {i}") for i in range(35)))
    case = _case(tmp_path, text, unit_source="user" if budget == "count" else "a" * 3200)
    totals = _pin(case)
    rows = adapters.verified_dat_rows(case.ev, case.assets, totals)
    n = totals["counts"]["returned"]
    assert 0 < n <= 16 and totals["truncated"] and totals["counts"]["total"] == 35
    assert (n == 16) == (budget == "count")
    assert list(rows) == ["F16"] + [f"F{i}" for i in range(n - 1)]
    assert rows["F16"]["value_line"] == 71 and rows["F16"]["tokens"]["z"] == "16"
    # A real but undisclosed set cannot replace a delivered one, even with correct values.
    del totals["sets"]["F16"]
    totals["sets"]["F34"] = {"x": 1.0, "y": 2.0, "z": 34.0}
    with pytest.raises(ResultError):
        adapters.verified_dat_rows(case.ev, case.assets, totals)


@pytest.mark.parametrize("key,value", [
    ("sets.LEFT.x", 122.0), ("sets.LEFT.z", float("nan")), ("sets.SUPPORT.y", False),
    ("frame.step", 1), ("frame.increment", True), ("frame.value", 2),
    ("units.dimension", "length"), ("units.symbol", "kN"), ("unit_source", "unknown"),
    ("run_id", "a" * 32), ("evidence_id", "a" * 32), ("dat_sha256", "a" * 64),
    ("job_sha256", ""), ("size_bytes", 1), ("counts.valid", 1), ("truncated", 0),
    ("fit", 0), ("selection", "all"), ("quantity", "reaction"), ("source", "model.frd"),
    ("status", "unverified"), ("extra", "unexpected"),
])
def test_unverified_or_modified_delivery_never_yields_rows(tmp_path, key, value):
    case = _case(tmp_path)
    totals = _pin(case)
    obj = totals
    *keys, last = key.split(".")
    for field in keys:
        obj = obj[field]
    obj[last] = value
    with pytest.raises(ResultError):
        adapters.verified_dat_rows(case.ev, case.assets, totals)


@pytest.mark.parametrize("damage", [
    "other_evidence", "other_run", "input", "manifest", "hash", "size", "path", "role", "duplicate",
    "manual", "unit", "unit_source", "state", "summary", "missing", "same_size", "during_parse", "limit",
])
def test_only_unique_integrity_checked_attachment_is_accepted(tmp_path, monkeypatch, damage):
    case = _case(tmp_path)
    totals = _pin(case)
    evidence, item, path = case.ev, case.saved, case.copy
    if damage == "other_evidence":
        evidence["id"] = "a" * 32
    elif damage == "other_run":
        evidence["run_id"] = "a" * 32
    elif damage == "input":
        evidence["input_revision"] = "a" * 64
    elif damage == "manifest":
        evidence["input_manifest"]["artifacts"]["model.dat"] = "a" * 64
    elif damage == "hash":
        item["expected_sha256"] = "a" * 64
    elif damage == "size":
        item["size"] += 1
    elif damage == "path":
        item["stored_path"] = "../model.dat"
    elif damage == "role":
        item["role"] = "frd"
    elif damage == "duplicate":
        evidence["files"].append(deepcopy(item))
    elif damage == "manual":
        evidence["source_kind"] = "manual"
    elif damage == "unit":
        evidence["units"]["force"] = {"symbol": "N", "dimension": "length"}
    elif damage == "unit_source":
        evidence["unit_source"] = "unknown"
    elif damage == "state":
        evidence["process_state"] = "failed"
    elif damage == "summary":
        evidence["summary_text"] = evidence["summary_text"].replace("508.9764", "508.9765")
    elif damage == "missing":
        path.unlink()
    elif damage == "same_size":
        path.write_bytes(path.read_bytes().replace(b"508.9764", b"508.9765"))
    elif damage == "during_parse":
        collect = results._collect_dat

        def swap(*args, **kwargs):
            dat = collect(*args, **kwargs)
            path.write_bytes(b"changed")
            return dat

        monkeypatch.setattr(results, "_collect_dat", swap)
    else:
        monkeypatch.setattr(adapters, "_DAT_SIZE_LIMIT", path.stat().st_size)
        monkeypatch.setattr(results, "_collect_dat", lambda *a, **k: pytest.fail("late size check"))
    with pytest.raises(ResultError) as error:
        adapters.verified_dat_rows(evidence, case.assets, totals)
    if damage == "missing":
        assert error.value.availability == "source_unavailable"


@pytest.mark.parametrize("stop", [RuntimeError, TimeoutError, ValueError, OSError])
def test_archived_dat_cancellation_is_propagated(tmp_path, stop):
    case = _case(tmp_path, _LAST)
    totals = _pin(case)
    calls = 0

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 4:
            raise stop("cancelled")

    with pytest.raises(stop, match="cancelled"):
        adapters.verified_dat_rows(case.ev, case.assets, totals, check=checkpoint)
    assert calls == 4


@pytest.mark.parametrize("raw,reason", [
    (_LAST + _total("left", "1 2 3"), "INVALID_DAT"),
    (_LAST + " S T E P 3\n INCREMENT 1\n", "INCOMPLETE_DAT"),
    (_LAST.rstrip(), "INCOMPLETE_DAT"),
    (_LAST.replace("fx,fy,fz", "fz,fy,fx"), "UNSUPPORTED_DAT"),
    (_LAST.replace("122.0444", "\v122.0444"), "INVALID_DAT"),
    (_LAST + _total("LATE", "0 0 nan"), "INVALID_DAT"),
    (_LAST + " displacements (vx,vy,vz) for set NEW and time 3.0\n\n 42 1 2 3\n", "MISSING_TOTAL_FORCE"),
])
def test_even_matching_bytes_cannot_grant_ambiguous_or_earlier_rows(tmp_path, raw, reason):
    candidate = _pin(_case(tmp_path / "sound", _LAST))
    case = _case(tmp_path / "ambiguous", raw)
    candidate.update(evidence_id=case.ev["id"], dat_sha256=case.saved["sha256"], size_bytes=case.saved["size"],
                     job_sha256=_sha(case.run.workdir / "job.json"))
    with pytest.raises(ResultError) as err:
        adapters.verified_dat_rows(case.ev, case.assets, candidate)
    assert err.value.code == reason
