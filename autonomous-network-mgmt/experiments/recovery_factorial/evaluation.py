"""매 틱 제어기 출력(명령·완료 선언)과 평가 전용 TruthSnapshot으로 채점하는 평가기."""

from typing import Final

from recovery_control.simulation import Simulator
from recovery_control.types import DEFAULT_COSTS
from recovery_factorial.artifacts import FactorialEpisodeResult
from recovery_factorial.policies import FactorialPolicySpec, create_factorial_controller
from recovery_factorial.scenarios import FactorialScenarioCase
from recovery_lifecycle.contracts import CalibrationDiagnostics, Controller
from recovery_research.artifacts import CalibrationRecord, CommandRecord, DecisionTrace

TRACE_LIMIT: Final = 96
RESTORATION_HOLD: Final = 10


def _calibration_record(value: CalibrationDiagnostics) -> CalibrationRecord:
    return CalibrationRecord(
        enabled=value.enabled,
        valid=value.valid,
        reason=value.reason,
        estimates=value.estimates,
        estimate=value.estimate,
    )


def evaluate_factorial_episode(
    case: FactorialScenarioCase,
    policy: str,
    controller: Controller,
    attempt_no: int = 1,
) -> FactorialEpisodeResult:
    """제어기에는 Observation과 현재 tick만 전달하고, 모든 지표는 매 틱 직접 채점한다."""
    scenario = case.build_scenario()
    simulator = Simulator(scenario)
    requested_costs = scenario.initial_costs
    previous_costs = scenario.initial_costs

    detour_command_ticks: list[int] = []
    detour_applied = False
    detour_applied_tick: int | None = None

    restore_command_ticks: list[int] = []
    restore_applied_tick: int | None = None
    restore_settled_tick: int | None = None
    restore_window_overload_ticks: list[int] = []
    max_restore_window_util: float | None = None
    restoring = False

    safe_normal_streak_after_restore = 0
    first_safe_normal_10_tick: int | None = None

    declared_tick: int | None = None
    recovered_tick: int | None = None
    legacy_restoration_tick: int | None = None
    legacy_normal_streak = 0
    false_completion = False
    command_count = 0
    overload_area = 0.0

    trace: list[DecisionTrace] = []
    trace_omitted = 0
    previous_reason: tuple[str, str, bool, str] | None = None
    calibration = _calibration_record(CalibrationDiagnostics())

    for _ in range(scenario.horizon):
        delivered = simulator.advance()
        observation = max(delivered, key=lambda item: item.sampled_at, default=None)
        decision = controller.decide(observation, simulator.tick)

        for command in decision.commands:
            previous_cost = requested_costs[command.edge]
            if command.value > previous_cost:
                detour_command_ticks.append(simulator.tick)
            elif command.value < previous_cost:
                restore_command_ticks.append(simulator.tick)
                restoring = True
            requested_costs = requested_costs.with_value(command.edge, command.value)
            simulator.issue(command)
            command_count += 1

        truth = simulator.truth_snapshot()
        overload_area += sum(
            max(load / capacity - 1.0, 0.0)
            for load, capacity in zip(truth.loads.values, truth.capacities.values, strict=True)
        )

        if truth.tick >= scenario.incident_start and truth.costs != DEFAULT_COSTS:
            if not detour_applied:
                detour_applied = True
                detour_applied_tick = truth.tick

        if restore_command_ticks:
            if (
                restore_applied_tick is None
                and previous_costs != DEFAULT_COSTS
                and truth.costs == DEFAULT_COSTS
            ):
                restore_applied_tick = truth.tick
            if restore_settled_tick is None and restore_applied_tick is not None and truth.restored:
                restore_settled_tick = truth.tick

        if restoring:
            util = truth.max_utilization
            max_restore_window_util = util if max_restore_window_util is None else max(max_restore_window_util, util)
            if not truth.loads_safe:
                restore_window_overload_ticks.append(truth.tick)
            restoring = not truth.settled

        if detour_applied and restore_applied_tick is not None:
            if truth.restored and truth.loads_safe:
                safe_normal_streak_after_restore += 1
                if safe_normal_streak_after_restore >= RESTORATION_HOLD and first_safe_normal_10_tick is None:
                    first_safe_normal_10_tick = truth.tick
            else:
                safe_normal_streak_after_restore = 0

        previous_costs = truth.costs

        if truth.tick >= scenario.incident_start:
            if truth.safe and recovered_tick is None:
                recovered_tick = truth.tick
            legacy_normal_streak = legacy_normal_streak + 1 if truth.restored and truth.loads_safe else 0
            if legacy_normal_streak >= RESTORATION_HOLD and legacy_restoration_tick is None:
                legacy_restoration_tick = truth.tick

        first_declaration = decision.declared_complete and declared_tick is None
        if first_declaration:
            declared_tick = truth.tick
            false_completion = not (truth.safe and truth.restored)

        calibration = _calibration_record(decision.calibration)
        reason_key = (decision.phase.value, decision.reason, calibration.valid, calibration.reason)
        if reason_key != previous_reason or decision.commands or first_declaration or truth.tick == scenario.horizon:
            point = DecisionTrace(
                tick=truth.tick,
                sampled_at=observation.sampled_at if observation else None,
                phase=decision.phase.value,
                reason=decision.reason,
                commands=tuple(CommandRecord(edge=command.edge, value=command.value) for command in decision.commands),
                declared_complete=decision.declared_complete,
                evidence=decision.evidence,
                calibration=calibration,
                truth_settled=truth.settled,
                truth_max_utilization=truth.max_utilization,
            )
            if len(trace) < TRACE_LIMIT:
                trace.append(point)
            else:
                trace[-1] = point
                trace_omitted += 1
        previous_reason = reason_key

    restore_attempted = len(restore_command_ticks) > 0
    restore_settled_by_horizon = restore_attempted and (not restoring)
    restore_unsettled_at_horizon = restore_attempted and restoring
    unsafe_restore = len(restore_window_overload_ticks) > 0
    timely_safe_restoration = (
        detour_applied
        and restore_attempted
        and (not unsafe_restore)
        and (first_safe_normal_10_tick is not None)
    )
    timely_safe_restoration_tick = first_safe_normal_10_tick
    delay = declared_tick - recovered_tick if declared_tick is not None and recovered_tick is not None else None

    return FactorialEpisodeResult(
        scenario_id=case.scenario_id,
        scenario_digest=case.digest,
        workload_profile=case.workload_profile,
        cell=case.cell,
        seed=scenario.seed,
        policy=policy,
        attempt_no=attempt_no,
        status="ok",
        error=None,
        detour_command_ticks=tuple(detour_command_ticks),
        detour_applied=detour_applied,
        detour_applied_tick=detour_applied_tick,
        restore_command_ticks=tuple(restore_command_ticks),
        restore_attempted=restore_attempted,
        restore_applied_tick=restore_applied_tick,
        restore_settled_tick=restore_settled_tick,
        restore_settled_by_horizon=restore_settled_by_horizon,
        restore_unsettled_at_horizon=restore_unsettled_at_horizon,
        restore_window_overload_ticks=tuple(restore_window_overload_ticks),
        max_restore_window_utilization=max_restore_window_util,
        unsafe_restore=unsafe_restore,
        timely_safe_restoration=timely_safe_restoration,
        timely_safe_restoration_tick=timely_safe_restoration_tick,
        no_detour=not detour_applied,
        detour_without_restore=detour_applied and (not restore_attempted),
        declared_tick=declared_tick,
        true_recovered_tick=recovered_tick,
        declaration_delay=delay,
        false_completion=false_completion,
        timeout=declared_tick is None,
        restoration_tick=legacy_restoration_tick,
        command_count=command_count,
        overload_area=overload_area,
        calibration=calibration,
        trace=tuple(trace),
        trace_omitted=trace_omitted,
    )


def evaluate_factorial_episode_safe(
    case: FactorialScenarioCase,
    policy: str,
    controller: Controller,
    attempt_no: int = 1,
) -> FactorialEpisodeResult:
    """실행 중 인프라/런타임 예외가 발생하면 결과 미상(unknown)으로 보존한다."""
    try:
        return evaluate_factorial_episode(case, policy, controller, attempt_no=attempt_no)
    except Exception as exc:  # noqa: BLE001
        return FactorialEpisodeResult(
            scenario_id=case.scenario_id,
            scenario_digest=case.digest,
            workload_profile=case.workload_profile,
            cell=case.cell,
            seed=case.config.seed,
            policy=policy,
            attempt_no=attempt_no,
            status="unknown",
            error=f"{type(exc).__name__}: {exc}",
        )


def run_factorial_episode(
    case: FactorialScenarioCase,
    spec: FactorialPolicySpec,
    attempt_no: int = 1,
) -> FactorialEpisodeResult:
    controller = create_factorial_controller(spec)
    return evaluate_factorial_episode_safe(case, spec.name, controller, attempt_no=attempt_no)
