"""Isotropic Linear Elastic Constitutive Adapter (A-ELA-ISO-1: /MAT/LAW1 & *ELASTIC, D18/D19)."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import marshal
import math
from pathlib import Path
import sys
from typing import Any
import uuid

import numpy as np

from caelab._file_io import io_path
from caelab.artifact_refs import (
    ArtifactOwner,
    ArtifactRefV1,
    ProducerIdentity,
    _to_plain_json,
    canonical_json_bytes,
    canonical_sha256,
    write_safe_npy_v2,
)
from caelab.materials.contracts import (
    AdapterIdentity,
    CapabilityReport,
    ExperimentPredictionV1,
    ExperimentSpec,
    ModelDescriptorV1,
    ObservableCapability,
    ParameterSpec,
    PredictedChannelV1,
    PredictionBundleV1,
    ScalarResponseSpecV1,
)
from caelab.materials.experiments import load_experiment_channel_arrays, storage_segment
from caelab.materials.registry import (
    EvaluationPlan,
    MaterialApplyPayload,
    MaterialEvaluationRequest,
    MaterialExportPlan,
    MaterialStudyError,
)
from caelab.materials.units import QuantityUnitSpec, convert_values
from caelab.mdo.constraints import ConstraintSpec

__all__ = ["LinearElasticAdapter"]

_PRODUCER = ProducerIdentity(id="caelab.linear_elastic", version="1.0.0")
_STRESS_UNITS = ("MPa", "Pa", "kPa", "GPa")
_STRAIN_UNITS = ("", "1", "mm/mm", "m/m")
_DENSITY_UNITS = ("Mg/mm**3", "kg/m**3", "g/cm**3")

_ELASTIC_PARAMETER_UNITS: dict[str, QuantityUnitSpec] = {
    "E": QuantityUnitSpec("MPa", "modulus"),
    "nu": QuantityUnitSpec("", "poisson_ratio"),
    "rho": QuantityUnitSpec("Mg/mm**3", "density"),
}

_ELASTIC_CONDITIONS_SCHEMA: dict[str, Any] = {
    "schema_version": 1,
    "fields": [
        {
            "id": "temperature",
            "canonical_key": "temperature_K",
            "label": "시험 온도 (선택)",
            "kind": "scalar",
            "quantity_kind": "absolute_temperature",
            "canonical_unit": "K",
            "allowed_units": ["K", "degC"],
            "default_value": 293.15,
            "default_unit": "K",
            "required": False,
        },
        {
            "id": "loading_mode",
            "canonical_key": "loading_mode",
            "label": "하중 모드",
            "kind": "enum",
            "choices": ["uniaxial_tension", "uniaxial_compression", "pure_shear"],
            "default": "uniaxial_tension",
            "required": False,
        },
    ],
    "channel_presets": [
        {
            "id": "uniaxial",
            "label": "단축 인장/압축 시험 (축 응력 + 횡변형률)",
            "independent_units": [["", "strain", "무차원 변형률 (-)"], ["mm/mm", "strain", "mm/mm (변형률)"]],
            "dependent_units": ["MPa", "Pa", "kPa", "GPa"],
            "default_weight_policy": "trapezoidal",
            "channels": [
                {
                    "observable_id": "axial_stress",
                    "label": "축 응력 열",
                    "quantity_kind": "stress",
                    "measure": "cauchy",
                    "required": True,
                    "column_hints": ["axial_stress_mpa", "stress_mpa", "axial_stress", "stress_xx", "stress"],
                },
                {
                    "observable_id": "transverse_strain",
                    "label": "횡방향 변형률 열 (선택)",
                    "quantity_kind": "strain",
                    "measure": "engineering",
                    "fixed_unit": "",
                    "required": False,
                    "column_hints": ["transverse_strain", "eps_trans", "strain_yy", "lateral_strain"],
                },
            ],
        },
        {
            "id": "shear",
            "label": "순수 전단 시험 (전단 응력 - 공학 전단변형률)",
            "independent_units": [["", "shear_strain", "공학 전단변형률 γ (-)"], ["mm/mm", "shear_strain", "mm/mm"]],
            "dependent_units": ["MPa", "Pa", "kPa", "GPa"],
            "default_weight_policy": "trapezoidal",
            "channels": [
                {
                    "observable_id": "shear_stress",
                    "label": "전단 응력 열",
                    "quantity_kind": "stress",
                    "measure": "cauchy",
                    "shear_convention": "engineering",
                    "required": True,
                    "column_hints": ["shear_stress_mpa", "tau_mpa", "shear_stress", "tau_xy"],
                },
            ],
        },
    ],
}


def _module_sha256() -> str:
    module = sys.modules[__name__]
    file_path = getattr(module, "__file__", None)
    if file_path is not None and Path(file_path).is_file():
        return hashlib.sha256(Path(file_path).read_bytes()).hexdigest()
    get_code = getattr(getattr(module, "__loader__", None), "get_code", None)
    code = get_code(module.__name__) if get_code is not None else None
    return hashlib.sha256(marshal.dumps(code)).hexdigest() if code is not None else "0" * 64


def _default_elastic_parameters() -> tuple[ParameterSpec, ...]:
    return (
        ParameterSpec(
            id="E",
            name="탄성계수 E",
            unit="MPa",
            lower=1.0,
            upper=1_000_000.0,
            default=210_000.0,
            transform="log",
            role="free",
        ),
        ParameterSpec(
            id="nu",
            name="포아송 비 ν",
            unit="",
            lower=0.001,
            upper=0.495,
            default=0.30,
            transform="linear",
            role="free",
        ),
        ParameterSpec(
            id="rho",
            name="밀도 ρ",
            unit="Mg/mm**3",
            lower=1e-13,
            upper=1e-6,
            default=7.85e-9,
            transform="log",
            role="fixed",
        ),
    )


def _observable_capabilities() -> tuple[ObservableCapability, ...]:
    return (
        ObservableCapability(
            observable_id="axial_stress",
            value_kinds=("real",),
            representations=("scalar",),
            locations=("material_point",),
            supported_units=_STRESS_UNITS,
        ),
        ObservableCapability(
            observable_id="stress_xx",
            value_kinds=("real",),
            representations=("scalar",),
            locations=("material_point",),
            supported_units=_STRESS_UNITS,
        ),
        ObservableCapability(
            observable_id="transverse_strain",
            value_kinds=("real",),
            representations=("scalar",),
            locations=("material_point",),
            supported_units=_STRAIN_UNITS,
        ),
        ObservableCapability(
            observable_id="shear_stress",
            value_kinds=("real",),
            representations=("scalar",),
            locations=("material_point",),
            supported_units=_STRESS_UNITS,
        ),
    )


def _optimizer_responses() -> tuple[ScalarResponseSpecV1, ...]:
    return (
        ScalarResponseSpecV1(
            response_id="fit_loss",
            unit="",
            source_kind="residual",
            source_name="fit_loss",
        ),
        ScalarResponseSpecV1(
            response_id="shear_modulus_MPa",
            unit="MPa",
            source_kind="adapter_scalar",
            source_name="shear_modulus_MPa",
        ),
        ScalarResponseSpecV1(
            response_id="bulk_modulus_MPa",
            unit="MPa",
            source_kind="adapter_scalar",
            source_name="bulk_modulus_MPa",
        ),
    )


def _optimizer_constraints() -> tuple[ConstraintSpec, ...]:
    return (
        ConstraintSpec(
            id="shear_modulus_positive",
            response_id="shear_modulus_MPa",
            kind="LOWER",
            limit=1e-6,
            scale=1000.0,
            tolerance=0.0,
            unit="MPa",
        ),
        ConstraintSpec(
            id="bulk_modulus_positive",
            response_id="bulk_modulus_MPa",
            kind="LOWER",
            limit=1e-6,
            scale=1000.0,
            tolerance=0.0,
            unit="MPa",
        ),
    )


def _canonical_elastic_params(
    raw_params: Mapping[str, Any],
    param_units: Mapping[str, str] | None = None,
) -> dict[str, float]:
    units = dict(param_units or {})
    resolved: dict[str, float] = {}
    for pid, target_spec in _ELASTIC_PARAMETER_UNITS.items():
        if pid not in raw_params:
            raise MaterialStudyError(
                "INVALID_PARAMETER",
                "linear_elastic.parameters",
                {"reason": "MISSING_REQUIRED_PARAMETER", "parameter": pid},
            )
        val = raw_params[pid]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise MaterialStudyError(
                "INVALID_PARAMETER",
                "linear_elastic.parameters",
                {"reason": "NONFINITE_PARAMETER", "parameter": pid},
            )
        src_unit = units.get(pid, target_spec.unit)
        try:
            converted = float(
                convert_values(
                    float(val),
                    QuantityUnitSpec(src_unit, target_spec.quantity_kind),
                    target_spec,
                )
            )
        except ValueError as exc:
            raise MaterialStudyError(
                "INVALID_PARAMETER_UNIT_OR_VALUE",
                "linear_elastic.parameters",
                {"parameter": pid, "unit": src_unit, "error": str(exc)},
            ) from exc
        resolved[pid] = converted
    if resolved["E"] <= 0.0:
        raise MaterialStudyError("INVALID_PARAMETER", "linear_elastic.parameters", {"reason": "NONPOSITIVE_YOUNG_MODULUS"})
    if not (-0.999 < resolved["nu"] < 0.4999):
        raise MaterialStudyError("INVALID_PARAMETER", "linear_elastic.parameters", {"reason": "INVALID_POISSON_RATIO"})
    if resolved["rho"] <= 0.0:
        raise MaterialStudyError("INVALID_PARAMETER", "linear_elastic.parameters", {"reason": "NONPOSITIVE_DENSITY"})
    return resolved


def _extract_param_map(
    parameters: Mapping[str, Any] | Sequence[ParameterSpec],
) -> tuple[dict[str, float], dict[str, str]]:
    if isinstance(parameters, Mapping):
        vals: dict[str, float] = {}
        units: dict[str, str] = {}
        for k, v in parameters.items():
            if isinstance(v, ParameterSpec):
                if v.default is not None:
                    vals[k] = float(v.default)
                units[k] = v.unit
            elif isinstance(v, Mapping) and "value" in v:
                vals[k] = float(v["value"])
                if "unit" in v:
                    units[k] = str(v["unit"])
            else:
                vals[k] = float(v)
        return vals, units
    vals = {}
    units = {}
    for p in parameters:
        if isinstance(p, ParameterSpec):
            if p.default is not None:
                vals[p.id] = float(p.default)
            units[p.id] = p.unit
    return vals, units


def _format_rad_float(val: float) -> str:
    txt = f"{val:.10g}"
    if len(txt) > 20:
        txt = f"{val:.6e}"
    return f"{txt:>20s}"


class LinearElasticAdapter:
    """Isotropic linear elastic constitutive adapter supporting /MAT/LAW1 & *ELASTIC export and Live Prep Apply."""

    MODEL_ID = "A-ELA-ISO-1"
    MODEL_REVISION = "1"
    ADAPTER_ID = "caelab.linear_elastic"
    ADAPTER_VERSION = "1.0.0"
    LIVE_PROFILE_ID = "radioss_law1_elastic_v1"
    LIVE_PROFILE_REVISION = 1

    def __init__(self) -> None:
        self._identity = AdapterIdentity(
            id=self.ADAPTER_ID,
            version=self.ADAPTER_VERSION,
            implementation_sha256=_module_sha256(),
        )

    @property
    def identity(self) -> AdapterIdentity:
        return self._identity

    def descriptor(self) -> ModelDescriptorV1:
        return ModelDescriptorV1(
            model_id=self.MODEL_ID,
            model_revision=self.MODEL_REVISION,
            family="elastic",
            name="등방성 선형 탄성 (/MAT/LAW1 · *ELASTIC)",
            parameter_specs=_default_elastic_parameters(),
            observable_capabilities=_observable_capabilities(),
            conditions_schema=_ELASTIC_CONDITIONS_SCHEMA,
            level="analytic",
            supports_export=True,
            supports_apply=True,
            supports_report_export=True,
            supports_native_card=True,
        )

    def capabilities(
        self,
        model: ModelDescriptorV1 | None = None,
        environment: Mapping[str, Any] | None = None,
    ) -> CapabilityReport:
        return CapabilityReport(
            adapter=self._identity,
            model_id=model.model_id if model is not None else self.MODEL_ID,
            model_revision=model.model_revision if model is not None else self.MODEL_REVISION,
            level="analytic",
            supported=True,
            can_run=True,
            differentiable=True,
            observable_capabilities=_observable_capabilities(),
            optimizer_responses=_optimizer_responses(),
            optimizer_constraints=_optimizer_constraints(),
            supports_export=True,
            supports_apply=True,
            supports_report_export=True,
            supports_native_card=True,
            reason_codes=(),
        )

    def validate(
        self,
        model: ModelDescriptorV1,
        parameters: Mapping[str, Any] | Sequence[ParameterSpec],
        experiments: Sequence[ExperimentSpec],
        numerical_settings: Mapping[str, Any] | None = None,
    ) -> tuple[Mapping[str, Any], ...]:
        if model.model_id != self.MODEL_ID:
            raise MaterialStudyError(
                "UNSUPPORTED_MODEL",
                "linear_elastic.validate",
                {"expected": self.MODEL_ID, "got": model.model_id},
            )
        raw_vals, raw_units = _extract_param_map(parameters)
        if not raw_units:
            raw_units = {p.id: p.unit for p in model.parameter_specs}
        _canonical_elastic_params(raw_vals, raw_units)
        cap_ids = {c.observable_id for c in _observable_capabilities()}
        for exp in experiments:
            for ch in exp.channels:
                if ch.observable_id not in cap_ids:
                    raise MaterialStudyError(
                        "UNSUPPORTED_OBSERVABLE",
                        "linear_elastic.validate",
                        {"observable_id": ch.observable_id, "experiment_id": exp.experiment_id},
                    )
        return ()

    def plan(self, request: MaterialEvaluationRequest) -> EvaluationPlan:
        param_units = {p.id: p.unit for p in request.parameter_specs}
        _canonical_elastic_params(request.physical_parameters, param_units)
        exp_plans = tuple(
            {
                "experiment_id": exp.experiment_id,
                "experiment_revision": exp.experiment_revision,
                "channels": [ch.observable_id for ch in exp.channels],
            }
            for exp in request.experiments
        )
        return EvaluationPlan(
            plan_id=f"plan-{request.evaluation_id}",
            evaluation_id=request.evaluation_id,
            request_id=request.request_id,
            study_revision=request.study_revision,
            model_id=self.MODEL_ID,
            model_revision=self.MODEL_REVISION,
            adapter=self._identity,
            kind="in_process",
            execution_phase=request.execution_phase,
            physical_parameters=dict(request.physical_parameters),
            experiment_ids=tuple(exp.experiment_id for exp in request.experiments),
            experiment_plans=exp_plans,
            expected_artifacts=tuple(f"pred:{request.evaluation_id}:{exp.experiment_id}" for exp in request.experiments),
            numerical_settings=dict(request.numerical_settings),
        )

    def execute(
        self,
        plan: EvaluationPlan,
        request: MaterialEvaluationRequest,
        *,
        data_root: Path,
        study_id: str,
        cancel_event: Any = None,
    ) -> Mapping[str, Any]:
        param_units = {p.id: p.unit for p in request.parameter_specs}
        canon = _canonical_elastic_params(request.physical_parameters, param_units)
        e_mpa = canon["E"]
        nu = canon["nu"]
        g_mpa = e_mpa / (2.0 * (1.0 + nu))
        k_mpa = e_mpa / (3.0 * (1.0 - 2.0 * nu))

        rcache = request.runtime_cache if isinstance(request.runtime_cache, dict) else None
        all_artifacts: list[ArtifactRefV1] = []
        artifact_owners: dict[str, ArtifactOwner] = {}
        exp_outputs: list[dict[str, Any]] = []

        def _save_pred_npy(rel: str, aid: str, role: str, arr: np.ndarray) -> ArtifactRefV1:
            sha = write_safe_npy_v2(rel, arr, root=data_root)
            size = io_path(data_root / rel).stat().st_size
            return ArtifactRefV1(
                id=aid,
                role=role,
                path=rel,
                sha256=sha,
                size=size,
                format_id="application/x-npy-v2",
                producer=_PRODUCER,
            )

        def _track(ref: ArtifactRefV1) -> ArtifactRefV1:
            all_artifacts.append(ref)
            artifact_owners[ref.id] = ArtifactOwner(scope="consumer", id=f"material-study:{study_id}")
            return ref

        for exp in request.experiments:
            if cancel_event is not None and cancel_event.is_set():
                raise MaterialStudyError("CANCELLED", "linear_elastic.execute", {"reason": "USER_CANCEL"})
            exp_data = request.experiment_data.get(exp.experiment_id)
            if not isinstance(exp_data, Mapping):
                raise MaterialStudyError(
                    "MISSING_EXPERIMENT_DATA",
                    "linear_elastic.execute",
                    {"experiment_id": exp.experiment_id},
                )
            exp_slug = storage_segment(exp.experiment_id)
            ch_outputs: list[dict[str, Any]] = []

            for ch in exp.channels:
                ch_entry = exp_data.get(ch.observable_id)
                if not isinstance(ch_entry, Mapping):
                    raise MaterialStudyError(
                        "MISSING_EXPERIMENT_DATA",
                        "linear_elastic.execute",
                        {"experiment_id": exp.experiment_id, "observable_id": ch.observable_id},
                    )
                if "independent" in ch_entry and "sample_keys" in ch_entry:
                    x_obs = np.asarray(ch_entry["independent"], dtype=np.float64)
                    sk_obs = np.asarray(ch_entry["sample_keys"])
                elif rcache is not None:
                    exp_cache = rcache.setdefault("exp_arrays", {})
                    exp_key = (exp.experiment_id, ch.observable_id)
                    if exp_key in exp_cache:
                        x_obs, _, sk_obs, _ = exp_cache[exp_key]
                    else:
                        loaded_exp = load_experiment_channel_arrays(ch_entry, data_root=data_root)
                        exp_cache[exp_key] = loaded_exp
                        x_obs, _, sk_obs, _ = loaded_exp
                else:
                    x_obs, _, sk_obs, _ = load_experiment_channel_arrays(ch_entry, data_root=data_root)
                n = int(x_obs.shape[0])
                obs = ch.observable
                ind_qkind = str(
                    ch_entry.get("independent_quantity_kind")
                    or ("shear_strain" if ch.observable_id == "shear_stress" else "strain")
                )
                strain_unit = str(
                    ch_entry.get("independent_unit") if "independent_unit" in ch_entry else ch.independent_unit
                )
                if strain_unit not in _STRAIN_UNITS and strain_unit != "":
                    raise MaterialStudyError(
                        "UNSUPPORTED_UNIT",
                        "linear_elastic.execute",
                        {"independent_unit": strain_unit},
                    )
                try:
                    eps = np.asarray(
                        convert_values(
                            x_obs,
                            QuantityUnitSpec(strain_unit, ind_qkind),
                            QuantityUnitSpec("", ind_qkind),
                        ),
                        dtype=np.float64,
                    ).reshape(n)
                except ValueError as exc:
                    raise MaterialStudyError(
                        "UNSUPPORTED_UNIT",
                        "linear_elastic.execute",
                        {"independent_unit": ch.independent_unit, "error": str(exc)},
                    ) from exc

                if ch.observable_id in ("axial_stress", "stress_xx"):
                    sigma_mpa = (e_mpa * eps).reshape(n, 1)
                    y_out = np.asarray(
                        convert_values(
                            sigma_mpa,
                            QuantityUnitSpec("MPa", obs.quantity_kind),
                            QuantityUnitSpec(obs.unit, obs.quantity_kind),
                        ),
                        dtype=np.float64,
                    )
                elif ch.observable_id == "transverse_strain":
                    eps_lat = (-nu * eps).reshape(n, 1)
                    y_out = np.asarray(
                        convert_values(
                            eps_lat,
                            QuantityUnitSpec("", obs.quantity_kind),
                            QuantityUnitSpec(obs.unit, obs.quantity_kind),
                        ),
                        dtype=np.float64,
                    )
                elif ch.observable_id == "shear_stress":
                    if obs.shear_convention not in {"engineering", "tensor"}:
                        raise MaterialStudyError(
                            "INVALID_CONFIGURATION",
                            "linear_elastic.execute",
                            {
                                "reason": "UNSUPPORTED_SHEAR_CONVENTION",
                                "shear_convention": obs.shear_convention,
                            },
                        )
                    factor = 2.0 * g_mpa if obs.shear_convention == "tensor" else g_mpa
                    tau_mpa = (factor * eps).reshape(n, 1)
                    y_out = np.asarray(
                        convert_values(
                            tau_mpa,
                            QuantityUnitSpec("MPa", obs.quantity_kind),
                            QuantityUnitSpec(obs.unit, obs.quantity_kind),
                        ),
                        dtype=np.float64,
                    )
                else:
                    raise MaterialStudyError(
                        "UNSUPPORTED_OBSERVABLE",
                        "linear_elastic.execute",
                        {"observable_id": ch.observable_id},
                    )

                if not np.isfinite(y_out).all():
                    raise MaterialStudyError(
                        "NONFINITE_RESPONSE",
                        "linear_elastic.execute",
                        {"experiment_id": exp.experiment_id, "observable_id": ch.observable_id},
                    )

                mask_arr = np.ones(y_out.shape, dtype="|b1")
                ch_slug = storage_segment(ch.observable_id)
                base_rel = f"arrays/predictions/{request.evaluation_id}/{exp_slug}/{ch_slug}"
                vals_ref = _track(
                    _save_pred_npy(
                        f"{base_rel}.values.npy",
                        f"pred:{request.evaluation_id}:{exp_slug}:{ch_slug}:values",
                        "predicted_values",
                        y_out,
                    )
                )

                shared_key = (exp.experiment_id, exp.experiment_revision, ch.observable_id)
                shared_refs_cache = rcache.setdefault("shared_pred_refs", {}) if rcache is not None else None
                cached_triplet = shared_refs_cache.get(shared_key) if shared_refs_cache is not None else None
                if cached_triplet is not None and all(io_path(data_root / r.path).is_file() for r in cached_triplet):
                    ind_ref, sk_ref, mask_ref = (_track(r) for r in cached_triplet)
                elif shared_refs_cache is not None:
                    rev_tag = exp.experiment_revision[:16]
                    sbase = f"arrays/predictions/_shared/{exp_slug}_{rev_tag}/{ch_slug}"
                    ind_ref = _track(
                        _save_pred_npy(
                            f"{sbase}.independent.npy",
                            f"pred:_shared:{exp_slug}:{rev_tag}:{ch_slug}:independent",
                            "predicted_independent",
                            x_obs,
                        )
                    )
                    sk_ref = _track(
                        _save_pred_npy(
                            f"{sbase}.sample_keys.npy",
                            f"pred:_shared:{exp_slug}:{rev_tag}:{ch_slug}:sample_keys",
                            "predicted_sample_keys",
                            sk_obs,
                        )
                    )
                    mask_ref = _track(
                        _save_pred_npy(
                            f"{sbase}.mask.npy",
                            f"pred:_shared:{exp_slug}:{rev_tag}:{ch_slug}:mask",
                            "predicted_mask",
                            mask_arr,
                        )
                    )
                    shared_refs_cache[shared_key] = (ind_ref, sk_ref, mask_ref)
                else:
                    ind_ref = _track(
                        _save_pred_npy(
                            f"{base_rel}.independent.npy",
                            f"pred:{request.evaluation_id}:{exp_slug}:{ch_slug}:independent",
                            "predicted_independent",
                            x_obs,
                        )
                    )
                    sk_ref = _track(
                        _save_pred_npy(
                            f"{base_rel}.sample_keys.npy",
                            f"pred:{request.evaluation_id}:{exp_slug}:{ch_slug}:sample_keys",
                            "predicted_sample_keys",
                            sk_obs,
                        )
                    )
                    mask_ref = _track(
                        _save_pred_npy(
                            f"{base_rel}.mask.npy",
                            f"pred:{request.evaluation_id}:{exp_slug}:{ch_slug}:mask",
                            "predicted_mask",
                            mask_arr,
                        )
                    )

                comp_order = obs.component_order or (ch.observable_id,)
                ch_outputs.append(
                    {
                        "observable_id": ch.observable_id,
                        "observable": obs,
                        "independent_ref": ind_ref,
                        "sample_keys_ref": sk_ref,
                        "sample_key_columns": tuple(ch_entry.get("sample_key_columns", ("source_row",))),
                        "values_ref": vals_ref,
                        "mask_ref": mask_ref,
                        "component_order": comp_order,
                        "value_kind": obs.value_kind,
                        "representation": obs.representation,
                        "coverage": {"expected": int(n), "valid": int(n), "missing": 0},
                        "source_refs": (exp.source_ref,),
                    }
                )

            exp_outputs.append(
                {
                    "experiment_id": exp.experiment_id,
                    "experiment_revision": exp.experiment_revision,
                    "state": "completed",
                    "channels": ch_outputs,
                    "diagnostics": [],
                }
            )

        return {
            "request_id": request.request_id,
            "evaluation_id": request.evaluation_id,
            "study_revision": request.study_revision,
            "study_id": request.study_id,
            "model_id": self.MODEL_ID,
            "model_revision": self.MODEL_REVISION,
            "adapter": self._identity,
            "parameter_set_sha256": canonical_sha256(dict(request.physical_parameters), exclude_keys=()),
            "execution_phase": request.execution_phase,
            "numerical_settings_sha256": canonical_sha256(_to_plain_json(request.numerical_settings), exclude_keys=()),
            "experiments": exp_outputs,
            "artifacts": all_artifacts,
            "artifact_owners": artifact_owners,
            "optimizer_scalars": {
                "shear_modulus_MPa": g_mpa,
                "bulk_modulus_MPa": k_mpa,
            },
        }

    def collect(
        self,
        plan: EvaluationPlan,
        artifacts: Mapping[str, Any],
        *,
        data_root: Path,
        study_id: str,
    ) -> PredictionBundleV1:
        expected = {
            "request_id": plan.request_id,
            "evaluation_id": plan.evaluation_id,
            "study_revision": plan.study_revision,
            "study_id": study_id,
            "model_id": plan.model_id,
            "model_revision": plan.model_revision,
            "adapter": plan.adapter,
            "parameter_set_sha256": canonical_sha256(dict(plan.physical_parameters), exclude_keys=()),
            "execution_phase": plan.execution_phase,
            "numerical_settings_sha256": canonical_sha256(_to_plain_json(plan.numerical_settings), exclude_keys=()),
        }
        mismatches = [key for key, value in expected.items() if artifacts.get(key) != value]
        if plan.adapter != self._identity and "adapter" not in mismatches:
            mismatches.append("adapter")
        if mismatches:
            raise MaterialStudyError(
                "CORRUPT_ARTIFACT",
                "evaluate.collect",
                {"reason": "PREDICTION_PROVENANCE_MISMATCH", "mismatched_fields": mismatches},
            )

        exp_preds: list[ExperimentPredictionV1] = []
        for exp_entry in artifacts.get("experiments", ()):
            channels = tuple(
                PredictedChannelV1(
                    observable_id=ch["observable_id"],
                    observable=ch["observable"],
                    independent_ref=ch["independent_ref"],
                    sample_keys_ref=ch["sample_keys_ref"],
                    sample_key_columns=ch["sample_key_columns"],
                    values_ref=ch["values_ref"],
                    mask_ref=ch["mask_ref"],
                    component_order=ch["component_order"],
                    value_kind=ch["value_kind"],
                    representation=ch["representation"],
                    coverage=ch["coverage"],
                    source_refs=ch["source_refs"],
                    source_result_refs=(),
                )
                for ch in exp_entry["channels"]
            )
            exp_preds.append(
                ExperimentPredictionV1(
                    experiment_id=exp_entry["experiment_id"],
                    experiment_revision=exp_entry["experiment_revision"],
                    state=exp_entry["state"],
                    initial_state_ref=None,
                    channels=channels,
                    execution_refs=(),
                    diagnostics=exp_entry.get("diagnostics", ()),
                )
            )

        bundle = PredictionBundleV1(
            evaluation_id=artifacts["evaluation_id"],
            request_id=artifacts["request_id"],
            study_revision=artifacts["study_revision"],
            model_revision=artifacts["model_revision"],
            adapter=artifacts["adapter"],
            study_id=artifacts["study_id"],
            model_id=artifacts["model_id"],
            parameter_set_sha256=artifacts["parameter_set_sha256"],
            experiments=tuple(exp_preds),
            optimizer_scalars=dict(artifacts.get("optimizer_scalars", {})),
            artifacts=tuple(artifacts.get("artifacts", ())),
            artifact_owners=artifacts.get("artifact_owners", {}),
            run_ids=(),
            diagnostics=(),
        )
        bundle.validate_level("analytic")
        return bundle

    def prepare_apply_payload(
        self,
        evaluation_artifact: Mapping[str, Any],
        *,
        target: Mapping[str, Any] | None = None,
    ) -> MaterialApplyPayload:
        params = dict(evaluation_artifact.get("physical_parameters", {}))
        units = dict(evaluation_artifact.get("parameter_units", {}))
        canon = _canonical_elastic_params(params, units)
        prep_params: dict[str, dict[str, Any]] = {}
        for key, canonical in _ELASTIC_PARAMETER_UNITS.items():
            prep_params[key] = {
                "value": float(canon[key]),
                "unit": canonical.unit.replace("**", "^"),
            }
        return MaterialApplyPayload(
            profile_id=self.LIVE_PROFILE_ID,
            profile_revision=self.LIVE_PROFILE_REVISION,
            parameters=prep_params,
            curves=(),
            axes={},
        )

    def export(
        self,
        evaluation_artifact: Mapping[str, Any],
        *,
        destination: Path | None = None,
    ) -> MaterialExportPlan:
        export_id = f"export-{uuid.uuid4().hex[:12]}"
        params = dict(evaluation_artifact.get("physical_parameters", {}))
        units = dict(evaluation_artifact.get("parameter_units", {}))
        canon = _canonical_elastic_params(params, units)
        e_mpa = canon["E"]
        nu = canon["nu"]
        rho_mg_mm3 = canon["rho"]
        g_mpa = e_mpa / (2.0 * (1.0 + nu))
        k_mpa = e_mpa / (3.0 * (1.0 - 2.0 * nu))

        rad_text = (
            "#RADIOSS STARTER\n"
            "# Unit system: Mg, mm, s (stress in MPa)\n"
            "/MAT/LAW1/1\n"
            "CAELAB_CALIBRATED_ELASTIC\n"
            "#              RHO_I\n"
            f"{_format_rad_float(rho_mg_mm3)}\n"
            "#                  E                  NU\n"
            f"{_format_rad_float(e_mpa)}{_format_rad_float(nu)}\n"
        )
        ccx_text = (
            "** CalculiX isotropic linear elastic card (Mg, mm, s, MPa)\n"
            "*MATERIAL, NAME=CAELAB_CALIBRATED_ELASTIC\n"
            "*DENSITY\n"
            f"{rho_mg_mm3:.10g}\n"
            "*ELASTIC\n"
            f"{e_mpa:.10g}, {nu:.10g}\n"
        )

        assessment = evaluation_artifact.get("assessment", {})
        assess_block = assessment.get("assessment", {}) if isinstance(assessment, Mapping) else {}
        solver_identity = {
            "solvers": ["opencourant", "calculix"],
            "profiles": [self.LIVE_PROFILE_ID, "calculix_elastic_iso_v1"],
            "unit_system": {"mass": "Mg", "length": "mm", "time": "s", "stress": "MPa"},
        }
        report = {
            "schema_version": 1,
            "export_id": export_id,
            "format_kind": "native_cards_and_report",
            "supports_native_card": True,
            "supports_apply": True,
            "supported_solver_identity": solver_identity,
            "model_id": self.MODEL_ID,
            "model_revision": self.MODEL_REVISION,
            "adapter": self._identity.to_dict(),
            "study_id": str(evaluation_artifact.get("study_id", "")),
            "content_revision": str(evaluation_artifact.get("content_revision", "")),
            "evaluation_id": str(evaluation_artifact.get("evaluation_id", "")),
            "formulation": {
                "constitutive_law": "Isotropic small-strain Hookean linear elasticity",
                "axial_relation": "sigma_xx = E * eps_xx, eps_yy = -nu * eps_xx",
                "shear_relation": "tau_xy = (E / (2 * (1 + nu))) * gamma_xy",
                "shear_modulus_MPa": g_mpa,
                "bulk_modulus_MPa": k_mpa,
            },
            "parameters": {
                key: {"value": float(params[key]), "unit": units.get(key, canonical.unit)}
                for key, canonical in _ELASTIC_PARAMETER_UNITS.items()
            },
            "canonical_mm_Mg_s": {"E_MPa": e_mpa, "nu": nu, "rho_Mg_mm3": rho_mg_mm3},
            "provenance": {
                "adapter_id": self.ADAPTER_ID,
                "adapter_version": self.ADAPTER_VERSION,
                "implementation_sha256": self._identity.implementation_sha256,
            },
            "sources": list(evaluation_artifact.get("sources", ())),
            "assessment_summary": {
                "objective": assessment.get("objective", {}) if isinstance(assessment, Mapping) else {},
                "fit_status": assess_block.get("fit_status", "not_assessed"),
                "validation_status": assess_block.get("validation_status", "not_assessed"),
                "holdout_status": assess_block.get("holdout_status", "not_assessed"),
                "constraint_status": assess_block.get("constraint_status", "NOT_ASSESSED"),
                "identifiability_status": assess_block.get("identifiability_status", "not_computed"),
            },
            "limitations": [
                "Isotropic small-strain linear elastic regime only; plastic yielding and rate/thermal dependence require dedicated models.",
            ],
        }
        report_bytes = canonical_json_bytes(report).decode("utf-8")

        # Choose primary file first when user exported to an explicit .rad or .inp suffix
        dest_suffix = destination.suffix.lower() if destination is not None else ""
        rad_entry = {
            "rel_path": "radioss_law1.rad",
            "role": "native_card_radioss",
            "format_id": "text/x-radioss",
            "content_text": rad_text,
        }
        ccx_entry = {
            "rel_path": "calculix_elastic.inp",
            "role": "native_card_calculix",
            "format_id": "text/x-calculix",
            "content_text": ccx_text,
        }
        json_entry = {
            "rel_path": "linear_elastic_report.json",
            "role": "export_report",
            "format_id": "application/json",
            "content_text": report_bytes,
        }
        if dest_suffix == ".rad":
            files = (rad_entry, ccx_entry, json_entry)
        elif dest_suffix == ".inp":
            files = (ccx_entry, rad_entry, json_entry)
        else:
            files = (json_entry, rad_entry, ccx_entry)

        return MaterialExportPlan(
            export_id=export_id,
            format_kind="native_cards_and_report",
            supports_native_card=True,
            supported_solver_identity=solver_identity,
            model_id=self.MODEL_ID,
            model_revision=self.MODEL_REVISION,
            adapter=self._identity,
            study_id=str(evaluation_artifact.get("study_id", "")),
            content_revision=str(evaluation_artifact.get("content_revision", "")),
            evaluation_id=str(evaluation_artifact.get("evaluation_id", "")),
            formulation=report["formulation"],
            parameters=report["parameters"],
            provenance=report["provenance"],
            sources=tuple(report["sources"]),
            assessment_summary=report["assessment_summary"],
            limitations=tuple(report["limitations"]),
            files=files,
        )
