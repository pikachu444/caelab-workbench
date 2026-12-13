"""Stdlib-only client for CAELab Prep's authenticated loopback LiveServer (D18/D19)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import math
import os
from pathlib import Path
import socket
import stat
from typing import Any
from uuid import UUID, uuid4

from caelab.artifact_refs import _to_plain_json
from caelab.materials.registry import ApplyPlan, ApplyReceipt, MaterialStudyError

__all__ = [
    "DESCRIPTOR_FORMAT",
    "PROTOCOL_VERSION",
    "PROVENANCE_FIELDS",
    "PrepLiveClient",
]

DESCRIPTOR_FORMAT = "caelab-prep-live"
PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_MAX_DESCRIPTOR_BYTES = 4096

PROVENANCE_FIELDS: tuple[str, ...] = (
    "study_id",
    "evaluation_id",
    "selection_id",
    "content_revision",
    "parameter_set_sha256",
    "holdout_status",
    "source_fingerprint",
)


def _uuid_string(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, val in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = val
    return result


def _reject_constant(_value: str) -> Any:
    raise ValueError("Non-finite JSON number")


def _decode(data: bytes) -> Any:
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    _json_bytes(result)
    return result


def _read_descriptor_file(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor_fd = os.open(path, flags)
    with os.fdopen(descriptor_fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Descriptor must be a regular file")
        data = stream.read(_MAX_DESCRIPTOR_BYTES + 1)
    if len(data) > _MAX_DESCRIPTOR_BYTES:
        raise ValueError("Descriptor too large")
    return _decode(data)


def _validate_descriptor(value: Any) -> dict[str, Any]:
    required = {"format", "version", "host", "port", "token", "server_id"}
    if (
        not isinstance(value, Mapping)
        or set(value) != required
        or value.get("format") != DESCRIPTOR_FORMAT
        or type(value.get("version")) is not int
        or value.get("version") != PROTOCOL_VERSION
        or value.get("host") != "127.0.0.1"
        or type(value.get("port")) is not int
        or not 1 <= value["port"] <= 65535
        or not isinstance(value.get("token"), str)
        or not 1 <= len(value["token"]) <= 256
        or not _uuid_string(value.get("server_id"))
    ):
        raise MaterialStudyError(
            "INVALID_CONFIGURATION",
            "prep_live",
            {"reason": "INVALID_LIVE_DESCRIPTOR"},
        )
    return dict(value)


def _read_frame(stream: Any, limit: int) -> bytes:
    frame = stream.readline(limit + 1)
    if len(frame) > limit:
        raise MaterialStudyError("INTEGRATION_FAILED", "prep_live", {"reason": "LIVE_MESSAGE_TOO_LARGE"})
    if not frame or not frame.endswith(b"\n"):
        raise MaterialStudyError("INTEGRATION_FAILED", "prep_live", {"reason": "INCOMPLETE_LIVE_MESSAGE"})
    return frame[:-1]


def commit_parameters(plan: ApplyPlan) -> dict[str, Any]:
    """Bind the exact single-card preview, including Prep's nested provenance."""
    hashes = _to_plain_json(plan.candidate_hashes)
    card = plan.target.get("object_id", "card_sha256")
    if (not isinstance(card, str) or not card or card == "provenance"
            or hashes.get("provenance", plan.provenance) != plan.provenance
            or set(hashes) - {"provenance"} != {card} or set(plan.baseline_hashes) != {card}
            or any(not isinstance(sha, str) or len(sha) != 64 or set(sha) - set("0123456789abcdef")
                   for sha in (plan.baseline_hashes[card], hashes[card]))):
        raise MaterialStudyError("INTEGRATION_FAILED", "commit_apply", {"reason": "INVALID_CARD_PREVIEW"})
    params = {"plan_id": plan.plan_id, "handle": dict(plan.handle), "candidate_hashes": hashes}
    if "provenance" not in hashes:
        params["provenance"] = dict(plan.provenance)
    return params


def checked_receipt(plan: ApplyPlan, result: Mapping[str, Any]) -> ApplyReceipt:
    """Never synthesize a successful receipt from the requested values."""
    expected = _to_plain_json(plan.candidate_hashes)
    expected.pop("provenance", None)
    after, command = result.get("handle_after"), result.get("command_id")
    before = plan.handle
    if (result.get("status") != "committed" or result.get("reason_codes") != []
            or result.get("evaluation_digest") != plan.evaluation_digest
            or result.get("provenance") != dict(plan.provenance)
            or not expected or result.get("applied_hashes") != expected
            or result.get("plan_id", plan.plan_id) != plan.plan_id
            or not isinstance(after, dict) or set(after) != {"document_id", "document_epoch", "revision"}
            or any(type(after[key]) is not type(before[key]) or after[key] != before[key]
                   for key in ("document_id", "document_epoch"))):
        raise ValueError("Unconfirmed material receipt")
    revision = before["revision"]
    if command is None:
        # A legitimate no-op consumes a plan without issuing an Undo command.
        if ("command_id" not in result or after != before or type(after["revision"]) is not type(revision)
                or expected != dict(plan.baseline_hashes) or result.get("change") is not None):
            raise ValueError("Unconfirmed material no-op")
    elif (not isinstance(command, str) or not command.strip() or type(after["revision"]) is not type(revision)
          or (type(revision) is int and (after["revision"] != revision + 1
              or command != f"{before['document_epoch']}:{revision + 1}"))
          or (isinstance(revision, str) and (not after["revision"] or after["revision"] == revision))):
        raise ValueError("Unconfirmed material command")
    change = result.get("change")
    if change is not None and (
        not isinstance(change, dict) or change.get("document_id") != after["document_id"]
        or type(change.get("revision")) is not int or change["revision"] != after["revision"]
        or change.get("kind") != "values" or change.get("object_ids") != list(expected)
    ):
        raise ValueError("Unconfirmed material change")
    return ApplyReceipt(plan_id=plan.plan_id, evaluation_id=plan.evaluation_id, status=result["status"],
                        applied_hashes=result["applied_hashes"], handle_after=after, command_id=command,
                        evaluation_digest=result["evaluation_digest"], provenance=result["provenance"])


class PrepLiveClient:
    """Connects to an already-open CAELab Prep live session via loopback TCP or injected dispatcher."""

    def __init__(
        self,
        connection: str | Path | Mapping[str, Any] | Callable[[dict[str, Any]], Any],
        *,
        timeout: float = 15.0,
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number")
        self.timeout = float(timeout)
        self._dispatch: Callable[[dict[str, Any]], Any] | None = None
        self._descriptor: dict[str, Any] | None = None

        if callable(connection):
            self._dispatch = connection
            return

        try:
            if isinstance(connection, Mapping):
                raw_desc = dict(connection)
            else:
                raw_desc = _read_descriptor_file(Path(connection))
        except MaterialStudyError:
            raise
        except (OSError, ValueError, TypeError, UnicodeError) as exc:
            raise MaterialStudyError(
                "INVALID_PATH",
                "prep_live",
                {"reason": "LIVE_DESCRIPTOR_UNREADABLE", "error": str(exc)},
            ) from exc
        self._descriptor = _validate_descriptor(raw_desc)

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        stage: str = "prep_live",
    ) -> dict[str, Any]:
        req_id = str(uuid4()) if request_id is None else request_id
        payload_params = dict(params) if params is not None else {}
        if not _uuid_string(req_id) or not isinstance(method, str) or not 1 <= len(method) <= 128:
            raise MaterialStudyError("INVALID_CONFIGURATION", stage, {"reason": "INVALID_LIVE_REQUEST_ENVELOPE"})

        if self._dispatch is not None:
            try:
                res = self._dispatch({"id": req_id, "method": method, "params": payload_params})
            except MaterialStudyError:
                raise
            except Exception as exc:
                code = getattr(exc, "code", None)
                details = getattr(exc, "details", None)
                msg = getattr(exc, "message", str(exc))
                err_code = code if isinstance(code, str) and code else "INTEGRATION_FAILED"
                detail_map = dict(details) if isinstance(details, Mapping) else {}
                detail_map.setdefault("reason", msg)
                raise MaterialStudyError(err_code, stage, detail_map) from exc
            if not isinstance(res, Mapping):
                raise MaterialStudyError("INTEGRATION_FAILED", stage, {"reason": "INVALID_LIVE_RESPONSE"})
            return dict(res)

        assert self._descriptor is not None
        try:
            frame = _json_bytes(
                {
                    "id": req_id,
                    "token": self._descriptor["token"],
                    "method": method,
                    "params": payload_params,
                }
            ) + b"\n"
        except (ValueError, TypeError, UnicodeError) as exc:
            raise MaterialStudyError(
                "INVALID_CONFIGURATION", stage, {"reason": "NONFINITE_LIVE_PARAMETERS", "error": str(exc)}
            ) from exc
        if len(frame) > MAX_REQUEST_BYTES:
            raise MaterialStudyError("INVALID_CONFIGURATION", stage, {"reason": "LIVE_REQUEST_TOO_LARGE"})

        try:
            with socket.create_connection(("127.0.0.1", self._descriptor["port"]), self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(frame)
                with sock.makefile("rb") as stream:
                    response = _decode(_read_frame(stream, MAX_RESPONSE_BYTES))
        except MaterialStudyError:
            raise
        except TimeoutError as exc:
            raise MaterialStudyError(
                "INTEGRATION_FAILED",
                stage,
                {"reason": "LIVE_REQUEST_TIMEOUT", "request_id": req_id},
            ) from exc
        except OSError as exc:
            raise MaterialStudyError(
                "INTEGRATION_FAILED",
                stage,
                {"reason": "LIVE_CONNECTION_ERROR", "request_id": req_id, "error": str(exc)},
            ) from exc
        except (ValueError, TypeError, UnicodeError) as exc:
            raise MaterialStudyError(
                "INTEGRATION_FAILED",
                stage,
                {"reason": "LIVE_INVALID_JSON_RESPONSE", "error": str(exc)},
            ) from exc

        if (
            not isinstance(response, dict)
            or response.get("id") != req_id
            or set(response) not in ({"id", "result"}, {"id", "error"})
        ):
            raise MaterialStudyError("INTEGRATION_FAILED", stage, {"reason": "INVALID_LIVE_RESPONSE_ENVELOPE"})
        if "error" in response:
            err = response["error"]
            if not isinstance(err, Mapping):
                raise MaterialStudyError("INTEGRATION_FAILED", stage, {"reason": "INVALID_LIVE_ERROR_ENVELOPE"})
            remote_code = str(err.get("code") or "INTEGRATION_FAILED")
            remote_msg = str(err.get("message") or remote_code)
            remote_details = dict(err.get("details")) if isinstance(err.get("details"), Mapping) else {}
            # The response envelope decides whether the command was refused;
            # untyped diagnostic details must not override that decision.
            remote_details["remote_code"] = remote_code
            remote_details.setdefault("reason", remote_msg)
            mapped_code = (
                "UNSUPPORTED_ATOMIC_APPLY"
                if remote_code == "UNSUPPORTED_ATOMIC_APPLY"
                else "REVISION_MISMATCH"
                if remote_code in ("revision_conflict", "document_conflict", "stale_material_plan", "plan_expired", "hash_mismatch")
                else "UNSUPPORTED_UNIT"
                if remote_code in ("invalid_unit", "invalid_units", "unit_mismatch")
                else "INTEGRATION_FAILED"
            )
            raise MaterialStudyError(mapped_code, stage, remote_details, message=remote_msg)
        result = response["result"]
        if not isinstance(result, Mapping):
            raise MaterialStudyError("INTEGRATION_FAILED", stage, {"reason": "LIVE_RESULT_NOT_OBJECT"})
        return dict(result)

    def describe(self) -> dict[str, Any]:
        return self.request("document.describe", stage="prep_live.describe")

    @property
    def server_id(self) -> str | None:
        """The only public connection identity retained by a material study."""
        return self._descriptor["server_id"] if self._descriptor is not None else None

    def same_owner(self, other: PrepLiveClient) -> bool:
        if self._descriptor is None:
            return self._dispatch is other._dispatch
        # A descriptor file can be replaced in place. Compare the actual
        # endpoints and credentials in memory, never just a path or server ID.
        return self._descriptor == other._descriptor

    def can_recover_commit(self, handle: Mapping[str, Any]) -> bool:
        """A replay must be harmless even when Prep has evicted the request.

        A cache miss dispatches commit_apply as a *new* call. Only a newer
        revision of the same document makes the original handle provably stale.
        Equal revision may mean the original request never reached Prep.
        """
        if self.server_id is None or type(handle.get("revision")) is not int:
            return False
        description = self.describe()
        current = description.get("handle")
        return (description.get("server_id") == self.server_id and isinstance(current, Mapping)
                and all(type(current.get(key)) is type(handle[key])
                        and current[key] == handle[key] for key in ("document_id", "document_epoch"))
                and type(current.get("revision")) is int and current["revision"] > handle["revision"])

    def list_material_cards(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cards_res = self.request("document.cards", stage="prep_live.cards")
        raw_handle = cards_res.get("handle") if isinstance(cards_res, Mapping) else None
        if not isinstance(raw_handle, Mapping):
            desc = self.describe()
            raw_handle = desc.get("handle") if isinstance(desc.get("handle"), Mapping) else desc
        handle = {k: raw_handle[k] for k in ("document_id", "document_epoch", "revision") if k in raw_handle}
        cards_raw = cards_res.get("cards") if isinstance(cards_res, Mapping) else ()
        material_cards: list[dict[str, Any]] = []
        if isinstance(cards_raw, (list, tuple)):
            for item in cards_raw:
                if not isinstance(item, Mapping):
                    continue
                ref = item.get("ref") or item.get("target") or item
                ref_map = dict(ref) if isinstance(ref, Mapping) else {}
                native_scope = str(ref_map.get("native_scope") or "")
                keyword = str(
                    item.get("keyword")
                    or native_scope
                    or item.get("label")
                    or item.get("title")
                    or ""
                )
                label = str(item.get("label") or item.get("title") or keyword)
                group = str(item.get("group") or item.get("category") or "")
                icon = str(item.get("icon") or "")
                upper_kw = (native_scope or keyword).upper()
                if (
                    "/MAT/" in upper_kw
                    or upper_kw.startswith("MAT/")
                    or icon == "material"
                    or group.lower() in ("material", "materials")
                ):
                    material_cards.append(
                        {
                            "keyword": native_scope or keyword,
                            "label": label,
                            "ref": ref_map,
                            "raw": dict(item),
                        }
                    )
        return handle, material_cards
