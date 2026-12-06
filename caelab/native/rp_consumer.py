"""D22-manual OpenCourantRP staging handoff, optional launch, and receipt polling."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any
import uuid

from ..artifact_refs import canonical_json_bytes, validate_relative_artifact_path
from .. import connections

__all__ = [
    "discover_rp_staging_files",
    "launch_rp_handoff",
    "opencourant_rp_status",
    "poll_rp_receipt",
    "prepare_rp_handoff",
]

_LAUNCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ANIM_VTK_RE = re.compile(r"^.*A\d{3,}\.vtk$", re.IGNORECASE)
_HISTORY_RE = re.compile(r"(T\d+(\.csv)?|\.csv)$", re.IGNORECASE)
_DECK_EXTS = {".rad", ".k", ".key", ".inp"}
_VALID_RECEIPT_STATUSES = {"pending", "running", "completed", "failed", "cancelled"}


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _strict_json_loads(raw: bytes) -> Any:
    text = raw.decode("utf-8")
    if "\x00" in text:
        raise ValueError("NUL byte rejected in RP JSON payload")

    def _reject_const(c: str) -> Any:
        raise ValueError(f"Non-finite constant rejected in RP JSON payload: {c!r}")

    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate key rejected in RP JSON payload: {k!r}")
            out[k] = v
        return out

    return json.loads(text, object_pairs_hook=_no_dups, parse_constant=_reject_const)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    raw = canonical_json_bytes(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as stream:
            tmp = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_child(root: Path, candidate: Path) -> Path:
    root_resolved = root.resolve()
    cand_resolved = candidate.resolve()
    try:
        cand_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"경로가 허용된 루트 폴더를 벗어납니다: {candidate}") from exc
    return cand_resolved


def _classify_rp_role(path: Path) -> str | None:
    name = path.name
    suffix = path.suffix.lower()
    if suffix in {".vtk", ".vtu", ".pvd"} or _ANIM_VTK_RE.match(name):
        return "vtk"
    if _HISTORY_RE.search(name):
        return "history"
    if suffix in _DECK_EXTS:
        return "deck"
    if name.lower() in {"manifest.json", "result_summary.json"}:
        return "manifest"
    return None


def opencourant_rp_status(rp_exe: str | Path | None = None) -> dict[str, Any]:
    """Return honest OpenCourantRP availability without guessing or claiming unverified installs."""
    if rp_exe is not None and str(rp_exe).strip():
        candidate = Path(rp_exe).expanduser()
        invalid_reason = connections._executable_reason(candidate, connections.host_platform())
        if not invalid_reason:
            return {
                "program_id": "opencourant_rp",
                "available": True,
                "status": "설치됨",
                "executable": str(candidate.resolve()),
                "reason": f"OpenCourantRP 실행 파일 확인됨: {candidate.resolve()}",
            }
        return {
            "program_id": "opencourant_rp",
            "available": False,
            "status": "미설치",
            "executable": None,
            "reason": invalid_reason,
        }

    for item in connections.program_statuses():
        spec = getattr(item, "spec", None)
        pid = getattr(spec, "id", None) if spec is not None else item.get("id") if isinstance(item, Mapping) else None
        if pid == "opencourant_rp":
            avail = bool(getattr(item, "available", False))
            exe_path = getattr(item, "path", "") or None
            reason = getattr(item, "reason", "") or ("설치됨" if avail else "OpenCourantRP 미설치")
            return {
                "program_id": "opencourant_rp",
                "available": avail,
                "status": "설치됨" if avail else "미설치",
                "executable": exe_path,
                "reason": reason,
            }
    return {
        "program_id": "opencourant_rp",
        "available": False,
        "status": "미설치",
        "executable": None,
        "reason": "OpenCourantRP 프로그램 항목이 등록되지 않았습니다.",
    }


def discover_rp_staging_files(source: Any, *, frame_index: int | None = None) -> dict[str, Any]:
    """Inspect a NativeRun or manual staging folder for OC-ANIM-1 VTK, OC-TH4-1 history, and decks."""
    if hasattr(source, "workdir"):
        base_dir = Path(source.workdir).resolve()
        source_kind = "run"
        run_id = getattr(source, "id", None)
        solver_id = getattr(source, "solver_id", None)
        units = dict(getattr(source, "units", {}) or {})
        unit_source = getattr(source, "unit_source", None)
    else:
        base_dir = Path(source).expanduser().resolve()
        source_kind = "manual"
        run_id = None
        solver_id = None
        units = {}
        unit_source = None

    if not base_dir.is_dir():
        raise FileNotFoundError(f"후처리 전달 원본 폴더를 찾을 수 없습니다: {base_dir}")

    discovered: list[tuple[str, Path]] = []
    vtk_candidates: list[Path] = []

    def _scan_dir(scan_root: Path) -> None:
        if not scan_root.is_dir():
            return
        for entry in sorted(scan_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_symlink():
                _safe_child(scan_root, entry)
            if not entry.is_file():
                continue
            if entry.stat().st_size <= 0:
                continue
            role = _classify_rp_role(entry)
            if role == "vtk":
                vtk_candidates.append(entry)
            elif role is not None:
                discovered.append((role, entry))

    _scan_dir(base_dir)
    # Also inspect completed derived exports inside RunStore if present beside run.workdir
    if run_id:
        derived_dir = base_dir.parent / ".derived" / str(run_id)
        if derived_dir.is_dir():
            for op_folder in sorted(derived_dir.iterdir()):
                if op_folder.is_dir():
                    _scan_dir(op_folder / "artifacts")
                    _scan_dir(op_folder)

    # Sort VTK frames predictably and select single frame if frame_index given
    vtk_candidates.sort(key=lambda p: p.name.lower())
    if frame_index is not None and isinstance(frame_index, int) and 0 <= frame_index < len(vtk_candidates):
        selected_vtks = [vtk_candidates[frame_index]]
    else:
        selected_vtks = vtk_candidates

    entries = [("vtk", p) for p in selected_vtks] + discovered
    return {
        "base_dir": base_dir,
        "source_kind": source_kind,
        "run_id": run_id,
        "solver_id": solver_id,
        "units": units,
        "unit_source": unit_source,
        "files": entries,
    }


def prepare_rp_handoff(
    source: Any,
    output_root: str | Path,
    *,
    launch_id: str | None = None,
    rp_exe: str | Path | None = None,
    selected_files: Sequence[str | Path] | None = None,
    unit_system: Mapping[str, str] | None = None,
    unit_source: str | None = None,
    frame_index: int | None = None,
) -> dict[str, Any]:
    """Validate and stage immutable handoff bundle in `<output_root>/.post/<launch_id>/`."""
    out_root = Path(output_root).expanduser().resolve()
    lid = (launch_id or f"rp-{uuid.uuid4().hex[:12]}").strip()
    if not _LAUNCH_ID_RE.fullmatch(lid):
        raise ValueError(f"유효하지 않은 launch_id 형식입니다: {lid!r}")

    info = discover_rp_staging_files(source, frame_index=frame_index)
    base_dir: Path = info["base_dir"]

    if selected_files is not None:
        chosen: list[tuple[str, Path]] = []
        for raw_item in selected_files:
            p = Path(raw_item).expanduser()
            resolved = _safe_child(base_dir, p if p.is_absolute() else base_dir / p)
            if not resolved.is_file() or resolved.stat().st_size <= 0:
                raise ValueError(f"비어 있거나 존재하지 않는 파일입니다: {resolved}")
            role = _classify_rp_role(resolved) or "other"
            chosen.append((role, resolved))
    else:
        chosen = info["files"]

    staged_inputs = [(role, p) for role, p in chosen if role in {"vtk", "history", "deck", "other"}]
    if not staged_inputs:
        raise ValueError(
            "OpenCourantRP로 내보낼 유효한 VTK(OC-ANIM-1), 이력(OC-TH4-1/CSV), 또는 입력 덱 파일이 없습니다."
        )

    launch_dir = (out_root / ".post" / lid).resolve()
    if launch_dir.exists():
        raise ValueError(f"이미 존재하는 launch_id 전달 폴더입니다(덮어쓰기 금지): {lid!r}")
    handoff_dir = launch_dir / "handoff"
    artifacts_dir = handoff_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=False)

    copied_entries: list[dict[str, Any]] = []
    used_names_cf: set[str] = set()
    for role, src_path in chosen:
        rel_name = src_path.name
        target_name = rel_name
        suffix_idx = 1
        while target_name.casefold() in used_names_cf:
            target_name = f"{suffix_idx:02d}_{rel_name}"
            suffix_idx += 1
        used_names_cf.add(target_name.casefold())
        dest = (artifacts_dir / target_name).resolve()
        _safe_child(artifacts_dir, dest)
        shutil.copy2(src_path, dest)
        rel_posix = f"handoff/artifacts/{target_name}"
        validate_relative_artifact_path(rel_posix, root=launch_dir)
        copied_entries.append({
            "role": role,
            "source_name": src_path.name,
            "relative_path": rel_posix,
            "sha256": _sha256_file(dest),
            "size": dest.stat().st_size,
        })

    units = dict(unit_system) if unit_system is not None else info["units"]
    resolved_unit_source = unit_source or info["unit_source"] or ("declared" if units else "unknown")
    rp_conn = opencourant_rp_status(rp_exe)
    handoff_file = launch_dir / "handoff.json"
    receipt_file = launch_dir / "receipt.json"

    manifest = {
        "schema": "caelab.rp_handoff.v1",
        "schema_version": 1,
        "launch_id": lid,
        "created_at": _utc_now(),
        "handoff_relative_dir": f".post/{lid}",
        "source_kind": info["source_kind"],
        "run_id": info["run_id"],
        "solver_id": info["solver_id"],
        "frame_index": frame_index,
        "units": units,
        "unit_source": resolved_unit_source,
        "files": copied_entries,
        "receipt_relative_path": "receipt.json",
        "rp_connection": {
            "program_id": rp_conn["program_id"],
            "available": rp_conn["available"],
            "status": rp_conn["status"],
        },
        "command_template": [
            "--post-only",
            "--handoff",
            "handoff.json",
            "--receipt",
            "receipt.json",
        ],
    }
    _atomic_write_json(handoff_file, manifest)

    return {
        "launch_id": lid,
        "handoff_dir": launch_dir,
        "handoff_file": handoff_file,
        "receipt_file": receipt_file,
        "manifest": manifest,
        "copied_count": len(copied_entries),
        "rp_available": rp_conn["available"],
        "rp_status": rp_conn["status"],
        "rp_reason": rp_conn["reason"],
        "executable": rp_conn["executable"],
    }


def launch_rp_handoff(
    handoff_result: Mapping[str, Any],
    *,
    rp_exe: str | Path | None = None,
    spawn: bool = True,
) -> dict[str, Any]:
    """Launch OpenCourantRP consumer when installed, or report missing slot cleanly."""
    conn = opencourant_rp_status(rp_exe or handoff_result.get("executable"))
    handoff_file = Path(handoff_result["handoff_file"]).resolve()
    receipt_file = Path(handoff_result["receipt_file"]).resolve()
    launch_dir = handoff_file.parent
    if not handoff_file.is_file():
        return {
            "launched": False,
            "status": "error",
            "rp_status": conn["status"],
            "reason": f"전달 매니페스트(handoff.json)가 없습니다: {handoff_file}",
            "handoff_file": str(handoff_file),
        }
    if not conn["available"] or not conn["executable"]:
        return {
            "launched": False,
            "status": "unavailable",
            "rp_status": "미설치",
            "reason": (
                f"{conn['reason']} 준비된 전달 폴더(.post/{handoff_result['launch_id']})는 그대로 유지됩니다."
            ),
            "handoff_file": str(handoff_file),
        }

    cmd = [
        conn["executable"],
        "--post-only",
        "--handoff",
        str(handoff_file),
        "--receipt",
        str(receipt_file),
    ]
    if not spawn:
        return {
            "launched": False,
            "status": "ready",
            "rp_status": "설치됨",
            "command": cmd,
            "executable": conn["executable"],
            "handoff_file": str(handoff_file),
            "receipt_file": str(receipt_file),
        }
    proc = subprocess.Popen(cmd, cwd=str(launch_dir), shell=False)
    return {
        "launched": True,
        "status": "running",
        "rp_status": "설치됨",
        "pid": proc.pid,
        "command": cmd,
        "executable": conn["executable"],
        "handoff_file": str(handoff_file),
        "receipt_file": str(receipt_file),
    }


def poll_rp_receipt(
    receipt_path: str | Path,
    *,
    handoff_root: str | Path | None = None,
) -> dict[str, Any]:
    """Poll and strictly validate OpenCourantRP receipt.json when written."""
    target = Path(receipt_path).expanduser().resolve()
    if not target.is_file():
        return {"status": "pending", "receipt": None, "error": None}
    try:
        payload = _strict_json_loads(target.read_bytes())
    except Exception as exc:
        return {"status": "invalid", "receipt": None, "error": f"receipt.json 손상: {exc}"}
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        return {"status": "invalid", "receipt": None, "error": "지원하지 않는 receipt.json 스키마입니다."}
    status = payload.get("status")
    if status not in _VALID_RECEIPT_STATUSES:
        return {"status": "invalid", "receipt": None, "error": f"잘못된 receipt status: {status!r}"}

    root = Path(handoff_root).expanduser().resolve() if handoff_root is not None else target.parent
    outputs = payload.get("outputs", [])
    if outputs is not None:
        if not isinstance(outputs, list):
            return {"status": "invalid", "receipt": None, "error": "receipt.outputs는 목록이어야 합니다."}
        for item in outputs:
            rel = item.get("relative_path") if isinstance(item, Mapping) else item
            if not isinstance(rel, str):
                return {"status": "invalid", "receipt": None, "error": "receipt.outputs 항목이 문자열 또는 객체가 아닙니다."}
            try:
                validate_relative_artifact_path(rel, root=root)
            except ValueError as exc:
                return {"status": "invalid", "receipt": None, "error": f"허용되지 않은 receipt 출력 경로: {exc}"}
    return {"status": status, "receipt": payload, "error": payload.get("error")}
