"""네 조건 실험의 여섯 비교 정책 명세와 독립 인스턴스 생성기."""

from enum import StrEnum
from typing import Final, assert_never

from pydantic import BaseModel, ConfigDict

from recovery_completion.controller import CompletionController
from recovery_factorial.controllers import (
    LinkObservationForecast,
    SinkCutForecast,
    SinkRatioForecast,
)
from recovery_lifecycle.contracts import Controller, Mode, Settings
from recovery_lifecycle.controller import LifecycleController
from recovery_research.cycle2 import CalibratedForecast


class PolicyKind(StrEnum):
    VERIFIED = "verified"
    FORECAST = "forecast"
    CALIBRATED_FORECAST = "calibrated_forecast"
    SINK_CUT_FORECAST = "sink_cut_forecast"
    SINK_RATIO_FORECAST = "sink_ratio_forecast"
    FEASIBLE_SET_FORECAST = "feasible_set_forecast"


class FactorialPolicySpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    name: str
    kind: PolicyKind
    mode: Mode = Mode.VERIFIED
    hold_samples: int = 3
    phase_hold: int = 3
    max_age: int = 2
    margin: float = 1.0
    causal: bool = False
    stability_tolerance: float = 0.02


ALL_POLICIES: Final[tuple[FactorialPolicySpec, ...]] = (
    FactorialPolicySpec(name="verified", kind=PolicyKind.VERIFIED),
    FactorialPolicySpec(name="forecast", kind=PolicyKind.FORECAST),
    FactorialPolicySpec(name="calibrated_forecast", kind=PolicyKind.CALIBRATED_FORECAST),
    FactorialPolicySpec(name="sink_cut_forecast", kind=PolicyKind.SINK_CUT_FORECAST),
    FactorialPolicySpec(name="sink_ratio_forecast", kind=PolicyKind.SINK_RATIO_FORECAST),
    FactorialPolicySpec(name="feasible_set_forecast", kind=PolicyKind.FEASIBLE_SET_FORECAST),
)

POLICY_BY_NAME: Final[dict[str, FactorialPolicySpec]] = {spec.name: spec for spec in ALL_POLICIES}
BASE_POLICY_NAMES: Final[tuple[str, ...]] = tuple(spec.name for spec in ALL_POLICIES)
MID97_POLICY_NAMES: Final[tuple[str, ...]] = (
    "sink_cut_forecast",
    "sink_ratio_forecast",
    "feasible_set_forecast",
)


def create_factorial_controller(spec: FactorialPolicySpec) -> Controller:
    """매 에피소드마다 상태를 완전히 초기화한 제어기 인스턴스를 생성한다."""
    settings = Settings(
        mode=spec.mode,
        hold_samples=spec.hold_samples,
        phase_hold=spec.phase_hold,
        max_age=spec.max_age,
        safety_threshold=spec.margin,
        causal=spec.causal,
        stability_tolerance=spec.stability_tolerance,
    )
    match spec.kind:
        case PolicyKind.VERIFIED:
            return LifecycleController(settings)
        case PolicyKind.FORECAST:
            return CompletionController(settings, require_settled=False)
        case PolicyKind.CALIBRATED_FORECAST:
            return CalibratedForecast(settings)
        case PolicyKind.SINK_CUT_FORECAST:
            return SinkCutForecast(settings)
        case PolicyKind.SINK_RATIO_FORECAST:
            return SinkRatioForecast(settings)
        case PolicyKind.FEASIBLE_SET_FORECAST:
            return LinkObservationForecast(settings)
        case unreachable:
            assert_never(unreachable)
