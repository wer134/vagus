"""네 조건 시나리오 뱅크, 중간 수요 개발 프로필 및 외생 짝짓기 검증."""

from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from math import isfinite
from typing import Final

from pydantic import BaseModel, ConfigDict, TypeAdapter

from recovery_control.scenario import ExogenousTick, Scenario, keyed_unit
from recovery_control.types import ContractError, Demands, LinkValues
from recovery_research.scenarios import DEV_SEEDS as LEGACY_DEV_SEEDS
from recovery_research.scenarios import TEST_SEEDS as LEGACY_TEST_SEEDS


class Cell(StrEnum):
    C00 = "C00"
    C10 = "C10"
    C01 = "C01"
    C11 = "C11"


class WorkloadProfile(StrEnum):
    BASE = "base"
    MID97 = "mid97"


class FactorialSplit(StrEnum):
    DEV_BASE = "dev_base"
    DEV_MID97 = "dev_mid97"
    DEV = "dev"
    TEST = "test"


CELLS: Final = (Cell.C00, Cell.C10, Cell.C01, Cell.C11)
CELL_FACTORS: Final[dict[Cell, tuple[float, bool]]] = {
    Cell.C00: (1.0, False),
    Cell.C10: (0.55, False),
    Cell.C01: (1.0, True),
    Cell.C11: (0.55, True),
}

DEV_SEEDS: Final = tuple(range(2000, 2020))
TEST_SEEDS: Final = tuple(range(3000, 3200))
MID97_TARGET: Final = 97.0
MID97_DURATION: Final = 12


@dataclass(frozen=True, slots=True)
class MidDemandScenario(Scenario):
    """피크 종료 직후 일정 틱 동안 중간 중심 수요를 두는 개발 진단용 시나리오."""

    mid_target: float = MID97_TARGET
    mid_duration: int = MID97_DURATION

    def __post_init__(self) -> None:
        Scenario.__post_init__(self)
        if self.mid_duration < 0:
            raise ContractError("mid_duration", "requires nonnegative ticks")
        if not isfinite(self.mid_target) or self.mid_target < 0:
            raise ContractError("mid_target", "requires finite nonnegative value")
        if self.incident_end + self.mid_duration > self.horizon:
            raise ContractError("mid_duration", "mid window exceeds scenario horizon")

    def exogenous_at(self, tick: int) -> ExogenousTick:
        if not 0 <= tick <= self.horizon:
            raise ContractError("tick", "outside scenario horizon")
        if self.incident_start <= tick < self.incident_end:
            nominal = self.peak_target
        elif self.mid_duration > 0 and self.incident_end <= tick < self.incident_end + self.mid_duration:
            nominal = self.mid_target
        else:
            nominal = self.normal_target
        target_factor = 1.0 if tick <= 1 else 0.97 + 0.06 * keyed_unit(self.seed, tick, "target")
        background_factor = 1.0 if tick <= 1 else 0.97 + 0.06 * keyed_unit(self.seed, tick, "background")
        demands = Demands(nominal * target_factor, self.background_demand * background_factor)
        reported = Demands(demands.target * self.demand_bias, demands.background * self.demand_bias)
        jitter = int(keyed_unit(self.seed, tick, "delay") * (2 * self.delay_jitter + 1)) - self.delay_jitter
        delay = 0 if tick <= 1 else max(0, self.observation_delay + jitter)
        emit = not self.initial_missing if tick == 1 else keyed_unit(self.seed, tick, "missing") >= self.missing_probability
        factors = tuple(1.0 + self.load_noise * (2 * keyed_unit(self.seed, tick, f"load:{index}") - 1) for index in range(5))
        return ExogenousTick(tick, demands, reported, delay, emit, LinkValues(factors))


class FactorialScenarioConfig(BaseModel):
    """JSON 직렬화가 완전한 시나리오 명세."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    seed: int
    horizon: int = 120
    incident_start: int
    incident_end: int
    normal_target: float = 35.0
    peak_target: float = 180.0
    background_demand: float = 15.0
    demand_bias: float = 1.0
    propagation_delay: int = 3
    convergence_ticks: int = 4
    observation_delay: int = 0
    delay_jitter: int = 0
    missing_probability: float = 0.0
    load_noise: float = 0.0
    background_via_source: bool = False
    initial_missing: bool = False
    mid_target: float | None = None
    mid_duration: int = 0

    def to_scenario(self) -> Scenario:
        if self.mid_target is not None and self.mid_duration > 0:
            return MidDemandScenario(
                seed=self.seed,
                horizon=self.horizon,
                incident_start=self.incident_start,
                incident_end=self.incident_end,
                normal_target=self.normal_target,
                peak_target=self.peak_target,
                background_demand=self.background_demand,
                demand_bias=self.demand_bias,
                propagation_delay=self.propagation_delay,
                convergence_ticks=self.convergence_ticks,
                observation_delay=self.observation_delay,
                delay_jitter=self.delay_jitter,
                missing_probability=self.missing_probability,
                load_noise=self.load_noise,
                background_via_source=self.background_via_source,
                initial_missing=self.initial_missing,
                mid_target=self.mid_target,
                mid_duration=self.mid_duration,
            )
        return Scenario(
            seed=self.seed,
            horizon=self.horizon,
            incident_start=self.incident_start,
            incident_end=self.incident_end,
            normal_target=self.normal_target,
            peak_target=self.peak_target,
            background_demand=self.background_demand,
            demand_bias=self.demand_bias,
            propagation_delay=self.propagation_delay,
            convergence_ticks=self.convergence_ticks,
            observation_delay=self.observation_delay,
            delay_jitter=self.delay_jitter,
            missing_probability=self.missing_probability,
            load_noise=self.load_noise,
            background_via_source=self.background_via_source,
            initial_missing=self.initial_missing,
        )


class FactorialScenarioCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    scenario_id: str
    workload_profile: WorkloadProfile
    cell: Cell
    config: FactorialScenarioConfig

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    def build_scenario(self) -> Scenario:
        return self.config.to_scenario()


def factorial_case(seed: int, cell: Cell, profile: WorkloadProfile) -> FactorialScenarioCase:
    """동일 프로필·동일 시드의 네 셀은 동일한 외생 사건 시각과 참 수요를 사용한다."""
    demand_bias, background_via_source = CELL_FACTORS[cell]
    start = 8 + seed % 3
    end = 28 + seed % 7
    mid_target = MID97_TARGET if profile == WorkloadProfile.MID97 else None
    mid_duration = MID97_DURATION if profile == WorkloadProfile.MID97 else 0
    config = FactorialScenarioConfig(
        seed=seed,
        horizon=120,
        incident_start=start,
        incident_end=end,
        demand_bias=demand_bias,
        background_via_source=background_via_source,
        mid_target=mid_target,
        mid_duration=mid_duration,
    )
    _ = config.to_scenario()
    return FactorialScenarioCase(
        scenario_id=f"{profile.value}:seed{seed}:{cell.value}",
        workload_profile=profile,
        cell=cell,
        config=config,
    )


def profile_cases(seeds: tuple[int, ...], profile: WorkloadProfile) -> tuple[FactorialScenarioCase, ...]:
    return tuple(factorial_case(seed, cell, profile) for seed in seeds for cell in CELLS)


def verify_seed_disjointness() -> None:
    """기존 분할과 신규 개발·최종 분할 간 시드 비중복을 검증한다."""
    groups = {
        "legacy_dev": set(LEGACY_DEV_SEEDS),
        "legacy_test": set(LEGACY_TEST_SEEDS),
        "factorial_dev": set(DEV_SEEDS),
        "factorial_test": set(TEST_SEEDS),
    }
    names = tuple(groups)
    for idx, left in enumerate(names):
        for right in names[idx + 1 :]:
            overlap = groups[left] & groups[right]
            if overlap:
                raise ValueError(f"seed overlap between {left} and {right}: {sorted(overlap)[:5]}")


def verify_profile_exogenous_pairing(cases: tuple[FactorialScenarioCase, ...]) -> None:
    """같은 부하 프로필 안에서 동일 시드의 네 셀이 동일한 참 수요·사건 일정을 공유하는지 검증한다."""
    seen_ids: set[str] = set()
    by_profile_seed: dict[tuple[WorkloadProfile, int], tuple[int, int, tuple[tuple[float, float], ...]]] = {}
    for case in cases:
        if case.scenario_id in seen_ids:
            raise ValueError(f"duplicate scenario_id: {case.scenario_id}")
        seen_ids.add(case.scenario_id)
        scenario = case.build_scenario()
        signature = (
            scenario.incident_start,
            scenario.incident_end,
            tuple((tick.demands.target, tick.demands.background) for tick in scenario.timeline),
        )
        key = (case.workload_profile, scenario.seed)
        if key not in by_profile_seed:
            by_profile_seed[key] = signature
        elif by_profile_seed[key] != signature:
            raise ValueError(f"exogenous mismatch within profile {case.workload_profile.value} for seed {scenario.seed}")


def bank_schedule_digest(cases: tuple[FactorialScenarioCase, ...]) -> str:
    adapter = TypeAdapter(tuple[ExogenousTick, ...])
    digest = sha256()
    for case in cases:
        digest.update(case.model_dump_json().encode())
        digest.update(adapter.dump_json(case.build_scenario().timeline))
    return digest.hexdigest()
