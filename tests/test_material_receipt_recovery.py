"""D19. A lost reply is never permission to issue a second material edit."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4

import pytest

from caelab.materials import CalibrationStudyService
from caelab.materials import prep_live
from caelab.materials.registry import MaterialStudyError
from test_project_v4_d18 import _seed_elastic_study, _write_uniaxial_csv


class _Prep:
    """In-memory socket with Prep's cache-before-dispatch, stale-handle guard and Undo revision."""

    def __init__(self):
        self.descriptor = {
            "format": prep_live.DESCRIPTOR_FORMAT, "version": prep_live.PROTOCOL_VERSION,
            "host": "127.0.0.1", "port": 43123, "token": "private-token", "server_id": str(uuid4()),
        }
        self.server_id = self.descriptor["server_id"]
        self.handle = {"document_id": "doc", "document_epoch": "epoch", "revision": 0}
        self.target = {"document_id": "doc", "resource_id": "include", "object_id": "steel",
                       "kind": "rad-card", "native_scope": "/MAT/LAW1/7"}
        self.commits = []
        self.cache = {}
        self.commands = 0
        self.describes = 0
        self.drop = True
        self.deliver = True
        self.refusal = None
        self.noop = False

    def connect(self, address, timeout):
        assert address == (self.descriptor["host"], self.descriptor["port"])
        return nullcontext(self)

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        req = json.loads(data)
        assert req.pop("token") == self.descriptor["token"]
        key, method, params = req["id"], req["method"], req["params"]
        if method == "document.describe":
            self.describes += 1
            reply = {"result": {"handle": self.handle, "server_id": self.server_id}}
        elif method == "material.prepare_apply":
            card = params["target"]["object_id"]
            self.digest = params["evaluation_digest"]
            self.provenance = {k: params[k] for k in prep_live.PROVENANCE_FIELDS}
            reply = {"result": {
                "plan_id": str(uuid4()), "handle": self.handle, "evaluation_digest": self.digest,
                "baseline_hashes": {card: ("b" if self.noop else "a") * 64},
                "candidate_hashes": {card: "b" * 64, "provenance": self.provenance},
                "supported": True,
            }}
        else:
            assert method == "material.commit_apply"
            self.commits.append(req)
            if not self.deliver:
                raise TimeoutError()
            if key not in self.cache:
                if self.refusal is not None:
                    self.cache[key] = {"error": self.refusal}
                elif params["handle"] != self.handle:
                    self.cache[key] = {"error": {"code": "revision_conflict"}}
                else:
                    if not self.noop:
                        self.commands += 1
                        self.handle["revision"] += 1
                    revision = self.handle["revision"]
                    self.cache[key] = {"result": {
                        "status": "committed", "reason_codes": [], "evaluation_digest": self.digest,
                        "applied_hashes": {k: v for k, v in params["candidate_hashes"].items() if k != "provenance"},
                        "provenance": dict(self.provenance),
                        "handle_after": dict(self.handle), "command_id": None if self.noop else f"epoch:{revision}",
                    }}
            if self.drop:
                self.drop = False
                self.response = b""
                return
            reply = self.cache[key]
        self.response = (json.dumps({"id": key, **reply}) + "\n").encode()

    def makefile(self, mode):
        return BytesIO(self.response)


@pytest.fixture
def live(tmp_path, monkeypatch):
    prep = _Prep()
    csv = tmp_path / "tensile.csv"
    _write_uniaxial_csv(csv)
    with CalibrationStudyService.create(tmp_path / "steel.caemat.json", name="Steel", model="A-ELA-ISO-1",
                                        adapter="1.0.0") as svc:
        _seed_elastic_study(svc, csv)
        eid = svc.evaluate({"E": 205_000., "nu": .31, "rho": 7.85e-9},
                           expected_revision=svc.snapshot().document_revision).evaluation_id
        monkeypatch.setattr(prep_live.socket, "create_connection", prep.connect)

        def prepare():
            return svc.prepare_apply(eid, {"target": prep.target, "handle": prep.handle},
                                     connection=dict(prep.descriptor), expected_revision=svc.snapshot().document_revision)
        yield prep, svc, prepare


def _unknown(svc, plan, *, recover=False, **kwargs):
    operation = svc.recover_apply_receipt if recover else svc.commit_apply
    with pytest.raises(MaterialStudyError) as error:
        operation(plan, expected_revision=svc.snapshot().document_revision, **kwargs)
    assert error.value.code == "INTEGRATION_FAILED"
    assert error.value.details["reason"] == "unknown_after_disconnect"
    assert svc.pending_apply(plan.evaluation_id) is plan
    row = svc.pending_apply_status(plan.evaluation_id)
    assert row["status"] == "unknown_after_disconnect"
    assert row["request_id"] == error.value.details["request_id"]
    assert row["plan_id"] == plan.plan_id
    assert svc.snapshot().busy_operation is None
    return row


@pytest.mark.parametrize("explicit", [False, True])
def test_lost_reply_returns_the_original_receipt_once_even_after_undo(live, explicit):
    prep, svc, prepare = live
    plan = prepare()
    row = _unknown(svc, plan)
    assert row["request_id"] == prep.commits[0]["id"]
    assert prep.commands == 1
    prep.handle["revision"] += 1  # Undo changed the live revision, not the original receipt.
    recover = svc.recover_apply_receipt if explicit else svc.commit_apply
    receipt = recover(plan, expected_revision=svc.snapshot().document_revision)
    assert receipt.command_id == "epoch:1" and receipt.handle_after["revision"] == 1
    assert prep.handle["revision"] == 2
    assert svc.pending_apply_status(plan.evaluation_id) is None
    assert svc.commit_apply(plan, expected_revision=svc.snapshot().document_revision) is receipt
    assert len(prep.commits) == 2 and prep.commits[0] == prep.commits[1]
    assert prep.commands == 1
    raw = Path(svc.snapshot().path).read_text(encoding="utf-8")
    assert "private-token" not in raw and '"port"' not in raw
    saved, = json.loads(raw)["applies"]
    assert saved["recovered"] and saved["request_id"] == row["request_id"]
    assert saved["command_id"] == receipt.command_id
    assert saved["provenance"] == dict(plan.provenance)


def test_never_replay_on_uncertain_owner_or_handle(live):
    prep, svc, prepare = live
    plan = prepare()
    _unknown(svc, plan)
    for change in ({"token": "rotated"}, {"port": 43124}, {"server_id": str(uuid4())}):
        _unknown(svc, plan, recover=True, connection={**prep.descriptor, **change})
    assert prep.describes == 0
    prep.server_id = str(uuid4())
    _unknown(svc, plan)
    prep.server_id = prep.descriptor["server_id"]
    for change in ({"revision": 0}, {"revision": True}, {"revision": "1"},
                   {"document_epoch": "other"}, {"document_id": "other"}):
        prep.handle = {**plan.handle, "revision": 1, **change}
        _unknown(svc, plan)
    assert len(prep.commits) == prep.commands == 1


def test_initial_request_never_arrived_and_unrelated_edit_is_not_a_receipt(live):
    prep, svc, prepare = live
    plan = prepare()
    prep.deliver = False
    row = _unknown(svc, plan)
    prep.deliver = True
    assert _unknown(svc, plan, recover=True) == row
    assert len(prep.commits) == 1 and prep.commands == 0
    prep.handle["revision"] = 1
    prep.drop = False
    assert _unknown(svc, plan) == row
    assert prep.commits[0] == prep.commits[1] and prep.commands == 0


def test_evicted_receipt_stays_unknown_across_reopen_without_authority(live):
    prep, svc, prepare = live
    plan = prepare()
    row = _unknown(svc, plan)
    prep.cache.clear()
    assert _unknown(svc, plan) == row
    assert prep.commands == 1 and prep.commits[0] == prep.commits[1]
    path = svc.snapshot().path
    svc.close()
    with CalibrationStudyService.open(path) as reopened:
        assert reopened.pending_apply_status(plan.evaluation_id) == row
        assert reopened.pending_apply(plan.evaluation_id) is None
        with pytest.raises(MaterialStudyError) as exc:
            reopened.commit_apply(plan, expected_revision=reopened.snapshot().document_revision)
        assert exc.value.details["reason"] == "UNBOUND_APPLY_PLAN"
        assert len(prep.commits) == 2
    raw = Path(path).read_text(encoding="utf-8")
    assert "private-token" not in raw and '"port"' not in raw and '"applies"' not in raw


def test_incomplete_or_mismatched_cache_cannot_certify_an_apply(live):
    prep, svc, prepare = live
    plan = prepare()
    row = _unknown(svc, plan)
    cached = prep.cache[row["request_id"]]
    valid = cached["result"]
    for change in (
        {"status": "failed"}, {"reason_codes": ["conflict"]}, {"command_id": "epoch:2"},
        {"command_id": None}, {"plan_id": "other"}, {"applied_hashes": {"other": "b" * 64}},
        {"applied_hashes": {"steel": "c" * 64}}, {"evaluation_digest": "0" * 64},
        {"provenance": {**valid["provenance"], "study_id": "other"}},
        {"handle_after": {**prep.handle, "document_id": "other"}},
        {"handle_after": {**prep.handle, "document_epoch": "other"}},
        {"handle_after": {**prep.handle, "revision": True}},
        {"handle_after": {**prep.handle, "revision": 2}},
        {"change": {"kind": "values", "document_id": "doc", "revision": 1, "object_ids": ["other"]}},
    ):
        cached["result"] = {**valid, **change}
        assert _unknown(svc, plan, recover=True) == row
    for key in valid:
        cached["result"] = {k: v for k, v in valid.items() if k != key}
        assert _unknown(svc, plan) == row
    assert prep.commands == 1
    assert all(r == prep.commits[0] for r in prep.commits)


def test_new_preview_after_uncertain_commit_retains_history_and_allows_noop(live):
    prep, svc, prepare = live
    plan = prepare()
    row = _unknown(svc, plan)
    prep.noop = True
    fresh = prepare()
    receipt = svc.commit_apply(fresh, expected_revision=svc.snapshot().document_revision)
    assert receipt.command_id is None
    assert svc.pending_apply_status(plan.evaluation_id) is None
    assert prep.commands == 1
    saved = json.loads(Path(svc.snapshot().path).read_text(encoding="utf-8"))
    pending, = saved["pending_applies"]
    assert pending["request_id"] == row["request_id"]
    assert pending["superseded_by"] == saved["applies"][0]["request_id"]
    assert svc.pending_apply(plan.evaluation_id, request_id=row["request_id"]) is None
    assert svc.apply_history(plan.evaluation_id) == [saved["applies"][0], pending]


def test_recovery_never_initiates_a_commit_and_stale_or_forged_plan_never_sends(live):
    prep, svc, prepare = live
    plan = prepare()
    rev = svc.snapshot().document_revision
    with pytest.raises(MaterialStudyError) as exc:
        svc.recover_apply_receipt(plan, expected_revision=rev)
    assert exc.value.details["reason"] == "NO_PENDING_COMMIT"
    with pytest.raises(MaterialStudyError):
        svc.commit_apply(replace(plan, target={"object_id": "other"}), expected_revision=rev)
    with pytest.raises(MaterialStudyError):
        svc.commit_apply(plan, expected_revision=rev, connection={**prep.descriptor, "token": "rotated"})
    assert not prep.commits and not prep.describes
    _unknown(svc, plan)
    with pytest.raises(MaterialStudyError) as exc:
        svc.recover_apply_receipt(plan, expected_revision=rev)
    assert exc.value.code == "REVISION_MISMATCH" and not prep.describes


def test_wrong_response_id_cannot_acknowledge_a_commit(live, monkeypatch):
    prep, svc, prepare = live
    prep.drop = False
    plan = prepare()
    read = prep_live._read_frame

    def wrong_id(*args):
        response = json.loads(read(*args))
        response["id"] = str(uuid4())
        return json.dumps(response).encode()

    with monkeypatch.context() as local:
        local.setattr(prep_live, "_read_frame", wrong_id)
        _unknown(svc, plan)
    assert svc.recover_apply_receipt(plan, expected_revision=svc.snapshot().document_revision).command_id == "epoch:1"
    assert prep.commands == 1 and prep.commits[0] == prep.commits[1]


def test_prep_draft_refusal_is_definite_only_on_the_initial_request(live):
    prep, svc, prepare = live
    prep.drop = False
    plan = prepare()
    prep.refusal = {"code": "draft_pending"}
    with pytest.raises(MaterialStudyError) as exc:
        svc.commit_apply(plan, expected_revision=svc.snapshot().document_revision)
    assert exc.value.details["remote_code"] == "draft_pending"
    assert svc.pending_apply_status(plan.evaluation_id) is None and prep.commands == 0

    # Neither free-form error details nor a later cache miss prove a refusal.
    prep.refusal = {"code": "internal_error", "details": {"remote_code": "draft_pending"}}
    fresh = prepare()
    row = _unknown(svc, fresh)
    prep.handle["revision"] += 1
    prep.cache.clear()
    prep.refusal = {"code": "draft_pending"}
    assert _unknown(svc, fresh) == row and prep.commands == 0


def test_opaque_revision_is_valid_for_prepare_but_cannot_prove_replay_safe(live):
    prep, svc, prepare = live
    prep.handle["revision"] = "rev-1"
    plan = prepare()
    prep.deliver = False
    _unknown(svc, plan)
    prep.deliver = True
    prep.handle["revision"] = "rev-2"
    _unknown(svc, plan, recover=True)
    assert len(prep.commits) == 1 and prep.commands == prep.describes == 0


def test_receipt_write_failure_leaves_only_the_original_request_recoverable(live, monkeypatch):
    from caelab.materials import service

    prep, svc, prepare = live
    prep.drop = False
    plan = prepare()
    write = service.atomic_json

    def full_disk(path, data):
        if data.get("applies"):
            raise OSError("full disk")
        write(path, data)

    with monkeypatch.context() as local:
        local.setattr(service, "atomic_json", full_disk)
        row = _unknown(svc, plan)
    path = Path(svc.snapshot().path)
    assert json.loads(path.read_text(encoding="utf-8"))["pending_applies"] == [row]
    receipt = svc.recover_apply_receipt(plan, expected_revision=svc.snapshot().document_revision)
    assert receipt.command_id == "epoch:1" and prep.commands == 1
    assert len(json.loads(path.read_text(encoding="utf-8"))["applies"]) == 1


def test_select_earlier_card_receipt_while_another_is_unconfirmed(live):
    prep, svc, prepare = live
    first = prepare()
    eid = first.evaluation_id
    a = _unknown(svc, first)
    prep.target.update(object_id="bolt", native_scope="/MAT/LAW1/8")
    prep.drop = True
    second = prepare()
    b = _unknown(svc, second)
    assert svc.apply_history(eid) == [b, a]
    assert svc.apply_history("other") == []
    assert svc.pending_apply(eid) is second
    assert svc.pending_apply(eid, request_id="other") is None
    assert svc.pending_apply("other", request_id=a["request_id"]) is None

    # Editing the copy neither rebinds the request nor changes the saved target.
    svc.apply_history(eid)[1]["target"]["object_id"] = "wrong"
    selected = svc.pending_apply(eid, request_id=a["request_id"])
    assert selected is first
    svc.recover_apply_receipt(selected, expected_revision=svc.snapshot().document_revision)
    assert [request["id"] for request in prep.commits] == [a["request_id"], b["request_id"], a["request_id"]]
    assert prep.commands == 2
    assert svc.pending_apply(eid, request_id=a["request_id"]) is None
    assert svc.pending_apply(eid, request_id=b["request_id"]) is second
    pending, saved = svc.apply_history(eid)
    assert pending == b and saved["request_id"] == a["request_id"]
    assert saved["target"]["object_id"] == "steel" and pending["target"]["object_id"] == "bolt"
    assert saved["status"] == "committed" and saved["command_id"] == "epoch:1"
    assert saved["handle_after"]["revision"] == 1 and prep.handle["revision"] == 2

    path = svc.snapshot().path
    svc.close()
    with CalibrationStudyService.open(path) as reopened:
        assert reopened.apply_history(eid) == [b, saved]
        assert reopened.pending_apply_status(eid) == b
        assert reopened.pending_apply(eid, request_id=b["request_id"]) is None


def test_legacy_receipt_is_readable_without_an_invented_request_id(live):
    _, svc, prepare = live
    plan = prepare()
    path = Path(svc.snapshot().path)
    svc.close()
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["applies"] = [{
        "evaluation_id": plan.evaluation_id, "plan_id": plan.plan_id, "status": "committed",
        "target": {"object_id": "steel", "connection": {"token": "old-secret"}},
        "handle_after": {**plan.handle, "revision": 1}, "command_id": "epoch:1",
        "applied_at": "2026-01-01T00:00:00+00:00",
    }]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    before = path.read_bytes()
    with CalibrationStudyService.open(path, read_only=True) as reopened:
        row, = reopened.apply_history(plan.evaluation_id)
        assert row["legacy"] and row["request_id"] is None
        assert row["requested_at"] == row["applied_at"] and row["command_id"] == "epoch:1"
        assert row["target"] == {"object_id": "steel"}
        assert reopened.pending_apply(plan.evaluation_id) is None
    assert path.read_bytes() == before
