"""네 조건 실험의 검증 가능한 JSON 산출물 모델."""

from enum import StrEnum
import os
from pathlib import Path
import tempfile
from typing import Literal

from pydantic import BaseModel, ConfigDict

from recovery_factorial.scenarios import Cell, FactorialSplit, WorkloadProfile
from recovery_research.artifacts import CalibrationRecord, DecisionTrace
from recovery_research.statistics import PairedEstimate


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class FactorialMetricName(StrEnum):
    UNSAFE_RESTORE = "unsafe_restore"
    TIMELY_SAFE_RESTORATION = "timely_safe_restoration"
    TIMEOUT = "timeout"
    FALSE_COMPLETION = "false_completion"
    DECLARATION_DELAY = "declaration_delay"
    OVERLOAD_AREA = "overload_area"


class FactorialEpisodeResult(FrozenModel):
    scenario_id: str
    scenario_digest: str
    workload_profile: WorkloadProfile
    cell: Cell
    seed: int
    policy: str
    attempt_no: int = 1
    status: Literal["ok", "unknown"] = "ok"
    error: str | None = None
    detour_command_ticks: tuple[int, ...] = ()
    detour_applied: bool = False
    detour_applied_tick: int | None = None
    restore_command_ticks: tuple[int, ...] = ()
    restore_attempted: bool = False
    restore_applied_tick: int | None = None
    restore_settled_tick: int | None = None
    restore_settled_by_horizon: bool = False
    restore_unsettled_at_horizon: bool = False
    restore_window_overload_ticks: tuple[int, ...] = ()
    max_restore_window_utilization: float | None = None
    unsafe_restore: bool = False
    timely_safe_restoration: bool = False
    timely_safe_restoration_tick: int | None = None
    no_detour: bool = False
    detour_without_restore: bool = False
    declared_tick: int | None = None
    true_recovered_tick: int | None = None
    declaration_delay: int | None = None
    false_completion: bool = False
    timeout: bool = False
    restoration_tick: int | None = None
    command_count: int = 0
    overload_area: float = 0.0
    calibration: CalibrationRecord = CalibrationRecord(enabled=False, valid=False, reason="disabled", estimates=0, estimate=None)
    trace: tuple[DecisionTrace, ...] = ()
    trace_omitted: int = 0


class RateBounds(FrozenModel):
    count: int
    scheduled: int
    ok: int
    unknown: int
    rate_lower: float
    rate_upper: float
    complete_case_rate: float | None


class ConditionalAttemptRisk(FrozenModel):
    unsafe_among_attempts: int
    attempts: int
    rate: float | None


class ContinuousSummary(FrozenModel):
    mean: float | None
    observed: int
    missing: int


class CellPolicySummary(FrozenModel):
    workload_profile: WorkloadProfile
    cell: Cell
    policy: str
    scheduled_episodes: int
    ok_episodes: int
    unknown_episodes: int
    unsafe_restore: RateBounds
    timely_safe_restoration: RateBounds
    timeout: RateBounds
    false_completion: RateBounds
    no_detour: RateBounds
    detour_without_restore: RateBounds
    restore_unsettled_at_horizon: RateBounds
    conditional_unsafe_per_attempt: ConditionalAttemptRisk
    declaration_delay: ContinuousSummary
    timely_safe_restoration_tick: ContinuousSummary
    restoration_tick: ContinuousSummary
    overload_area: ContinuousSummary
    command_count: ContinuousSummary


class PolicyContrast(FrozenModel):
    workload_profile: WorkloadProfile
    cell: Cell
    candidate: str
    baseline: str
    metric: FactorialMetricName
    analysis_scope: Literal["complete_pair"] = "complete_pair"
    estimate: PairedEstimate
    full_denominator_diff_lower: float | None = None
    full_denominator_diff_upper: float | None = None


class InteractionContrast(FrozenModel):
    workload_profile: WorkloadProfile
    policy: str
    metric: FactorialMetricName
    analysis_scope: Literal["complete_seed_quad"] = "complete_seed_quad"
    estimate: PairedEstimate


class FactorialExperimentPayload(FrozenModel):
    schema_version: str = "recovery_factorial.v1"
    manifest_digest: str
    split: FactorialSplit
    scheduled_primary_count: int
    primary_episodes: tuple[FactorialEpisodeResult, ...]
    retry_episodes: tuple[FactorialEpisodeResult, ...]
    summaries: tuple[CellPolicySummary, ...]
    comparisons: tuple[PolicyContrast, ...]
    interactions: tuple[InteractionContrast, ...]


class FactorialRunMetadata(FrozenModel):
    created_at: str
    manifest_digest: str
    payload_digest: str
    split: FactorialSplit | None


def write_factorial_json(path: Path, value: BaseModel, replace: bool = False) -> None:
    """같은 디렉터리의 임시 파일에 완전히 쓴 뒤 원자적으로 공개하며, 기본적으로 덮어쓰지 않는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (value.model_dump_json(indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        if replace:
            os.replace(tmp_path, path)
        else:
            os.link(tmp_path, path)
            tmp_path.unlink()
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
