"""네 조건 실험의 전체 분모 비율 범위, 시드 군집 대응 비교 및 2×2 상호작용 집계."""

from collections.abc import Callable, Sequence
from math import fsum
from typing import Final, assert_never

from recovery_factorial.artifacts import (
    CellPolicySummary,
    ConditionalAttemptRisk,
    ContinuousSummary,
    FactorialEpisodeResult,
    FactorialExperimentPayload,
    FactorialMetricName,
    InteractionContrast,
    PolicyContrast,
    RateBounds,
)
from recovery_factorial.scenarios import (
    CELLS,
    Cell,
    FactorialScenarioCase,
    FactorialSplit,
    WorkloadProfile,
)
from recovery_research.manifest import EvaluationError
from recovery_research.statistics import BootstrapConfig, PairValue, paired_estimate

CONTRAST_METRICS: Final = (
    FactorialMetricName.UNSAFE_RESTORE,
    FactorialMetricName.TIMELY_SAFE_RESTORATION,
    FactorialMetricName.TIMEOUT,
    FactorialMetricName.FALSE_COMPLETION,
    FactorialMetricName.DECLARATION_DELAY,
    FactorialMetricName.OVERLOAD_AREA,
)

BINARY_METRICS: Final = frozenset(
    {
        FactorialMetricName.UNSAFE_RESTORE,
        FactorialMetricName.TIMELY_SAFE_RESTORATION,
        FactorialMetricName.TIMEOUT,
        FactorialMetricName.FALSE_COMPLETION,
    }
)

BASE_POLICY_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ("sink_cut_forecast", "calibrated_forecast"),
    ("sink_ratio_forecast", "calibrated_forecast"),
    ("feasible_set_forecast", "calibrated_forecast"),
    ("feasible_set_forecast", "sink_cut_forecast"),
    ("sink_ratio_forecast", "sink_cut_forecast"),
    ("feasible_set_forecast", "sink_ratio_forecast"),
    ("calibrated_forecast", "verified"),
    ("calibrated_forecast", "forecast"),
    ("feasible_set_forecast", "verified"),
    ("feasible_set_forecast", "forecast"),
)

MID97_POLICY_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ("feasible_set_forecast", "sink_cut_forecast"),
    ("sink_ratio_forecast", "sink_cut_forecast"),
    ("feasible_set_forecast", "sink_ratio_forecast"),
)


def episode_metric_value(episode: FactorialEpisodeResult, metric: FactorialMetricName) -> float | None:
    if episode.status != "ok":
        return None
    match metric:
        case FactorialMetricName.UNSAFE_RESTORE:
            return float(episode.unsafe_restore)
        case FactorialMetricName.TIMELY_SAFE_RESTORATION:
            return float(episode.timely_safe_restoration)
        case FactorialMetricName.TIMEOUT:
            return float(episode.timeout)
        case FactorialMetricName.FALSE_COMPLETION:
            return float(episode.false_completion)
        case FactorialMetricName.DECLARATION_DELAY:
            return float(episode.declaration_delay) if episode.declaration_delay is not None else None
        case FactorialMetricName.OVERLOAD_AREA:
            return episode.overload_area
        case unreachable:
            assert_never(unreachable)


def _rate_bounds(rows: Sequence[FactorialEpisodeResult], pred: Callable[[FactorialEpisodeResult], bool]) -> RateBounds:
    scheduled = len(rows)
    ok_rows = [row for row in rows if row.status == "ok"]
    ok = len(ok_rows)
    unknown = scheduled - ok
    count = sum(1 for row in ok_rows if pred(row))
    return RateBounds(
        count=count,
        scheduled=scheduled,
        ok=ok,
        unknown=unknown,
        rate_lower=count / scheduled if scheduled else 0.0,
        rate_upper=(count + unknown) / scheduled if scheduled else 0.0,
        complete_case_rate=count / ok if ok > 0 else None,
    )


def _continuous_summary(
    rows: Sequence[FactorialEpisodeResult],
    getter: Callable[[FactorialEpisodeResult], float | int | None],
) -> ContinuousSummary:
    values = [float(val) for row in rows if row.status == "ok" and (val := getter(row)) is not None]
    observed = len(values)
    return ContinuousSummary(
        mean=fsum(values) / observed if observed > 0 else None,
        observed=observed,
        missing=len(rows) - observed,
    )


def _summary_rate_for_metric(summary: CellPolicySummary, metric: FactorialMetricName) -> RateBounds | None:
    match metric:
        case FactorialMetricName.UNSAFE_RESTORE:
            return summary.unsafe_restore
        case FactorialMetricName.TIMELY_SAFE_RESTORATION:
            return summary.timely_safe_restoration
        case FactorialMetricName.TIMEOUT:
            return summary.timeout
        case FactorialMetricName.FALSE_COMPLETION:
            return summary.false_completion
        case FactorialMetricName.DECLARATION_DELAY | FactorialMetricName.OVERLOAD_AREA:
            return None
        case unreachable:
            assert_never(unreachable)


def summarize_cell_policy(
    profile: WorkloadProfile,
    cell: Cell,
    policy: str,
    rows: Sequence[FactorialEpisodeResult],
) -> CellPolicySummary:
    ok_rows = [row for row in rows if row.status == "ok"]
    attempts = sum(1 for row in ok_rows if row.restore_attempted)
    unsafe_among_attempts = sum(1 for row in ok_rows if row.restore_attempted and row.unsafe_restore)
    return CellPolicySummary(
        workload_profile=profile,
        cell=cell,
        policy=policy,
        scheduled_episodes=len(rows),
        ok_episodes=len(ok_rows),
        unknown_episodes=len(rows) - len(ok_rows),
        unsafe_restore=_rate_bounds(rows, lambda r: r.unsafe_restore),
        timely_safe_restoration=_rate_bounds(rows, lambda r: r.timely_safe_restoration),
        timeout=_rate_bounds(rows, lambda r: r.timeout),
        false_completion=_rate_bounds(rows, lambda r: r.false_completion),
        no_detour=_rate_bounds(rows, lambda r: r.no_detour),
        detour_without_restore=_rate_bounds(rows, lambda r: r.detour_without_restore),
        restore_unsettled_at_horizon=_rate_bounds(rows, lambda r: r.restore_unsettled_at_horizon),
        conditional_unsafe_per_attempt=ConditionalAttemptRisk(
            unsafe_among_attempts=unsafe_among_attempts,
            attempts=attempts,
            rate=unsafe_among_attempts / attempts if attempts > 0 else None,
        ),
        declaration_delay=_continuous_summary(rows, lambda r: r.declaration_delay),
        timely_safe_restoration_tick=_continuous_summary(rows, lambda r: r.timely_safe_restoration_tick),
        restoration_tick=_continuous_summary(rows, lambda r: r.restoration_tick),
        overload_area=_continuous_summary(rows, lambda r: r.overload_area),
        command_count=_continuous_summary(rows, lambda r: r.command_count),
    )


def build_factorial_payload(
    manifest_digest: str,
    split: FactorialSplit,
    scheduled_specs: Sequence[tuple[FactorialScenarioCase, str]],
    episodes: Sequence[FactorialEpisodeResult],
    bootstrap: BootstrapConfig,
) -> FactorialExperimentPayload:
    """attempt_no=1 1차 결과를 예정 키와 정확히 대조하고 재시도는 별도로 보존한다."""
    primary_list = [row for row in episodes if row.attempt_no == 1]
    retry_list = [row for row in episodes if row.attempt_no > 1]
    if any(row.attempt_no < 1 for row in episodes):
        raise EvaluationError("attempt_no must be >= 1")

    expected_map: dict[tuple[str, str], FactorialScenarioCase] = {}
    for case, policy in scheduled_specs:
        key = (case.scenario_id, policy)
        if key in expected_map:
            raise EvaluationError(f"duplicate scheduled key: {key}")
        expected_map[key] = case

    seen_primary: set[tuple[str, str]] = set()
    for row in primary_list:
        key = (row.scenario_id, row.policy)
        if key in seen_primary:
            raise EvaluationError(f"duplicate primary attempt_no=1 key: {key}")
        seen_primary.add(key)

    if seen_primary != set(expected_map):
        missing = sorted(set(expected_map) - seen_primary)[:5]
        extra = sorted(seen_primary - set(expected_map))[:5]
        raise EvaluationError(f"incomplete or unexpected primary keys (missing={missing}, extra={extra})")

    for row in primary_list:
        case = expected_map[(row.scenario_id, row.policy)]
        if (
            row.seed != case.config.seed
            or row.cell != case.cell
            or row.workload_profile != case.workload_profile
            or row.scenario_digest != case.digest
        ):
            raise EvaluationError(f"episode metadata mismatch for {row.scenario_id}/{row.policy}")

    # Validate retry keys belong to scheduled keys and have distinct (scenario_id, policy, attempt_no)
    seen_retries: set[tuple[str, str, int]] = set()
    for row in retry_list:
        base_key = (row.scenario_id, row.policy)
        if base_key not in expected_map:
            raise EvaluationError(f"retry key not in scheduled specs: {base_key}")
        retry_key = (row.scenario_id, row.policy, row.attempt_no)
        if retry_key in seen_retries:
            raise EvaluationError(f"duplicate retry key: {retry_key}")
        seen_retries.add(retry_key)

    grouped: dict[tuple[WorkloadProfile, Cell, str], list[FactorialEpisodeResult]] = {}
    profiles_seen: list[WorkloadProfile] = []
    policies_by_profile: dict[WorkloadProfile, list[str]] = {}
    for case, policy in scheduled_specs:
        if case.workload_profile not in profiles_seen:
            profiles_seen.append(case.workload_profile)
            policies_by_profile[case.workload_profile] = []
        if policy not in policies_by_profile[case.workload_profile]:
            policies_by_profile[case.workload_profile].append(policy)
        grouped.setdefault((case.workload_profile, case.cell, policy), [])

    for row in primary_list:
        grouped[(row.workload_profile, row.cell, row.policy)].append(row)

    summaries: list[CellPolicySummary] = []
    summary_by_key: dict[tuple[WorkloadProfile, Cell, str], CellPolicySummary] = {}
    for profile in profiles_seen:
        for cell in CELLS:
            for policy in policies_by_profile[profile]:
                rows = grouped.get((profile, cell, policy), [])
                if not rows:
                    continue
                summary = summarize_cell_policy(profile, cell, policy, rows)
                summaries.append(summary)
                summary_by_key[(profile, cell, policy)] = summary

    comparisons: list[PolicyContrast] = []
    for profile in profiles_seen:
        pair_list = BASE_POLICY_PAIRS if profile == WorkloadProfile.BASE else MID97_POLICY_PAIRS
        available = set(policies_by_profile[profile])
        for cell in CELLS:
            for cand_name, base_name in pair_list:
                if cand_name not in available or base_name not in available:
                    continue
                cand_rows = grouped[(profile, cell, cand_name)]
                base_rows = grouped[(profile, cell, base_name)]
                cand_summary = summary_by_key[(profile, cell, cand_name)]
                base_summary = summary_by_key[(profile, cell, base_name)]
                for metric in CONTRAST_METRICS:
                    cand_vals = tuple(PairValue(r.seed, r.scenario_id, episode_metric_value(r, metric)) for r in cand_rows)
                    base_vals = tuple(PairValue(r.seed, r.scenario_id, episode_metric_value(r, metric)) for r in base_rows)
                    est = paired_estimate(cand_vals, base_vals, bootstrap)
                    diff_low: float | None = None
                    diff_high: float | None = None
                    if metric in BINARY_METRICS:
                        c_rate = _summary_rate_for_metric(cand_summary, metric)
                        b_rate = _summary_rate_for_metric(base_summary, metric)
                        if c_rate is not None and b_rate is not None:
                            diff_low = c_rate.rate_lower - b_rate.rate_upper
                            diff_high = c_rate.rate_upper - b_rate.rate_lower
                    comparisons.append(
                        PolicyContrast(
                            workload_profile=profile,
                            cell=cell,
                            candidate=cand_name,
                            baseline=base_name,
                            metric=metric,
                            estimate=est,
                            full_denominator_diff_lower=diff_low,
                            full_denominator_diff_upper=diff_high,
                        )
                    )

    interactions: list[InteractionContrast] = []
    for profile in profiles_seen:
        for policy in policies_by_profile[profile]:
            if not all((profile, cell, policy) in grouped for cell in CELLS):
                continue
            by_cell_seed = {
                cell: {row.seed: row for row in grouped[(profile, cell, policy)]}
                for cell in CELLS
            }
            all_seeds = sorted(set(by_cell_seed[Cell.C00]))
            for metric in CONTRAST_METRICS:
                cand_vals_list: list[PairValue] = []
                zero_vals_list: list[PairValue] = []
                for seed in all_seeds:
                    vals = [episode_metric_value(by_cell_seed[cell][seed], metric) for cell in CELLS]
                    sid = f"{profile.value}:seed{seed}:interaction"
                    if any(v is None for v in vals):
                        cand_vals_list.append(PairValue(seed, sid, None))
                        zero_vals_list.append(PairValue(seed, sid, None))
                    else:
                        v00, v10, v01, v11 = vals
                        assert v00 is not None and v10 is not None and v01 is not None and v11 is not None
                        delta = (v11 - v10) - (v01 - v00)
                        cand_vals_list.append(PairValue(seed, sid, delta))
                        zero_vals_list.append(PairValue(seed, sid, 0.0))
                est = paired_estimate(cand_vals_list, zero_vals_list, bootstrap)
                interactions.append(
                    InteractionContrast(
                        workload_profile=profile,
                        policy=policy,
                        metric=metric,
                        estimate=est,
                    )
                )

    return FactorialExperimentPayload(
        manifest_digest=manifest_digest,
        split=split,
        scheduled_primary_count=len(expected_map),
        primary_episodes=tuple(primary_list),
        retry_episodes=tuple(retry_list),
        summaries=tuple(summaries),
        comparisons=tuple(comparisons),
        interactions=tuple(interactions),
    )
