"""A displacement citation is a frozen native scalar, not the model's prose."""
from copy import deepcopy
import hashlib
import shutil
import uuid

import pytest

from caelab.assist import numeric_citations as citations
from caelab.native import result_adapters
from test_assist_numeric_projection import _case, _dispatcher, _one


@pytest.fixture
def sample(tmp_path):
    case = _case(tmp_path)
    dispatcher = _dispatcher(case)
    result = _one(dispatcher, component="Y", operator="values")
    projection = dispatcher.take_numeric_projection(result)
    options = dict(request_context_hash="a" * 64, role_policy_sha256=dispatcher.role_policy.policy_sha256,
                   evidence=case.ev)
    return case, result, projection, options


def _build(sample, **kw):
    case, result, projection, options = sample
    return citations.build_record(case.assets, tool_result=result, projection=projection, **options, **kw)


def test_reopen_saved_displacement_without_run_or_network(sample, tmp_path, monkeypatch):
    case, result, projection, options = sample
    record, text = _build(sample)
    assert _build(sample) == (record, text)
    assert uuid.UUID(record["citation_id"]).version == 5
    source = record["source"]
    assert source["locator"] == {
        "artifact_id": source["numeric_result_ref"]["id"], "json_pointer": "/values/0",
        "index": None, "shape": None, "dtype": None, "mask_ref": None,
    }
    assert source["scalar_value"] == 8 and source["unit"] == "mm"
    assert source["source_result_ref"] == projection[1].to_dict()
    assert text.encode("utf8") == (case.assets / record["display_ref"]["path"]).read_bytes()
    assert "node=40" in text and "DISP Y (global) = 8.0 mm" in text and "step=2" in text
    assert str(case.store.root) not in text
    copy = tmp_path / "분리한 대화" / "assets"
    shutil.copytree(case.assets, copy)
    case.workdir.rename(case.workdir.with_name("offline"))
    monkeypatch.setattr(citations, "attached_run_store", lambda *a, **k: pytest.fail("live lookup on reopen"))
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in copy.rglob("*") if p.is_file()}
    assert citations.resolve_record(copy, record, **options) == (text, result.to_dict())
    assert {p: hashlib.sha256(p.read_bytes()).digest() for p in copy.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("key,value", [
    ("scalar_value", True), ("scalar_value", 9.0), ("unit", "m"), ("operator", "max"),
    ("truncated", 0), ("counts", {"valid": True, "total": 1}), ("projection_id", "other"),
])
def test_changed_numeric_source_even_with_recomputed_id(sample, key, value):
    record, _ = _build(sample)
    record["source"][key] = value
    record.pop("citation_id")
    digest = citations.canonical_sha256(record, exclude_keys=())
    record["citation_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"caelab/citation/v1/{digest}"))
    with pytest.raises(ValueError):
        citations.resolve_record(sample[0].assets, record, **sample[3])


@pytest.mark.parametrize("item", ["tool_result_ref", "numeric_result_ref", "display_ref", "locator",
                                  "context", "policy", "evidence", "frame", "path"])
def test_reject_modified_or_transplanted_records(sample, item):
    case, _, _, options = sample
    record, _ = _build(sample)
    options = deepcopy(options)
    if item == "locator":
        record["source"]["locator"]["json_pointer"] = "/values/00"
    elif item in ("context", "policy"):
        options["request_context_hash" if item == "context" else "role_policy_sha256"] = "b" * 64
    elif item == "evidence":
        options["evidence"]["id"] = "0" * 32
    elif item == "frame":
        options["evidence"]["frame_index"] = 0
    elif item == "path":
        record["source"]["numeric_result_ref"]["path"] = "../other.json"
    else:
        ref = (record if item == "display_ref" else record["source"])[item]
        path = case.assets / ref["path"]
        body = path.read_bytes()
        path.write_bytes(body[:-1] + bytes([body[-1] ^ 1]))
    with pytest.raises(ValueError):
        citations.resolve_record(case.assets, record, **options)


@pytest.mark.parametrize("key,value", [
    ("validity", [1]), ("values", [8.00000001]), ("component", "X"), ("entity_ids", [90]),
    ("frame_index", True), ("operator", "max"), ("offset", 1),
])
def test_tool_and_projection_must_represent_exactly_the_same_read(sample, key, value):
    sample[1].data[key] = value
    with pytest.raises(ValueError):
        _build(sample)
    assert not (sample[0].assets / "numeric").exists()


def test_pre_cancel_does_not_write_or_read_source(sample, monkeypatch):
    def cancel():
        raise InterruptedError("stop")

    monkeypatch.setattr(result_adapters, "freeze_displacement_source", lambda *a, **k: pytest.fail("read"))
    with pytest.raises(InterruptedError):
        _build(sample, check_cancelled=cancel)
    assert not (sample[0].assets / "numeric").exists()
