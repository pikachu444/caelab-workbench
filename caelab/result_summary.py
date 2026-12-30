"""Result summaries — the evidence base for discussion.

The discussion program (the workbench's second half) reasons over
what actually ran: solver, success, headline numbers, verification
state, and the tail of the solver log. This module turns a ResultSet
into that compact, solver-neutral summary. It never invents values:
numbers come from the parsed solver output only.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from numbers import Integral, Real
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .solvers.base import ResultSet

NUMERICAL_STATES = ("not_run", "valid", "invalid_nan", "invalid_inf", "missing")
DEFAULT_NONFINITE_LOCATION_LIMIT = 64


@dataclass
class NonfiniteAudit:
    nan_count: int = 0
    inf_count: int = 0
    locations: list[dict[str, str]] = field(default_factory=list)
    truncated: bool = False

    @property
    def has_nan(self) -> bool:
        return self.nan_count > 0

    @property
    def has_inf(self) -> bool:
        return self.inf_count > 0

    @property
    def total_count(self) -> int:
        return self.nan_count + self.inf_count

    def record(self, path: str, kind: str, *, count: int = 1,
               max_locations: int = DEFAULT_NONFINITE_LOCATION_LIMIT) -> None:
        if kind in ("nan", "nonfinite_unknown"):
            self.nan_count += count
        else:
            self.inf_count += count
        if len(self.locations) < max_locations:
            self.locations.append({"path": path or "$", "kind": kind})
        else:
            self.truncated = True

    def to_dict(self) -> dict:
        return {"nan_count": self.nan_count, "inf_count": self.inf_count,
                "locations": [dict(item) for item in self.locations], "truncated": self.truncated}


def _count(value) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def merge_nonfinite_audits(*audits, max_locations: int = DEFAULT_NONFINITE_LOCATION_LIMIT) -> NonfiniteAudit:
    merged = NonfiniteAudit()
    for source in audits:
        if isinstance(source, NonfiniteAudit):
            source = vars(source)
        if not isinstance(source, Mapping):
            continue
        merged.nan_count += _count(source.get("nan_count"))
        merged.inf_count += _count(source.get("inf_count"))
        merged.truncated |= bool(source.get("truncated"))
        locations = source.get("locations", [])
        if not isinstance(locations, (list, tuple)):
            continue
        for item in locations:
            if len(merged.locations) >= max_locations:
                merged.truncated = True
                break
            if isinstance(item, Mapping) and isinstance(item.get("path"), str) and isinstance(item.get("kind"), str):
                merged.locations.append({"path": item["path"], "kind": item["kind"]})
            else:
                merged.truncated = True
    return merged


def inspect_nonfinite(value, *, prefix: str = "",
                      max_locations: int = DEFAULT_NONFINITE_LOCATION_LIMIT) -> NonfiniteAudit:
    """Count raw numeric leaves before any JSON null substitution."""
    audit = NonfiniteAudit()

    def visit(item, path):
        if isinstance(item, Mapping):
            for key, child in item.items():
                visit(child, f"{path}.{key}" if path else str(key))
        elif isinstance(item, (list, tuple)):
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]")
        elif not isinstance(item, bool) and type(item) is not int and isinstance(item, Real):
            try:
                number = float(item)
            except OverflowError:
                return  # a finite integer or ratio can exceed float range
            if math.isnan(number):
                audit.record(path, "nan", max_locations=max_locations)
            elif math.isinf(number):
                audit.record(path, "pos_inf" if number > 0 else "neg_inf", max_locations=max_locations)

    visit(value, prefix)
    return audit


def extract_result_nonfinite_audit(raw_result, *,
                                   max_locations: int = DEFAULT_NONFINITE_LOCATION_LIMIT) -> NonfiniteAudit:
    direct = inspect_nonfinite(raw_result, max_locations=max_locations)
    if not isinstance(raw_result, Mapping):
        return direct
    recorded = raw_result.get("numerical_audit")
    dat = raw_result.get("dat")
    if not isinstance(recorded, Mapping) and isinstance(dat, Mapping):
        recorded = dat.get("numerical_audit")
    if isinstance(recorded, Mapping):
        # The root already includes DAT. Even an empty recorded audit supersedes legacy hints.
        return merge_nonfinite_audits(direct, recorded, max_locations=max_locations)
    if direct.total_count:
        return direct

    frames = raw_result.get("frames")
    if not isinstance(frames, (list, tuple)):
        return direct
    for index, frame in enumerate(frames):
        if not isinstance(frame, Mapping):
            continue
        summary = frame.get("summary")
        overflow = _count(summary.get("displacement_norm_overflow_count")) if isinstance(summary, Mapping) else 0
        if overflow:
            direct.record(f"frames[{index}].summary.displacement_norm_overflow", "inf_overflow",
                          count=overflow, max_locations=max_locations)
        fields = frame.get("fields")
        if not isinstance(fields, (list, tuple)):
            continue
        for item in fields:
            coverage = item.get("coverage") if isinstance(item, Mapping) else None
            nodes = coverage.get("nonfinite_node_ids") if isinstance(coverage, Mapping) else None
            if isinstance(nodes, (list, tuple)) and nodes:
                direct.record(f"frames[{index}].fields[{item.get('name', '?')}].nonfinite_node_ids",
                              "nonfinite_unknown", count=len(nodes), max_locations=max_locations)
    return direct


def _result_path(value, path: str):
    for part in re.sub(r"\[(\d+)\]", r".\1", path).split("."):
        if isinstance(value, Mapping):
            value = value.get(part)
        elif isinstance(value, (list, tuple)) and part.isdecimal() and int(part) < len(value):
            value = value[int(part)]
        else:
            return None
    return value


def _has_measurement(value) -> bool:
    if isinstance(value, Mapping):
        return any(_has_measurement(item) for key, item in value.items()
                   if key not in ("frame", "frame_index", "step", "increment", "analysis_type",
                                  "kode", "pvd_timestep", "value", "units", "count")
                   and not str(key).endswith("_count")
                   and not str(key).startswith("num_"))
    if isinstance(value, (list, tuple)):
        return any(_has_measurement(item) for item in value)
    # Nonfinite leaves have already been ruled out by the audit.
    return isinstance(value, Real) and not isinstance(value, bool)


def _frame_has_finite_data(frame) -> bool:
    disp = _result_path(frame, "summary.max_displacement")
    if isinstance(disp, Real) and not isinstance(disp, bool):
        return True
    fields = frame.get("fields")
    if not isinstance(fields, (list, tuple)):
        return False
    for item in fields:
        if not isinstance(item, Mapping):
            continue
        summary = item.get("summary")
        components = summary.get("components") if isinstance(summary, Mapping) else None
        if isinstance(components, (list, tuple)):
            for component in components:
                if not isinstance(component, Mapping):
                    continue
                if _count(component.get("finite_count")) > 0:
                    return True
                for bound in ("minimum", "maximum"):
                    value = component.get(bound)
                    if isinstance(value, Real) and not isinstance(value, bool):
                        return True
        elif _has_measurement(item):
            return True
    return False


def classify_numerical_state(raw_result, *, parse_state: str, process_state: str | None = None,
                             required_paths: Sequence[str] = (),
                             max_locations: int = DEFAULT_NONFINITE_LOCATION_LIMIT) -> tuple[str, NonfiniteAudit]:
    audit = extract_result_nonfinite_audit(raw_result, max_locations=max_locations)
    if audit.has_nan:
        return "invalid_nan", audit
    if audit.has_inf:
        return "invalid_inf", audit
    if (process_state in {"queued", "preparing", "running", "cancel_requested"}
            or parse_state in {"unparsed", "not_run", "reading"}):
        return "not_run", audit
    if (parse_state in {"missing", "failed", "parse_failed", "partial", "unsupported"}
            or not isinstance(raw_result, Mapping) or not raw_result):
        return "missing", audit
    if required_paths:
        if any(_result_path(raw_result, path) is None for path in required_paths):
            return "missing", audit
    else:
        frames = raw_result.get("frames")
        if frames:
            last = frames[-1] if isinstance(frames, (list, tuple)) else None
            if not isinstance(last, Mapping):
                return "missing", audit
            if not _frame_has_finite_data(last):
                # Code_Aster (dict fields) and LS-DYNA (no frame fields/summary) store
                # finite measurements in root summary rather than per-frame lists.
                root_only_frame = not last.get("summary") and not isinstance(last.get("fields"), (list, tuple))
                if not (root_only_frame and _has_measurement(raw_result.get("summary"))):
                    return "missing", audit
        elif not _result_path(raw_result, "dat.sets") and not _has_measurement(raw_result.get("summary")):
            return "missing", audit
    return "valid", audit


def is_auto_adoptable(*, process_state: str, parse_state: str, numerical_state: str,
                      physics_gate_state: str = "not_run", require_physics_pass: bool = False) -> bool:
    """Auto-adoption inside a contract is NEVER engineering approval (approval_state)."""
    return (process_state == "completed" and parse_state in {"readable", "parsed"}
            and numerical_state == "valid" and physics_gate_state not in {"fail", "inconclusive"}
            and (not require_physics_pass or physics_gate_state == "pass"))


def summarize_result(result: ResultSet, solver: str | None = None) -> dict:
    """Preserve result provenance; the legacy solver argument cannot override it."""
    from .native.adapter import resolve_units

    units = dict(getattr(result, "units", {}))
    if result.success and not units:
        units, _ = resolve_units(result.solver_id, units, "")
    displacement = result.max_displacement
    length = units.get("length")
    metres = (displacement if length == "m" else displacement / 1000.0
              if length == "mm" else None) if displacement is not None else None
    return {
        "solver": result.solver_id,
        "solver_id": result.solver_id,
        "success": result.success,
        "max_displacement": displacement,
        "units": units,
        "max_displacement_m": metres,
        "max_displacement_mm": metres * 1000.0 if metres is not None else None,
        "reaction_totals": dict(result.reaction_totals),
        "verification": result.verification,
        "log_tail": result.log_tail[-800:],
    }


def format_summary_ko(summary: dict) -> str:
    """One short paragraph a person (or an expert prompt) can read."""
    from .native.adapter import REACTION_COMPONENTS, find_solver_adapter

    if not summary["success"]:
        return (
            f"{summary['solver']} 계산이 실패했습니다. "
            f"검증 상태: {summary['verification']}."
        )
    units = summary.get("units", {})
    displacement = summary["max_displacement"]
    length = units.get("length", "단위 미확인 — 사용자 선언 필요")
    displacement_text = (f"{displacement:.6g} {length}"
                         if displacement is not None else "미확인")
    adapter = find_solver_adapter(summary.get("solver_id", summary["solver"]))
    force = units.get("force", "단위 미확인 — 사용자 선언 필요")
    reactions = []
    for axis in getattr(adapter, "reaction_components", REACTION_COMPONENTS):
        value = summary["reaction_totals"].get(axis)
        if value is not None and math.isfinite(value):
            # Keep the legacy decimal when it preserves five significant digits
            # (e.g. 999.996 N), but never round a small nonzero force to zero.
            compact = math.isclose(value, round(value, 1), rel_tol=1e-5)
            number = f"{value:,.1f}" if compact else f"{value:,.6g}"
            reactions.append(f"{axis.capitalize()} {number} {force}")
    reaction_text = ", 반력 합 " + ", ".join(reactions) if reactions else ""
    return (
        f"{summary['solver']} 계산 완료. "
        f"최대 변위 {displacement_text}{reaction_text}. "
        f"검증 상태: {summary['verification']}."
    )


def finite_summary(value):
    """JSON summaries use null for nonfinite numbers; raw source bytes stay intact."""
    if isinstance(value, (bool, int)):
        return value
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, Mapping):
        return {str(key): finite_summary(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite_summary(item) for item in value]
    return value


def format_native_evidence(evidence: dict, result: dict) -> str:
    """Compact numerical provenance, separated from native input and solver logs."""
    from .native.adapter import find_solver_adapter

    def encode(value):
        return json.dumps(finite_summary(value), ensure_ascii=False, allow_nan=False)

    lines = [f"근거 {evidence['id']} / solver={evidence['solver_id']}",
             ("사용자 선택 자료, 동일 실행 대응 미확인" if evidence['source_kind'] == 'manual' else
              f"선택 실행 run={evidence['run_id']} / node={evidence['node_id']}"),
             f"입력 SHA256={evidence['input_revision'] or '미확인'}",
             f"process_state={evidence['process_state']} / parse_state={evidence['parse_state']}",
             f"numerical_state={evidence.get('numerical_state', 'not_run')} / physics_gate_state={evidence.get('physics_gate_state', 'not_run')} / approval_state={evidence.get('approval_state', 'unapproved')}"]
    audit = evidence.get("numerical_audit")
    if isinstance(audit, Mapping) and (_count(audit.get("nan_count")) or _count(audit.get("inf_count"))):
        lines.append(f"비유한수 기록: nan_count={audit.get('nan_count', 0)}, inf_count={audit.get('inf_count', 0)}")
    lines += [f"단위 선언={encode(evidence['units']) or '{}'} / 단위 출처={evidence['unit_source'] or '미확인'}",
              "단위를 추정하지 않습니다. 솔버 종료·판독·유한성·공학적 적합성은 별도이며 공학적 검증은 미실시입니다."]
    formatter = getattr(find_solver_adapter(evidence['solver_id']), 'evidence_lines', None)
    if formatter:
        lines.extend(formatter(evidence, result, encode))
        return '\n'.join(lines)
    frame = next((f for f in result.get('frames', []) if f['index'] == evidence['frame_index']), None)
    if frame is not None:
        lines.append(f"선택 프레임 {frame['index']}=" + encode(frame.get('summary', {})))
    if result.get('summary'):
        lines.append("실행 요약=" + encode(result['summary']))
    for warning in dict.fromkeys([*evidence.get('warnings', []), *result.get('warnings', [])]):
        lines.append("경고: " + str(warning))
    return '\n'.join(lines)


def _calculix_evidence_lines(evidence, result, encode):
    """Preserve the exact FRD/DAT lines used to verify existing pinned evidence."""
    lines = []
    frame = next((frame for frame in result.get('frames', []) if frame['index'] == evidence['frame_index']), None)
    if frame is not None:
        lines += ["FRD 선택 프레임=" + encode({key: frame.get(key) for key in
                  ('index', 'step', 'increment', 'value', 'analysis_type', 'kode', 'pvd_timestep')}),
                  "FRD value는 원래 표기이며 시간(s)으로 추정하지 않습니다. 선택 요약과 ParaView 전체 시계열 열기는 다릅니다.",
                  "유한값 범위는 해당 프레임의 실제 저장 성분·커버 절점만 사용합니다. 누락을 0으로 채우지 않으며 응력의 적분점/외삽/평균 여부를 추정하지 않습니다."]
        for field in frame.get('fields', []):
            coverage = field.get('coverage', {})
            compact = {key: coverage.get(key) for key in ('declared_count', 'record_count', 'mesh_node_count')}
            compact.update({key + '_count': len(coverage.get(key, [])) for key in
                            ('missing_node_ids', 'unknown_node_ids', 'nonfinite_node_ids')})
            lines.append(f"필드 {field['name']} / 성분 메타=" + encode(field.get('components', []))
                         + " / 데이터 메타=" + encode({key: field.get(key) for key in ('dataset_counter', 'result_type')})
                         + " / coverage=" + encode(compact) + " / 유한값 범위=" + encode(field.get('summary', {})))
        lines.append("FRD 프레임 요약=" + encode(frame.get('summary', {})))
    else:
        lines.append("FRD 선택 프레임이 없습니다. 없는 값은 미확인입니다.")
    dat = result.get('dat', {})
    if dat and dat.get('status') != 'missing':
        lines += ["DAT는 FRD와 합치지 않은 별도 파일의 마지막 판독 프레임입니다. 시간값 일치로 같은 실행 상태를 단정하지 않습니다.",
                  "DAT 프레임=" + encode(dat.get('frame')) + " / 상태=" + str(dat.get('status'))]
        lines.append("DAT 변위 요약=" + encode({
            'max_displacement': dat.get('max_displacement'),
            'displacement_node_count': dat.get('displacement_node_count'),
            'mesh_node_count': dat.get('mesh_node_count'),
            'units': evidence['units'], 'unit_source': evidence['unit_source']}))
        lines.append("DAT 수치는 판독된 집합·절점만 포함합니다. 전체 메시 절점 수·누락 범위는 미확인이며, 누락을 0으로 채우지 않습니다.")
        for name, values in dat.get('sets', {}).items():
            totals = {key: values[key] for key in ('total_force', 'total_displacement') if key in values}
            counts = {key: len(values[key]) for key in ('displacements', 'nodal_forces') if key in values}
            ranges = {}
            for kind in ('displacements', 'nodal_forces'):
                if kind not in values:
                    continue
                ranges[kind] = {}
                for index, component in enumerate(('x', 'y', 'z')):
                    finite = [row[index] for row in values[kind].values() if len(row) > index
                              and isinstance(row[index], (int, float)) and math.isfinite(row[index])]
                    ranges[kind][component] = {'minimum': min(finite, default=None),
                                              'maximum': max(finite, default=None), 'finite_count': len(finite)}
            lines.append(f"DAT 집합 {name}: 개수={encode(counts)}, 유한 성분 범위={encode(ranges)}, 원 합계={encode(totals)}")
    lines.append("FORC·DAT 힘과 힘합은 원 출력이며 반력으로 바꾸지 않습니다.")
    for warning in dict.fromkeys([*evidence.get('warnings', []), *result.get('warnings', []), *dat.get('warnings', [])]):
        lines.append("경고: " + str(warning))
    return lines
