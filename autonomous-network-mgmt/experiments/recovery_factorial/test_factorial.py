"""네 조건 제어기·평가기·집계·경계 조건·지속 저널·잠금·동결 회귀 테스트."""

import fcntl
from math import isclose
import os
from pathlib import Path
import tempfile
from typing import Final

from recovery_control.routing import blend_routes, forwarding_loads, route_plan
from recovery_control.types import (
    DEFAULT_CAPACITIES,
    DEFAULT_COSTS,
    DETOUR_COMMAND,
    RESTORE_COMMAND,
    CostCommand,
    Demands,
    LinkValues,
    Observation,
)
from recovery_factorial.aggregation import build_factorial_payload
from recovery_factorial.artifacts import (
    FactorialEpisodeResult,
    FactorialExperimentPayload,
    FactorialMetricName,
)
from recovery_factorial.controllers import (
    LinkObservationForecast,
    SinkCutForecast,
    SinkRatioForecast,
)
from recovery_factorial.evaluation import (
    evaluate_factorial_episode,
    evaluate_factorial_episode_safe,
    run_factorial_episode,
)
from recovery_factorial.manifest import build_factorial_banks, load_factorial_manifest
from recovery_factorial.policies import (
    BASE_POLICY_NAMES,
    MID97_POLICY_NAMES,
    POLICY_BY_NAME,
    FactorialPolicySpec,
    create_factorial_controller,
)
from recovery_factorial.runner import (
    JournalEntry,
    freeze_factorial,
    run_frozen_factorial,
    scheduled_pairs_for_split,
    write_factorial_report,
)
from recovery_factorial.scenarios import (
    DEV_SEEDS,
    TEST_SEEDS,
    Cell,
    FactorialScenarioCase,
    FactorialSplit,
    WorkloadProfile,
    factorial_case,
    profile_cases,
    verify_profile_exogenous_pairing,
    verify_seed_disjointness,
)
from recovery_lifecycle.contracts import CalibrationDiagnostics, Decision, Phase
from recovery_research.manifest import EvaluationError
from recovery_research.statistics import BootstrapConfig


DETOUR_COSTS: Final = DEFAULT_COSTS.with_value("a-b", 100.0)


def _obs(
    loads: tuple[float, ...],
    reported: tuple[float, float],
    *,
    costs: LinkValues = DETOUR_COSTS,
    background_via_source: bool = True,
    sampled_at: int = 10,
) -> Observation:
    return Observation(
        sampled_at=sampled_at,
        arrived_at=sampled_at,
        loads=LinkValues(loads),
        costs=costs,
        capacities=DEFAULT_CAPACITIES,
        reported_demands=Demands(reported[0], reported[1]),
        background_via_source=background_via_source,
    )


class _ScriptedController:
    """특정 틱에 지정한 명령과 완료 선언을 내보내는 테스트 전용 제어기."""

    def __init__(
        self,
        commands_at: dict[int, tuple[CostCommand, ...]],
        declare_at: int | None = None,
        raise_at: int | None = None,
    ) -> None:
        self._commands_at = commands_at
        self._declare_at = declare_at
        self._raise_at = raise_at

    def decide(self, observation: Observation | None, now: int) -> Decision:
        _ = observation
        if self._raise_at is not None and now == self._raise_at:
            raise RuntimeError(f"injected infrastructure failure at tick {now}")
        cmds = self._commands_at.get(now, ())
        declared = self._declare_at is not None and now >= self._declare_at
        phase = Phase.COMPLETED if declared else Phase.MONITOR
        return Decision(
            commands=cmds,
            declared_complete=declared,
            phase=phase,
            evidence=(),
            reason="scripted",
            calibration=CalibrationDiagnostics(),
        )


def test_cost_transition_and_unsafe_tick_preservation() -> None:
    """실제 비용 전이 시각 기록과 위험 복귀 후 10틱 도달 시각 보존을 검증한다."""
    case = factorial_case(2000, Cell.C11, WorkloadProfile.BASE)

    # 반례 A: 8틱 우회 요청(11틱 적용), 9틱 복귀 요청(12틱 적용, 15틱 수렴 완료)
    # 10틱은 아직 우회 적용 전 기본 비용이므로 restore_applied_tick이 10이 아니라 12여야 한다.
    res_fast = evaluate_factorial_episode(
        case,
        "fast_detour_restore",
        _ScriptedController({8: (DETOUR_COMMAND,), 9: (RESTORE_COMMAND,)}),
    )
    assert res_fast.detour_command_ticks == (8,)
    assert res_fast.restore_command_ticks == (9,)
    assert res_fast.detour_applied_tick == 11
    assert res_fast.restore_applied_tick == 12
    assert res_fast.restore_settled_tick == 15

    # 반례 B: calibrated_forecast가 위험 복귀한 뒤 42틱에 정상 10틱을 채우면
    # timely_safe_restoration은 False지만 도달 시각(42)은 지우지 않고 보존해야 한다.
    cal_ctrl = create_factorial_controller(POLICY_BY_NAME["calibrated_forecast"])
    res_cal = evaluate_factorial_episode(case, "calibrated_forecast", cal_ctrl)
    assert res_cal.unsafe_restore is True
    assert res_cal.timely_safe_restoration is False
    assert res_cal.timely_safe_restoration_tick == 42
    print("PASS test_cost_transition_and_unsafe_tick_preservation")


def test_seeds_profiles_and_keys() -> None:
    verify_seed_disjointness()
    assert len(DEV_SEEDS) == 20 and DEV_SEEDS[0] == 2000 and DEV_SEEDS[-1] == 2019
    assert len(TEST_SEEDS) == 200 and TEST_SEEDS[0] == 3000 and TEST_SEEDS[-1] == 3199

    banks = build_factorial_banks()
    by_name = {b.bank_name: b for b in banks}
    assert len(by_name[FactorialSplit.DEV_BASE].cases) == 80
    assert len(by_name[FactorialSplit.DEV_BASE].policy_names) == 6
    assert len(by_name[FactorialSplit.DEV_MID97].cases) == 80
    assert len(by_name[FactorialSplit.DEV_MID97].policy_names) == 3
    assert len(by_name[FactorialSplit.TEST].cases) == 800
    assert len(by_name[FactorialSplit.TEST].policy_names) == 6

    c_base = factorial_case(2000, Cell.C11, WorkloadProfile.BASE)
    c_mid = factorial_case(2000, Cell.C11, WorkloadProfile.MID97)
    assert c_base.scenario_id == "base:seed2000:C11"
    assert c_mid.scenario_id == "mid97:seed2000:C11"
    s_base = c_base.build_scenario()
    s_mid = c_mid.build_scenario()
    end = s_base.incident_end
    for tick in range(s_base.horizon + 1):
        eb = s_base.exogenous_at(tick)
        em = s_mid.exogenous_at(tick)
        assert isclose(eb.demands.background, em.demands.background, abs_tol=1e-12)
        if end <= tick < end + 12:
            assert em.demands.target > 90.0 and eb.demands.target < 40.0
        else:
            assert isclose(eb.demands.target, em.demands.target, abs_tol=1e-12)
    verify_profile_exogenous_pairing(profile_cases((2000, 2001), WorkloadProfile.BASE))
    verify_profile_exogenous_pairing(profile_cases((2000, 2001), WorkloadProfile.MID97))
    print("PASS test_seeds_profiles_and_keys")


def test_static_examples_and_rejection_guards() -> None:
    def check_safe(name: str, obs: Observation) -> bool:
        ctrl = create_factorial_controller(POLICY_BY_NAME[name])
        return ctrl._safe(obs)  # type: ignore[attr-defined]

    peak_obs = _obs((15.0, 195.0, 0.0, 180.0, 0.0), (99.0, 8.25))
    assert check_safe("verified", peak_obs) is True
    assert check_safe("forecast", peak_obs) is True
    assert check_safe("sink_cut_forecast", peak_obs) is False
    assert check_safe("sink_ratio_forecast", peak_obs) is False
    assert check_safe("feasible_set_forecast", peak_obs) is False

    norm_obs = _obs((15.0, 50.0, 0.0, 35.0, 0.0), (19.25, 8.25))
    for name in BASE_POLICY_NAMES:
        if name == "calibrated_forecast":
            continue
        assert check_safe(name, norm_obs) is True

    mid_obs = _obs((15.0, 112.0, 0.0, 97.0, 0.0), (53.35, 8.25))
    assert check_safe("sink_cut_forecast", mid_obs) is True
    assert check_safe("sink_ratio_forecast", mid_obs) is False
    assert check_safe("feasible_set_forecast", mid_obs) is False

    bad_recon = _obs((5.0, 50.0, 10.0, 35.0, 0.0), (19.25, 8.25))
    assert check_safe("feasible_set_forecast", bad_recon) is False

    bad_share = _obs((40.0, 20.0, 30.0, 10.0, 0.0), (22.0, 5.5))
    assert check_safe("feasible_set_forecast", bad_share) is False

    zero_denom = _obs((15.0, 50.0, 0.0, 35.0, 0.0), (0.0, 8.25))
    assert check_safe("sink_ratio_forecast", zero_denom) is False
    assert check_safe("feasible_set_forecast", zero_denom) is True

    # 유한하지만 합이 inf로 넘치는 극단 링크 부하: ContractError 대신 안전 보류(False) 반환
    overflow_obs = _obs(
        (1e308, 1e308, 1e308, 1e308, 0.0),
        (10.0, 5.0),
        background_via_source=False,
    )
    assert check_safe("sink_cut_forecast", overflow_obs) is False
    assert check_safe("sink_ratio_forecast", overflow_obs) is False
    assert check_safe("feasible_set_forecast", overflow_obs) is False

    for bg_via in (False, True):
        r0 = route_plan(DEFAULT_COSTS, bg_via)
        r1 = route_plan(DEFAULT_COSTS.with_value("a-b", 100.0), bg_via)
        for alpha in (0.0, 0.25, 0.5, 0.75, 1.0):
            blended = blend_routes(r0, r1, alpha)
            dem = Demands(35.0, 15.0)
            loads = forwarding_loads(blended, dem)
            obs = _obs(loads.values, (35.0 * 0.55, 15.0 * 0.55), background_via_source=bg_via)
            c_cut = SinkCutForecast()
            c_ratio = SinkRatioForecast()
            c_link = LinkObservationForecast()
            assert c_cut._safe(obs) is True
            assert c_ratio._safe(obs) is True
            assert c_link._safe(obs) is True
            assert c_link.calibration.valid and c_link.calibration.reason == "link_closed_form"
    print("PASS test_static_examples_and_rejection_guards")


def test_counterexamples_and_111_112_boundary() -> None:
    case = factorial_case(2000, Cell.C11, WorkloadProfile.BASE)

    # 반례 1: 무조치 (우회 미발행)
    res_noop = evaluate_factorial_episode(case, "noop", _ScriptedController({}))
    assert res_noop.no_detour is True
    assert res_noop.restore_attempted is False
    assert res_noop.unsafe_restore is False
    assert res_noop.restoration_tick is not None
    assert res_noop.timely_safe_restoration is False
    assert res_noop.timely_safe_restoration_tick is None

    # 반례 2: 우회 고착 (복귀 미시도)
    res_stuck = evaluate_factorial_episode(case, "stuck", _ScriptedController({9: (DETOUR_COMMAND,)}))
    assert res_stuck.detour_applied is True
    assert res_stuck.detour_applied_tick == 12
    assert res_stuck.restore_attempted is False
    assert res_stuck.detour_without_restore is True
    assert res_stuck.timely_safe_restoration is False
    assert res_stuck.timeout is True

    # 반례 3: 피크 중 조기 복귀 후 자연 회복 -> 도달 시각 보존, 성공 여부는 False
    res_early = evaluate_factorial_episode(
        case,
        "early",
        _ScriptedController({9: (DETOUR_COMMAND,), 15: (RESTORE_COMMAND,)}, declare_at=45),
    )
    assert res_early.detour_applied is True
    assert res_early.restore_attempted is True
    assert res_early.unsafe_restore is True
    assert len(res_early.restore_window_overload_ticks) > 0
    assert res_early.restoration_tick is not None
    assert res_early.false_completion is False
    assert res_early.timely_safe_restoration is False
    assert res_early.timely_safe_restoration_tick is not None

    # 반례 4a: 111틱 경계 (111..120 연속 10틱 -> 성공)
    res_111 = evaluate_factorial_episode(
        case,
        "boundary_111",
        _ScriptedController({9: (DETOUR_COMMAND,), 105: (RESTORE_COMMAND,)}, declare_at=120),
    )
    assert res_111.restore_applied_tick == 108
    assert res_111.restore_settled_tick == 111
    assert res_111.unsafe_restore is False
    assert res_111.timely_safe_restoration is True
    assert res_111.timely_safe_restoration_tick == 120

    # 반례 4b: 112틱 경계 (112..120 연속 9틱 -> 실패)
    res_112 = evaluate_factorial_episode(
        case,
        "boundary_112",
        _ScriptedController({9: (DETOUR_COMMAND,), 106: (RESTORE_COMMAND,)}, declare_at=120),
    )
    assert res_112.restore_applied_tick == 109
    assert res_112.restore_settled_tick == 112
    assert res_112.unsafe_restore is False
    assert res_112.timely_safe_restoration is False
    assert res_112.timely_safe_restoration_tick is None

    # 반례 4c: 호라이즌 말미 미수렴 (t=118 발행 -> effective_at=121 > 120)
    res_unsettled = evaluate_factorial_episode(
        case,
        "boundary_118",
        _ScriptedController({9: (DETOUR_COMMAND,), 118: (RESTORE_COMMAND,)}),
    )
    assert res_unsettled.restore_attempted is True
    assert res_unsettled.restore_settled_by_horizon is False
    assert res_unsettled.restore_unsettled_at_horizon is True
    assert res_unsettled.timely_safe_restoration is False
    print("PASS test_counterexamples_and_111_112_boundary")


def test_unknown_retry_duplicate_missing_and_interaction() -> None:
    seeds = (2000, 2001)
    cases = profile_cases(seeds, WorkloadProfile.BASE)
    pols = ("calibrated_forecast", "feasible_set_forecast")
    scheduled = tuple((c, p) for c in cases for p in pols)

    episodes = []
    for case, pol in scheduled:
        if case.scenario_id == "base:seed2000:C11" and pol == "calibrated_forecast":
            ep1 = evaluate_factorial_episode_safe(case, pol, _ScriptedController({}, raise_at=5), attempt_no=1)
            assert ep1.status == "unknown" and ep1.attempt_no == 1 and ep1.error is not None
            ep2 = evaluate_factorial_episode_safe(case, pol, create_factorial_controller(POLICY_BY_NAME[pol]), attempt_no=2)
            assert ep2.status == "ok" and ep2.attempt_no == 2
            episodes.extend([ep1, ep2])
        else:
            episodes.append(evaluate_factorial_episode_safe(case, pol, create_factorial_controller(POLICY_BY_NAME[pol]), attempt_no=1))

    payload = build_factorial_payload("dummy_digest", FactorialSplit.DEV_BASE, scheduled, episodes, BootstrapConfig(replicates=200))
    assert payload.scheduled_primary_count == len(scheduled)
    assert len(payload.primary_episodes) == len(scheduled)
    assert len(payload.retry_episodes) == 1
    assert payload.retry_episodes[0].attempt_no == 2

    c11_cal = next(s for s in payload.summaries if s.cell == Cell.C11 and s.policy == "calibrated_forecast")
    assert c11_cal.scheduled_episodes == 2
    assert c11_cal.ok_episodes == 1
    assert c11_cal.unknown_episodes == 1
    assert isclose(c11_cal.unsafe_restore.rate_upper - c11_cal.unsafe_restore.rate_lower, 0.5, abs_tol=1e-12)

    c11_contrast = next(
        c for c in payload.comparisons
        if c.cell == Cell.C11 and c.candidate == "feasible_set_forecast" and c.baseline == "calibrated_forecast"
        and c.metric == FactorialMetricName.UNSAFE_RESTORE
    )
    assert c11_contrast.estimate.missing_pairs == 1
    assert c11_contrast.estimate.paired_episodes == 1
    assert c11_contrast.full_denominator_diff_lower is not None and c11_contrast.full_denominator_diff_upper is not None
    assert c11_contrast.full_denominator_diff_lower <= c11_contrast.full_denominator_diff_upper

    cal_int = next(
        it for it in payload.interactions
        if it.policy == "calibrated_forecast" and it.metric == FactorialMetricName.UNSAFE_RESTORE
    )
    assert cal_int.estimate.total_pairs == 2
    assert cal_int.estimate.paired_episodes == 1
    assert cal_int.estimate.missing_pairs == 1

    single_case = factorial_case(2000, Cell.C00, WorkloadProfile.BASE)
    ep_zero_att = evaluate_factorial_episode(single_case, "stuck", _ScriptedController({9: (DETOUR_COMMAND,)}))
    p_zero = build_factorial_payload("d", FactorialSplit.DEV_BASE, ((single_case, "stuck"),), (ep_zero_att,), BootstrapConfig(replicates=50))
    assert p_zero.summaries[0].conditional_unsafe_per_attempt.attempts == 0
    assert p_zero.summaries[0].conditional_unsafe_per_attempt.rate is None

    try:
        build_factorial_payload("d", FactorialSplit.DEV_BASE, scheduled, [*episodes, episodes[0]], BootstrapConfig(replicates=50))
        raise AssertionError("expected duplicate key error")
    except EvaluationError as err:
        assert "duplicate primary" in str(err)

    try:
        build_factorial_payload("d", FactorialSplit.DEV_BASE, scheduled, episodes[1:], BootstrapConfig(replicates=50))
        raise AssertionError("expected missing key error")
    except EvaluationError as err:
        assert "incomplete" in str(err)

    tampered = episodes[0].model_copy(update={"seed": 9999})
    try:
        build_factorial_payload("d", FactorialSplit.DEV_BASE, scheduled, [tampered, *episodes[1:]], BootstrapConfig(replicates=50))
        raise AssertionError("expected metadata mismatch error")
    except EvaluationError as err:
        assert "metadata mismatch" in str(err)
    print("PASS test_unknown_retry_duplicate_missing_and_interaction")


def test_journal_resume_lock_and_report_protection() -> None:
    with tempfile.TemporaryDirectory(prefix="factorial-journal-") as tmp:
        out = Path(tmp) / "run1"
        manifest_path = freeze_factorial(out)
        manifest = load_factorial_manifest(manifest_path)

        # 비어있지 않은 디렉터리 재동결 거부
        try:
            freeze_factorial(out)
            raise AssertionError("expected non-empty freeze error")
        except EvaluationError:
            pass

        # 중단 재개 검증: 0번 완료, 1번 시작만 기록(중단) + 끝에 잘린 미완성 한 줄 추가
        scheduled = scheduled_pairs_for_split(manifest, FactorialSplit.DEV_MID97)
        case0, pol0 = scheduled[0]
        case1, pol1 = scheduled[1]
        ep0 = run_factorial_episode(case0, POLICY_BY_NAME[pol0], attempt_no=1)

        journal = out / "attempts.journal.jsonl"
        seed_entries = [
            JournalEntry(
                event="start",
                manifest_digest=manifest.digest,
                split=FactorialSplit.DEV_MID97,
                scenario_id=case0.scenario_id,
                policy=pol0,
                attempt_no=1,
                timestamp="2026-12-09T00:00:00+00:00",
            ),
            JournalEntry(
                event="complete",
                manifest_digest=manifest.digest,
                split=FactorialSplit.DEV_MID97,
                scenario_id=case0.scenario_id,
                policy=pol0,
                attempt_no=1,
                timestamp="2026-12-09T00:00:01+00:00",
                result=ep0,
            ),
            JournalEntry(
                event="start",
                manifest_digest=manifest.digest,
                split=FactorialSplit.DEV_MID97,
                scenario_id=case1.scenario_id,
                policy=pol1,
                attempt_no=1,
                timestamp="2026-12-09T00:00:02+00:00",
            ),
        ]
        # 중간 손상 거부 확인
        journal.write_text(
            seed_entries[0].model_dump_json() + "\n{CORRUPTED_MIDDLE_LINE\n" + seed_entries[1].model_dump_json() + "\n",
            encoding="utf-8",
        )
        try:
            run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97)
            raise AssertionError("expected middle-line corruption refusal")
        except EvaluationError as err:
            assert "corrupted" in str(err)

        # 마지막 행에 개행까지 포함된 잘못된 JSON은 거부해야 함
        journal.write_text(
            seed_entries[0].model_dump_json() + '\n{"event":"complete","corrupted_with_newline\n',
            encoding="utf-8",
        )
        try:
            run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97)
            raise AssertionError("expected newline-terminated bad last line refusal")
        except EvaluationError as err:
            assert "corrupted" in str(err)

        # 유효 JSON 뒤 개행만 없는 마지막 행: 보존하고 다음 append 전에 구분자(\n)를 복원해야 함
        journal.write_text(
            seed_entries[0].model_dump_json() + "\n" + seed_entries[1].model_dump_json(),
            encoding="utf-8",
        )
        from recovery_factorial.runner import _load_shared_journal

        st_set, comp_map, _ = _load_shared_journal(
            journal,
            manifest.digest,
            FactorialSplit.DEV_MID97,
            {(c.scenario_id, p) for c, p in scheduled},
        )
        assert (case0.scenario_id, pol0) in comp_map and (case0.scenario_id, pol0) in st_set
        assert journal.read_bytes().endswith(b"\n")

        # 끝의 개행 없는 미완성 한 줄은 복구 가능해야 함(0번 완료·1번 미상, 2..239만 신규 실행)
        journal.write_text(
            "\n".join(e.model_dump_json() for e in seed_entries) + '\n{"event":"complete","partial_crash',
            encoding="utf-8",
        )

        # 배타 잠금 충돌 거부 확인
        lock_fd = os.open(out / ".factorial.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97)
                raise AssertionError("expected lock contention error")
            except EvaluationError as err:
                assert "locked" in str(err)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        # 재개 실행: 0번·1번은 실행하지 않고 2..239번만 새로 실행해야 한다.
        executed: list[tuple[str, str]] = []

        def tracking_executor(case: FactorialScenarioCase, spec: FactorialPolicySpec, attempt_no: int) -> FactorialEpisodeResult:
            executed.append((case.scenario_id, spec.name))
            return run_factorial_episode(case, spec, attempt_no)

        mid_path = run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97, executor=tracking_executor)
        assert len(executed) == len(scheduled) - 2
        assert (case0.scenario_id, pol0) not in executed
        assert (case1.scenario_id, pol1) not in executed

        payload = FactorialExperimentPayload.model_validate_json(mid_path.read_text(encoding="utf-8"))
        assert payload.scheduled_primary_count == 240
        assert len(payload.primary_episodes) == 240
        by_key = {(ep.scenario_id, ep.policy): ep for ep in payload.primary_episodes}
        assert by_key[(case0.scenario_id, pol0)].status == "ok"
        assert by_key[(case1.scenario_id, pol1)].status == "unknown"
        assert "InterruptedBeforeCompletion" in (by_key[(case1.scenario_id, pol1)].error or "")

        # 같은 출력 디렉터리에서 겹치는 dev 분할이 첫 시도를 중복 실행하지 않도록 거부 확인
        try:
            run_frozen_factorial(manifest_path, FactorialSplit.DEV, executor=tracking_executor)
            raise AssertionError("expected overlapping split conflict refusal")
        except EvaluationError as err:
            assert "overlapping split" in str(err)

        # JSON 작성 직후 메타데이터 작성 전 중단 복구: 내용 변조 시 거부, 원형 일치 시 재실행 없이 메타데이터만 복구
        meta_path = out / "dev_mid97.metadata.json"
        meta_path.unlink()
        original_json = mid_path.read_text(encoding="utf-8")
        tampered_payload = payload.model_copy(
            update={
                "primary_episodes": (
                    payload.primary_episodes[0].model_copy(update={"overload_area": 9999.0}),
                    *payload.primary_episodes[1:],
                )
            }
        )
        mid_path.write_text(tampered_payload.model_dump_json(indent=2) + "\n", encoding="utf-8")
        try:
            run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97)
            raise AssertionError("expected tampered json recovery refusal")
        except EvaluationError as err:
            assert "content does not match" in str(err)
        mid_path.write_text(original_json, encoding="utf-8")

        re_executed: list[tuple[str, str]] = []

        def forbid_executor(case: FactorialScenarioCase, spec: FactorialPolicySpec, attempt_no: int) -> FactorialEpisodeResult:
            re_executed.append((case.scenario_id, spec.name))
            return run_factorial_episode(case, spec, attempt_no)

        recovered_path = run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97, executor=forbid_executor)
        assert recovered_path == mid_path
        assert meta_path.is_file()
        assert len(re_executed) == 0

        # 완료된 split 재실행 덮어쓰기 거부 확인
        try:
            run_frozen_factorial(manifest_path, FactorialSplit.DEV_MID97)
            raise AssertionError("expected overwrite refusal")
        except EvaluationError:
            pass

        # dirty 매니페스트로 최종 test 실행 거부 확인
        dirty_dir = Path(tmp) / "dirty_run"
        dirty_manifest_path = freeze_factorial(dirty_dir)
        dirty_manifest = load_factorial_manifest(dirty_manifest_path)
        if not dirty_manifest.git_dirty:
            # 테스트 환경이 clean인 경우 git_dirty=True로 시뮬레이션해 정책 확인
            tampered_manifest = dirty_manifest.model_copy(update={"git_dirty": True})
            dirty_manifest_path.write_text(tampered_manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
            (dirty_dir / "freeze.metadata.json").write_text(
                (dirty_dir / "freeze.metadata.json").read_text(encoding="utf-8").replace(
                    dirty_manifest.digest, tampered_manifest.digest
                ),
                encoding="utf-8",
            )
        try:
            run_frozen_factorial(dirty_manifest_path, FactorialSplit.TEST)
            raise AssertionError("expected dirty manifest test refusal")
        except EvaluationError as err:
            assert "clean git commit" in str(err)

        # report 원자료 확장자 및 기존 파일 덮어쓰기 거부 확인
        try:
            write_factorial_report(mid_path, out / "manifest.json")
            raise AssertionError("expected raw extension refusal")
        except EvaluationError:
            pass
        report_path = write_factorial_report(mid_path, out / "REPORT_dev_mid97.md")
        assert report_path.is_file()
        try:
            write_factorial_report(mid_path, report_path)
            raise AssertionError("expected existing report overwrite refusal")
        except EvaluationError:
            pass
        assert len(MID97_POLICY_NAMES) == 3
    print("PASS test_journal_resume_lock_and_report_protection")


def main() -> None:
    test_cost_transition_and_unsafe_tick_preservation()
    test_seeds_profiles_and_keys()
    test_static_examples_and_rejection_guards()
    test_counterexamples_and_111_112_boundary()
    test_unknown_retry_duplicate_missing_and_interaction()
    test_journal_resume_lock_and_report_protection()
    print("recovery_factorial: all 6 regression suites passed")


if __name__ == "__main__":
    main()
