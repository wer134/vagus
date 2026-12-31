"""네 조건 비교용 신규 제어기 3종(배경 미보정, 보고 비율 보정, 링크 관측 복원)."""

from math import isfinite
from typing import Final

from recovery_completion.controller import CompletionController
from recovery_control.routing import route_loads, route_plan
from recovery_control.types import DEFAULT_COSTS, Demands, Observation
from recovery_lifecycle.contracts import CalibrationDiagnostics, Settings
from recovery_lifecycle.controller import LifecycleController

RESIDUAL_TOL: Final = 1e-9


def _destination_transited(observation: Observation) -> bool:
    background = route_plan(observation.costs, observation.background_via_source).background
    return any("d" in path.nodes for path in background)


def _forecast_normal_safe(observation: Observation, demands: Demands, safety_threshold: float) -> bool:
    predicted = route_loads(DEFAULT_COSTS, demands, observation.background_via_source)
    return all(
        load <= capacity * safety_threshold
        for load, capacity in zip(predicted.values, observation.capacities.values, strict=True)
    )


class SinkCutForecast(CompletionController):
    """목적지 인접 링크 합으로 대상 수요만 교체하고 배경은 보고값을 유지한다."""

    def __init__(self, settings: Settings = Settings()) -> None:
        super().__init__(settings, require_settled=False)
        self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="awaiting_sample")

    def _safe(self, observation: Observation) -> bool:
        if any(not isfinite(v) or v < 0.0 for v in observation.loads.values):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="invalid_loads", estimates=self.calibration.estimates)
            return False
        bg_rep = observation.reported_demands.background
        if not isfinite(bg_rep) or bg_rep < 0.0:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="invalid_reported_background", estimates=self.calibration.estimates)
            return False
        if _destination_transited(observation):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="background_transits_destination", estimates=self.calibration.estimates)
            return False
        target_est = observation.loads["b-d"] + observation.loads["c-d"]
        if not isfinite(target_est) or target_est < 0.0:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="nonfinite_sink_cut_estimate", estimates=self.calibration.estimates)
            return False
        self.calibration = CalibrationDiagnostics(
            enabled=True,
            valid=True,
            reason="sink_cut",
            estimates=self.calibration.estimates + 1,
            estimate=target_est,
        )
        demands = Demands(target=target_est, background=bg_rep)
        return LifecycleController._safe(self, observation) and _forecast_normal_safe(
            observation, demands, self.settings.safety_threshold
        )


class SinkRatioForecast(CompletionController):
    """목적지 인접 합 D와 두 보고 수요 비율로 배경 수요까지 보정한다(편향 계수 미사용)."""

    def __init__(self, settings: Settings = Settings()) -> None:
        super().__init__(settings, require_settled=False)
        self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="awaiting_sample")

    def _safe(self, observation: Observation) -> bool:
        if any(not isfinite(v) or v < 0.0 for v in observation.loads.values):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="invalid_loads", estimates=self.calibration.estimates)
            return False
        t_rep = observation.reported_demands.target
        b_rep = observation.reported_demands.background
        if not isfinite(t_rep) or t_rep <= 0.0 or not isfinite(b_rep) or b_rep < 0.0:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="invalid_reported_ratio", estimates=self.calibration.estimates)
            return False
        if _destination_transited(observation):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="background_transits_destination", estimates=self.calibration.estimates)
            return False
        target_est = observation.loads["b-d"] + observation.loads["c-d"]
        bg_est = target_est * (b_rep / t_rep)
        if not isfinite(target_est) or target_est < 0.0 or not isfinite(bg_est) or bg_est < 0.0:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="nonfinite_ratio_estimate", estimates=self.calibration.estimates)
            return False
        self.calibration = CalibrationDiagnostics(
            enabled=True,
            valid=True,
            reason="sink_ratio",
            estimates=self.calibration.estimates + 1,
            estimate=target_est,
        )
        demands = Demands(target=target_est, background=bg_est)
        return LifecycleController._safe(self, observation) and _forecast_normal_safe(
            observation, demands, self.settings.safety_threshold
        )


class LinkObservationForecast(CompletionController):
    """잡음 0 폐형식 추정과 비음수·경로 비율 경계·5링크 재구성 잔차 검사를 수행하는 후보."""

    def __init__(self, settings: Settings = Settings()) -> None:
        super().__init__(settings, require_settled=False)
        self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="awaiting_sample")

    def _safe(self, observation: Observation) -> bool:
        if any(not isfinite(v) or v < 0.0 for v in observation.loads.values):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="invalid_loads", estimates=self.calibration.estimates)
            return False
        if _destination_transited(observation):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="background_transits_destination", estimates=self.calibration.estimates)
            return False
        l_ab = observation.loads["a-b"]
        l_ac = observation.loads["a-c"]
        l_bd = observation.loads["b-d"]
        l_cd = observation.loads["c-d"]
        l_bc = observation.loads["b-c"]
        a_sum = l_ab + l_ac
        d_sum = l_bd + l_cd
        target_raw = d_sum
        bg_raw = (a_sum - d_sum) / 2.0 if observation.background_via_source else l_bc
        if not isfinite(a_sum) or not isfinite(d_sum) or not isfinite(target_raw) or not isfinite(bg_raw):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="nonfinite_link_estimate", estimates=self.calibration.estimates)
            return False
        if target_raw < -RESIDUAL_TOL or bg_raw < -RESIDUAL_TOL:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="negative_demand_estimate", estimates=self.calibration.estimates)
            return False
        target_est = max(0.0, target_raw)
        bg_est = max(0.0, bg_raw)
        if l_bd > target_est / 2.0 + RESIDUAL_TOL:
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="path_share_bound_exceeded", estimates=self.calibration.estimates)
            return False
        if observation.background_via_source:
            reconstructed = (l_bd + bg_est, l_cd + bg_est, l_bd, l_cd, 0.0)
        else:
            reconstructed = (l_bd, l_cd, l_bd, l_cd, bg_est)
        if any(
            not isfinite(rec_v) or abs(obs_v - rec_v) > RESIDUAL_TOL
            for obs_v, rec_v in zip(observation.loads.values, reconstructed, strict=True)
        ):
            self.calibration = CalibrationDiagnostics(enabled=True, valid=False, reason="load_reconstruction_mismatch", estimates=self.calibration.estimates)
            return False
        self.calibration = CalibrationDiagnostics(
            enabled=True,
            valid=True,
            reason="link_closed_form",
            estimates=self.calibration.estimates + 1,
            estimate=target_est,
        )
        demands = Demands(target=target_est, background=bg_est)
        return LifecycleController._safe(self, observation) and _forecast_normal_safe(
            observation, demands, self.settings.safety_threshold
        )
